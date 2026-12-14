"""Nothing goes on reading a disk for nobody: the long commands of the node stop with the
backup or with Antigrafa, and the space used is measured rarely and gently."""

import json
import logging
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from test_incremental import CHUNK, REFERENCE, _node, _zvol
from test_jobs import MemoryDisk, MemoryPlatform, _run, repo  # noqa: F401  # repo: a fixture
from test_web import lab  # noqa: F401 - a fixture

from antigrafa import overview, ssh
from antigrafa.overview import SizeCache, directory_size
from antigrafa.platforms.base import Guest
from antigrafa.reconnect import ReadCancelled
from antigrafa.ssh import RemoteCommandError, SSHHost, StoppableSSH

WINDOWS = sys.platform == "win32"

# The node, on Windows (no process groups there): stops its command at the end of its input
NODE_STAND_IN = """
import os, subprocess, sys, threading
child = subprocess.Popen(sys.argv[1], stdin=subprocess.DEVNULL)
def watch():
    while os.read(0, 4096):
        pass
    child.kill()
threading.Thread(target=watch, daemon=True).start()
code = child.wait()
os._exit(code)
"""
# A reader that says nothing, as ``zfs send`` does: it only marks that it is there
READER = "import sys, time\nwhile True:\n    open(sys.argv[1], 'a').write('x')\n    time.sleep(0.05)\n"


class LocalHost(SSHHost):
    """The command run here, as sshd does: by a shell on Linux, where the real watch script
    runs; on Windows by a stand-in that keeps its promise."""

    def _argv(self, command):
        if WINDOWS:
            return [sys.executable, "-c", NODE_STAND_IN, self.plain]
        return ["sh", "-c", command.replace("python3 -c", f"'{sys.executable}' -c", 1)]

    def run_until(self, command, cancel, timeout=120.0):
        self.plain = command
        return super().run_until(command, cancel, timeout)


def _python(code, *args):
    argv = [sys.executable, "-c", code, *map(str, args)]
    if WINDOWS:
        return subprocess.list2cmdline(argv)
    import shlex

    return shlex.join(argv)


def _reading(marks):
    """Whether the reader still marks."""
    before = marks.stat().st_size
    time.sleep(0.5)
    return marks.stat().st_size > before


def _wait_for(path):
    end = time.monotonic() + 20
    while not path.exists():
        assert time.monotonic() < end, "the reader never started"
        time.sleep(0.02)


# --------------------------------------------------------------------------- the long commands of the node


def test_a_long_command_gives_its_output_and_its_errors():
    host, never = LocalHost("node"), threading.Event()
    assert host.run_until(_python("print('ranges')"), never).strip() == "ranges"
    with pytest.raises(RemoteCommandError, match="no such snapshot") as exc:
        host.run_until(_python("import sys; sys.exit('no such snapshot')"), never)
    assert exc.value.returncode == 1


def test_a_cancel_stops_the_command_of_the_node(tmp_path):
    marks, cancel, raised = tmp_path / "marks", threading.Event(), []

    def ask():
        try:
            StoppableSSH(LocalHost("node"), cancel).run(_python(READER, marks), timeout=60)
        except ReadCancelled as exc:
            raised.append(exc)

    thread = threading.Thread(target=ask)
    thread.start()
    _wait_for(marks)
    start = time.monotonic()
    cancel.set()
    thread.join(20)
    assert raised and time.monotonic() - start < 8
    assert not _reading(marks)  # gone before the snapshot is deleted


def test_a_command_that_takes_too_long_is_stopped_on_the_node_too(tmp_path):
    marks = tmp_path / "marks"
    with pytest.raises(subprocess.TimeoutExpired):
        LocalHost("node").run_until(_python(READER, marks), threading.Event(), timeout=2)
    assert not marks.exists() or not _reading(marks)


def test_the_command_of_the_node_stops_when_antigrafa_is_killed(tmp_path):
    marks = tmp_path / "marks"
    code = ("import sys, threading\nsys.path[:0] = {path!r}\nfrom test_stopped_reads import LocalHost\n"
            "LocalHost('node').run_until(sys.argv[1], threading.Event(), 60)\n").format(path=sys.path)
    antigrafa = subprocess.Popen([sys.executable, "-c", code, _python(READER, marks)])
    try:
        _wait_for(marks)
    finally:
        antigrafa.kill()
        antigrafa.wait()
    time.sleep(2)
    assert not _reading(marks)


def test_nothing_is_asked_of_the_node_once_cancelled(monkeypatch):
    cancel = threading.Event()
    cancel.set()
    monkeypatch.setattr(ssh.subprocess, "Popen", None)
    with pytest.raises(ReadCancelled):
        SSHHost("node").run_until("zfs send", cancel)


def test_a_node_that_does_not_answer_the_stop_is_left(monkeypatch):
    monkeypatch.setattr(ssh, "STOP_WAIT", 0.2)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], stdin=subprocess.PIPE)
    ssh._leave(proc)
    assert proc.returncode is not None


def test_a_cancel_while_the_node_looks_for_the_changes_is_not_a_full_read():
    node = _node()
    node.run_until = lambda command, cancel, timeout: (_ for _ in ()).throw(ReadCancelled())
    src = _zvol(node)
    src.cancel = threading.Event()
    with pytest.raises(ReadCancelled):
        src.open_hashed_stream(REFERENCE, CHUNK)
    assert node.streams == []


def test_each_disk_is_given_the_cancel_of_its_backup(repo):  # noqa: F811
    guest, disk = Guest("1", "vm", "web", "h1"), MemoryDisk("disk0", b"x" * 100)
    assert disk.cancel is None
    [result] = _run(MemoryPlatform([guest], {"1": [disk]}), repo, [guest])
    assert result.ok and isinstance(disk.cancel, threading.Event)


# --------------------------------------------------------------------------- the space used


def _tree(root, folders=6):
    for i in range(folders):
        (root / f"{i:04x}").mkdir(parents=True)
        (root / f"{i:04x}" / "chunk").write_bytes(b"x" * 1000)
    return str(root)


def test_the_measure_rests_longer_than_it_reads(tmp_path, monkeypatch):
    path = _tree(tmp_path / "target")
    monkeypatch.setattr(overview, "WORK", 0.0)
    rests = []
    cache = SizeCache()
    monkeypatch.setattr(cache._stop, "wait", lambda seconds: rests.append(seconds))
    assert cache._measure_gently(path) == directory_size(path)
    assert len(rests) == 7 and all(seconds >= 0 for seconds in rests)  # between two folders


def test_a_measure_stops_with_the_web_server(tmp_path, monkeypatch, caplog):
    path = _tree(tmp_path / "target")
    monkeypatch.setattr(overview, "WORK", 0.0)
    monkeypatch.setattr(overview, "REST", 1e9)  # would rest for ever
    cache = SizeCache()
    assert cache.get(path)["measuring"]
    cache.stop()
    cache.wait(10)
    assert not cache._running and cache._sizes == {} and caplog.text == ""


def test_the_last_measure_is_kept_across_restarts(tmp_path):
    calls, file = [], tmp_path / "state" / "sizes.json"

    def measure(path):
        calls.append(path)
        return 1234, 3

    first = SizeCache(measure=measure)
    first.keep_in(file)
    first.get("/nas")
    first.wait(5)
    restarted = SizeCache(measure=measure)
    restarted.keep_in(file)
    restarted.keep_in(tmp_path / "ignored")  # read once
    known = restarted.get("/nas")
    assert (known["bytes"], known["backups"], known["measuring"]) == (1234, 3, False) and 0 <= known["age"] < 60
    assert calls == ["/nas"]
    assert restarted.get("/nas", again=True)["measuring"]  # the Reload button
    restarted.wait(5)
    assert calls == ["/nas", "/nas"]


def test_an_old_measure_is_taken_again_after_a_restart(tmp_path):
    file = tmp_path / "sizes.json"
    file.write_text(json.dumps({"/nas": {"bytes": 5, "backups": 1, "at": time.time() - 25 * 3600}, "/bad": "?",
                                "/none": {}}))
    cache = SizeCache(measure=lambda path: (6, 2))
    cache.keep_in(file)
    known = cache.get("/nas")
    assert known["bytes"] == 5 and known["age"] > 24 * 3600 and known["measuring"]
    cache.wait(5)
    assert cache.get("/nas")["bytes"] == 6 and set(json.loads(file.read_text())) == {"/nas"}


def test_a_measure_that_cannot_be_kept_is_still_shown(tmp_path, caplog):
    (tmp_path / "file").write_text("")
    cache = SizeCache(measure=lambda path: (6, 2))
    cache.keep_in(tmp_path / "file" / "sizes.json")
    with caplog.at_level(logging.WARNING):
        cache.get("/nas")
        cache.wait(5)
    assert cache.get("/nas")["bytes"] == 6 and "the space used is not kept" in caplog.text


def test_nothing_is_measured_while_a_backup_runs(lab):  # noqa: F811
    run = lab.manager.start(source="lab", target=None, guests=["1"], user="alice")
    lab.gate.reading.wait(10)
    [target] = [t for d in lab.manager.overview(measure=True)["disks"] for t in d["targets"]]
    assert target["bytes"] is None and not target["measuring"]
    lab.gate.go.set()
    end = time.monotonic() + 10
    while run.active and time.monotonic() < end:
        time.sleep(0.02)
    [target] = [t for d in lab.manager.overview()["disks"] for t in d["targets"]]
    assert target["measuring"] or target["bytes"]
    lab.manager._sizes.wait(10)
    assert (Path(lab.cfg.scheduler.directory) / overview.SIZES_FILE).exists()
