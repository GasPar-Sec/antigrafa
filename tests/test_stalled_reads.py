"""Reads that give nothing for a while: a node busy with a file that changed little is not a
dead connection, and a backup cancelled meanwhile stops at once."""

import io
import logging
import os
import subprocess
import sys
import threading
import time

import pytest
from test_files_backup import GUEST, TreeDisk, _backup, _latest, repo  # noqa: F401  # repo: a fixture
from test_jobs import MemoryDisk, MemoryPlatform
from test_reconnect import FAST, Stalling

from antigrafa import delta, filescan, filetree
from antigrafa.config import Tuning
from antigrafa.jobs import BackupRunner
from antigrafa.reconnect import Meter, ReadCancelled, ReconnectingReader, ReconnectingScan, StreamWatch

MiB = 1024 * 1024


class _Process:
    """A local process read like an ssh stream."""

    def __init__(self, argv, data):
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        threading.Thread(target=self._send, args=(data,), daemon=True).start()
        self.stdout = self.proc.stdout

    def _send(self, data):
        try:
            self.proc.stdin.write(data)
            self.proc.stdin.close()
        except OSError:
            pass

    def kill(self):
        self.proc.kill()

    def close(self, abort=False):
        if abort:
            self.proc.kill()
        self.stdout.close()
        self.proc.wait()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close(abort=exc[0] is not None)


class SlowNodeDisk(TreeDisk):
    """The real node script on a slow disk: ``pause`` seconds for each read."""

    pause = 0.0

    def open_scan(self, reference, chunk_size, full=False, after=b""):
        self.afters.append(after)
        script = filescan.NODE_SCRIPT.replace("BEAT = 1.0", "BEAT = 0.05").replace(
            "    if hasattr(os, \"pread\"):", f"    import time\n    time.sleep({self.pause})\n    if hasattr(os, \"pread\"):")
        assert f"sleep({self.pause})" in script and "BEAT = 0.05" in script
        return _Process([sys.executable, "-c", script, str(chunk_size), str(filetree.SMALL), str(self.root),
                         after.hex() or "-", "full" if full else "meta"], reference)


def test_a_large_file_that_changed_little_is_read_in_one_go(repo, tmp_path, caplog):  # noqa: F811
    """A container's log that grew: read whole by the node, with almost nothing to send. Taken
    for a dead connection, it was read again from its start, for ever."""
    root = tmp_path / "rootfs"
    root.mkdir()
    log = root / "big.log"
    log.write_bytes(os.urandom(12 * MiB))
    disk = SlowNodeDisk(root)
    _backup(repo, disk)
    with open(log, "ab") as f:
        f.write(b"one more line\n")
    disk.afters, disk.pause = [], 0.25  # 13 pieces: over 3 s, seven times the window
    with caplog.at_level(logging.WARNING):
        result = _backup(repo, disk, stream_window_s=0.5, stream_min_mib_s=100)
    assert disk.afters == [b""] and "new connection" not in caplog.text
    assert result.disks[0].stats.reconnects == 0
    assert _latest(repo)[2]["files"]["bytes_read"] == 12 * MiB + 14


def test_only_the_time_the_node_worked_is_excused():
    now = [0.0]

    class Slow:
        def read(self, n):
            now[0] += 10
            return b"x"

    meter = Meter(Slow(), lambda: now[0])
    meter.read(1)
    meter.excuse(4)
    assert meter.totals()[0] == 6
    meter.excuse(5)  # nothing waited since: nothing more to excuse
    assert meter.totals()[0] == 6
    meter.read(1)
    meter.excuse(60)
    assert meter.totals()[0] == 6


def test_the_records_of_a_working_node_change_nothing_else():
    told = []
    beat = b"P" + (1500).to_bytes(8, "big")
    wire = filescan.MAGIC + beat + b"U" + (1).to_bytes(4, "big") + b"a" + beat + b"E" + (1).to_bytes(8, "big")
    assert list(filescan.read_records(io.BytesIO(wire), told.append)) == [("U", b"a")] and told == [1.5, 1.5]
    assert list(filescan.read_records(io.BytesIO(wire))) == [("U", b"a")]


@pytest.mark.parametrize("script", ["REMOTE_SCRIPT", "CHANGED_SCRIPT"])
def test_unchanged_chunks_of_a_disk_are_told_as_they_are_read(script):
    """They take five bytes each: kept until the buffer was full, gigabytes went by in silence."""
    space = {"__name__": "remote"}
    exec(compile(getattr(delta, script), "remote", "exec"), space)  # noqa: S102 - our own script
    now, flushed = [0.0], []
    space["time"] = type("Clock", (), {"monotonic": staticmethod(lambda: now[0])})

    class Out(io.BytesIO):
        def flush(self):
            flushed.append(len(self.getvalue()))

    data, size = b"a" * 4 + b"b" * 4 + b"c" * 4, 4
    reference = [delta.digest_of(data[i:i + size]) for i in (0, 4, 8)]

    class Disk(io.BytesIO):
        def read(self, *args):
            now[0] += 1.0
            if script == "CHANGED_SCRIPT":
                return data[args[0]:args[0] + args[1]]
            return super().read(*args)

    out = Out()
    if script == "CHANGED_SCRIPT":
        space["relay_changed"](Disk(), io.BytesIO(delta.encode_changed(reference, [(0, 2)])), out, size, len(data))
    else:
        space["relay"](Disk(data), io.BytesIO(delta.encode_reference(reference)), out, size)
    magic = len(delta.MAGIC)
    assert flushed == [magic + 5, magic + 10, magic + 15, magic + 16]


# --------------------------------------------------------------------------- cancelled


class StalledTree(TreeDisk):
    def open_scan(self, reference, chunk_size, full=False, after=b""):
        self.stream = Stalling(filescan.MAGIC)
        return self.stream


class StalledDisk(MemoryDisk):
    def open_stream(self):
        self.stream = Stalling(b"x" * 10)
        return self.stream


@pytest.mark.parametrize("min_rate", [0, 1])  # 0: slow reads not watched
@pytest.mark.parametrize("kind", ["files", "disk"])
def test_a_backup_cancelled_while_nothing_arrives_stops(repo, tmp_path, kind, min_rate):  # noqa: F811
    disk = StalledTree(tmp_path) if kind == "files" else StalledDisk("scsi0", b"")
    platform = MemoryPlatform([GUEST], {"7": [disk]})
    cancel = threading.Event()
    runner = BackupRunner(Tuning(stream_min_mib_s=min_rate), platform, repo, cancel=cancel)
    timer = threading.Timer(0.3, cancel.set)
    timer.start()
    start = time.monotonic()
    try:
        [result] = runner.run([GUEST])
    finally:
        runner.close()
    assert time.monotonic() - start < 5  # the stream itself stays silent for 10 s
    assert not result.ok and result.error == "cancelled"
    assert disk.stream.closed is True and repo.list_snapshots() == []


def test_a_read_going_on_after_its_last_new_connection_can_still_be_cancelled():
    cancel = threading.Event()
    watch = StreamWatch(min_rate=FAST.min_rate, window=FAST.window, max_reconnects=0)
    scan = ReconnectingScan(lambda after: Stalling(b""), watch, "x", cancel=cancel)
    threading.Timer(1.0, cancel.set).start()

    def feed(stream):
        if not stream.read(1):
            raise EOFError("ended early")
        yield b""

    start = time.monotonic()
    with pytest.raises(ReadCancelled, match="cancelled"):
        list(scan.items(feed, lambda: b""))
    assert time.monotonic() - start < 5


def test_a_stream_that_cannot_be_stopped_is_read_to_its_end():
    cancel = threading.Event()
    cancel.set()

    class Unkillable:
        stdout = io.BytesIO(b"abc")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            pass

    reader = ReconnectingReader(Unkillable(), lambda s, start: iter([(b"d", s.read(), 3)]), None,
                                StreamWatch(min_rate=0), "x", 4, cancel=cancel)
    with reader:
        assert list(reader.records()) == [(b"d", b"abc", 3)]
