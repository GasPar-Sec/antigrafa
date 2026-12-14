"""Containers backed up file by file (``container_format = "files"``): backup, restore,
verify, the periodic full read.

The scan runs for real, locally, on a tree (the script the node runs, through python3).
"""

import io
import json
import logging
import os
import shutil
import subprocess
import sys
import tarfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from test_jobs import FakeStream, MemoryPlatform
from test_reconnect import Stalling
from test_treestore import _gnu_tar, _snapshot, _write

from antigrafa import cli, filescan, filetree, jobs, restore
from antigrafa.config import ConfigError, SchedulerConfig, Tuning, build_section
from antigrafa.index import read_dynamic_index, read_manifest
from antigrafa.jobs import BackupRunner
from antigrafa.platforms.base import DiskSource, Guest, PlatformError
from antigrafa.progress import Progress
from antigrafa.targets import Repository, TargetConfig
from antigrafa.treestore import load_catalog

MiB = 1024 * 1024


class TreeDisk(DiskSource):
    """A container's root file system: a directory scanned by the real node script."""

    format = "tar"

    def __init__(self, root, scan=True):
        self.key, self.volume, self.root, self.scan = "rootfs", "memory:subvol-7-disk-0", root, scan
        self.scans = []  # the ``full`` flag of each scan
        self.afters = []  # where each scan starts (b"": the start)
        self.answer = None  # replaces what the script answers
        self.tar = b"a tar archive " * 1000

    def size(self):
        return None

    def can_scan_files(self):
        return self.scan

    def open_stream(self):
        return FakeStream(self.tar)

    def open_scan(self, reference, chunk_size, full=False, after=b""):
        self.scans.append(full)
        self.afters.append(after)
        if self.answer is not None:
            return FakeStream(self.answer)
        return FakeStream(self.run_scan(reference, chunk_size, full, after))

    def run_scan(self, reference, chunk_size, full=False, after=b""):
        """What the node script answers, run here."""
        argv = [sys.executable, "-c", filescan.NODE_SCRIPT, str(chunk_size), str(filetree.SMALL), str(self.root),
                after.hex() or "-", "full" if full else "meta"]
        return subprocess.run(argv, input=reference, capture_output=True, check=True).stdout


@pytest.fixture
def repo(tmp_path):
    r = Repository(TargetConfig(name="t", path=str(tmp_path / "repo")))
    r.open()
    return r


@pytest.fixture
def clock(monkeypatch):
    """Backups one day apart (named by the second), without waiting."""

    class Clock(datetime):
        value = datetime(2026, 11, 1, 22, 0, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            cls.value += timedelta(days=1)
            return cls.value

    monkeypatch.setattr(jobs, "datetime", Clock)
    return Clock


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "rootfs"
    _write(root / "etc" / "hostname", b"ct7\n")
    _write(root / "etc" / "passwd", b"root:x:0:0::/root:/bin/sh\n" * 20)
    _write(root / "var" / "lib" / "db.bin", os.urandom(2 * MiB + 12345))  # large: its own chunks
    _write(root / "empty")
    (root / "tmp").mkdir()
    os.link(root / "etc" / "passwd", root / "etc" / "passwd.lnk")
    return root


GUEST = Guest("7", "ct", "dns", "pve1")


def _backup(repo, disk, full_read=False, **tuning):
    tuning = {"chunk_size_mib": 1, "container_format": "files", **tuning}
    runner = BackupRunner(Tuning(**tuning), MemoryPlatform([GUEST], {"7": [disk]}), repo, full_read=full_read)
    try:
        [result] = runner.run([GUEST])
    finally:
        runner.close()
    assert result.ok, result.error
    return result


def _latest(repo):
    path, manifest = repo.list_snapshots()[-1]
    return path, manifest, manifest["disks"][0]


def _archive(repo):
    path, manifest, _ = _latest(repo)
    [disk] = restore.backup_disks(repo, repo.resolve(path), manifest)
    assert disk.format == "tar" and disk.key == "rootfs"  # restored by the platform as a tar
    return b"".join(disk.chunks())


def _check_restore(archive, source, tmp_path):
    """The archive gives the tree back: Python's tarfile everywhere, GNU tar where it is."""
    expected = _snapshot(source)
    out = tmp_path / "python"
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir()
    with tarfile.open(fileobj=io.BytesIO(archive), encoding="utf-8", errors="surrogateescape") as t:
        t.extractall(out, filter="fully_trusted")
    got = _snapshot(out)
    assert got.keys() == expected.keys()
    for path, item in expected.items():
        assert got[path].get("data") == item.get("data"), path
    tar = _gnu_tar()
    if tar is None:
        return
    out = tmp_path / "gnu"
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir()
    subprocess.run([tar, "--numeric-owner", "--xattrs", "--xattrs-include=*", "--acls", "-xpf", "-", "-C", str(out)],
                   input=archive, check=True)
    assert _snapshot(out) == expected


# --------------------------------------------------------------------------- backup


def test_a_container_backed_up_file_by_file_comes_back_through_the_restore(repo, tree, tmp_path, clock, caplog):
    disk = TreeDisk(tree)
    with caplog.at_level(logging.INFO, logger="antigrafa.jobs"):
        result = _backup(repo, disk)

    _, manifest, entry = _latest(repo)
    assert entry["format"] == "files" and entry["index"] == "rootfs.catalog.didx"
    assert entry["files"]["entries"] == 10 and entry["files"]["files_reused"] == 0
    assert entry["full_read"] == manifest["time"]  # the first backup reads everything
    files = [tree / "etc" / "hostname", tree / "etc" / "passwd", tree / "var" / "lib" / "db.bin"]  # the hard link: once
    assert entry["size"] == result.disks[0].size == sum(f.stat().st_size for f in files)
    assert disk.scans == [True]
    assert "every file read: no previous backup" in caplog.text
    _check_restore(_archive(repo), tree, tmp_path)


class CollapsingTreeDisk(TreeDisk):
    """The first scan stops in the middle of a large file, then waits (a collapsed connection)."""

    def open_scan(self, reference, chunk_size, full=False, after=b""):
        if self.afters:
            return super().open_scan(reference, chunk_size, full, after)
        self.scans.append(full)
        self.afters.append(after)
        wire = self.run_scan(reference, chunk_size, full)
        self.first = Stalling(wire[: wire.index(b"var/lib/db.bin") + MiB + MiB // 2])
        return self.first


def test_a_scan_that_collapses_goes_on_after_the_last_file_received(repo, tree, tmp_path, clock, caplog):
    other = Repository(TargetConfig(name="u", path=str(tmp_path / "other")))
    other.open()
    _backup(other, TreeDisk(tree))  # the same tree, never cut

    disk = CollapsingTreeDisk(tree)
    with caplog.at_level(logging.WARNING, logger="antigrafa.reconnect"):
        result = _backup(repo, disk, stream_window_s=0.2)

    assert disk.afters == [b"", b"var/lib"]  # db.bin, cut short, sent again whole
    assert disk.first.killed.is_set() and disk.first.closed is True
    assert result.disks[0].stats.reconnects == 1
    assert "new connection after var/lib (1/5)" in caplog.text
    _, _, entry = _latest(repo)
    _, _, expected = _latest(other)
    assert entry["files"]["files_read"] == expected["files"]["files_read"]  # db.bin counted once
    # The same catalog, in the same chunks, as a scan never cut
    assert read_dynamic_index(repo.resolve(repo.list_snapshots()[-1][0]) / entry["index"]) == \
        read_dynamic_index(other.resolve(other.list_snapshots()[-1][0]) / expected["index"])
    _check_restore(_archive(repo), tree, tmp_path)


def test_a_second_backup_reads_only_the_files_that_changed(repo, tree, tmp_path, clock, caplog):
    disk = TreeDisk(tree)
    _backup(repo, disk)
    _, _, first = _latest(repo)

    _write(tree / "etc" / "hostname", b"ct7.lan\n")
    with caplog.at_level(logging.INFO, logger="antigrafa.jobs"):
        result = _backup(repo, disk)

    stats = result.disks[0].stats
    _, _, entry = _latest(repo)
    assert disk.scans == [True, False]
    assert entry["files"]["files_read"] == 1 and entry["files"]["files_reused"] == 9
    assert stats.sent_bytes == len(b"ct7.lan\n") and stats.bytes_read == len(b"ct7.lan\n")
    assert entry["full_read"] == first["full_read"]  # the last full read, carried forward
    assert "only the files that changed are read" in caplog.text
    _check_restore(_archive(repo), tree, tmp_path)


def test_every_file_is_read_again_after_container_full_read_days(repo, tree, clock):
    disk = TreeDisk(tree)
    _backup(repo, disk, container_full_read_days=3)
    _backup(repo, disk, container_full_read_days=3)  # day 2
    _backup(repo, disk, container_full_read_days=3)  # day 3
    _backup(repo, disk, container_full_read_days=3)  # day 4: 3 days since the first
    assert disk.scans == [True, False, False, True]
    result = _backup(repo, disk, container_full_read_days=0)  # never
    assert disk.scans[-1] is False
    assert result.disks[0].stats.sent_bytes == 0  # read again, nothing new to send


def test_a_full_read_can_be_asked(repo, tree, clock, caplog):
    disk = TreeDisk(tree)
    _backup(repo, disk)
    with caplog.at_level(logging.INFO, logger="antigrafa.jobs"):
        result = _backup(repo, disk, full_read=True)
    assert disk.scans == [True, True] and "every file read: asked" in caplog.text
    assert result.disks[0].stats.sent_bytes == 0 and result.disks[0].stats.new_chunks == 0


def _set_full_read(repo, value):
    path, manifest, entry = _latest(repo)
    entry["full_read"] = value
    (repo.resolve(path) / "manifest.json").write_text(json.dumps(manifest))


def test_an_unknown_last_full_read_means_a_full_read(repo, tree, clock):
    disk = TreeDisk(tree)
    _backup(repo, disk)
    _set_full_read(repo, "not a date")
    _backup(repo, disk)
    assert disk.scans == [True, True]


def test_a_last_full_read_without_time_zone_is_utc(repo, tree, clock):
    disk = TreeDisk(tree)
    _backup(repo, disk)
    _set_full_read(repo, clock.value.replace(tzinfo=None).isoformat())  # the day of the backup, written naive
    _backup(repo, disk)
    assert disk.scans == [True, False]


def test_a_backup_in_tar_format_before_means_a_full_read_once(repo, tree, clock, caplog):
    disk = TreeDisk(tree)
    _backup(repo, disk, container_format="tar")
    assert disk.scans == [] and _latest(repo)[2]["format"] == "tar"

    with caplog.at_level(logging.INFO, logger="antigrafa.jobs"):
        _backup(repo, disk)
    _backup(repo, disk)
    assert disk.scans == [True, False]
    assert "every file read: previous backup in tar format" in caplog.text


def test_a_damaged_previous_catalog_means_a_full_read(repo, tree, clock, caplog):
    disk = TreeDisk(tree)
    _backup(repo, disk)
    path, _, entry = _latest(repo)
    _, chunks = read_dynamic_index(repo.resolve(path) / entry["index"])
    repo.store.path_for(chunks[0][1]).unlink()

    with caplog.at_level(logging.INFO, logger="antigrafa.jobs"):
        _backup(repo, disk)
    assert disk.scans == [True, True] and "previous catalog unreadable" in caplog.text


def test_an_unreadable_previous_index_means_a_full_read(repo, tree, clock, caplog):
    disk = TreeDisk(tree)
    _backup(repo, disk)
    path, _, entry = _latest(repo)
    (repo.resolve(path) / entry["index"]).write_bytes(b"garbage")

    with caplog.at_level(logging.INFO, logger="antigrafa.jobs"):
        _backup(repo, disk)
    assert disk.scans == [True, True] and "previous backup unreadable" in caplog.text


def test_a_new_disk_has_no_previous_catalog(repo, tree, clock, caplog):
    disk = TreeDisk(tree)
    _backup(repo, disk)
    disk.key = "mp0"
    with caplog.at_level(logging.INFO, logger="antigrafa.jobs"):
        _backup(repo, disk)
    assert disk.scans == [True, True] and "no previous backup of this disk" in caplog.text


def test_a_scan_that_fails_keeps_no_backup(repo, tree, clock):
    disk = TreeDisk(tree)
    disk.answer = filescan.MAGIC + b"X" + filescan._blob(b"etc/shadow") + filescan._blob(b"Permission denied")
    runner = BackupRunner(Tuning(chunk_size_mib=1, container_format="files"), MemoryPlatform([GUEST], {"7": [disk]}),
                          repo)
    try:
        [result] = runner.run([GUEST])
    finally:
        runner.close()
    assert not result.ok and "etc/shadow" in result.error and "Permission denied" in result.error
    assert repo.list_snapshots() == []


def test_the_tar_format_stays_where_files_cannot_be_scanned(repo, tree, clock):
    disk = TreeDisk(tree)
    _backup(repo, disk, container_format="tar")
    disk.scan = False  # no python3 on the node
    _backup(repo, disk)
    assert disk.scans == [] and _latest(repo)[2]["format"] == "tar"


def test_a_disk_that_is_not_a_file_tree_cannot_be_scanned():
    class Image(DiskSource):
        key = "scsi0"

        def size(self):
            return 0

        def open_stream(self):
            return FakeStream(b"")

    assert not Image().can_scan_files()
    with pytest.raises(PlatformError, match="not a file tree"):
        Image().open_scan(b"", MiB)


def test_container_options_are_checked():
    assert Tuning().container_format == "files" and Tuning().container_full_read_days == 30
    with pytest.raises(ConfigError, match="container_format must be 'tar' or 'files'"):
        build_section(Tuning, {"container_format": "zip"}, "tuning")
    for days in (-1, True, 1.5):
        with pytest.raises(ConfigError, match="container_full_read_days"):
            build_section(Tuning, {"container_full_read_days": days}, "tuning")


# --------------------------------------------------------------------------- verify, restore


def _lock_only(tmp_path):
    """What the restore commands use of the configuration: the run lock's directory."""
    return SimpleNamespace(scheduler=SchedulerConfig(data_dir=str(tmp_path / "sched")), tuning=Tuning())


def _args(**kw):
    return SimpleNamespace(target=None, jobs=2, progress_bar=Progress(enabled=False), **kw)


def test_verify_checks_the_catalog_and_every_chunk_it_points_to(repo, tree, clock, monkeypatch, capsys):
    _backup(repo, TreeDisk(tree))
    monkeypatch.setattr(cli, "open_repository", lambda cfg, target: repo)
    assert cli.cmd_verify(None, _args(snapshot=None)) == 0
    assert capsys.readouterr().out.startswith("OK")

    path, _, entry = _latest(repo)
    _, catalog = read_dynamic_index(repo.resolve(path) / entry["index"])
    big = next(e for e in load_catalog(catalog, repo.store.read) if e.path == b"var/lib/db.bin")
    repo.store.path_for(big.extents[1].digest).write_bytes(b"damaged")
    assert cli.cmd_verify(None, _args(snapshot=path)) == 1
    out = capsys.readouterr().out
    assert out.startswith("ERROR") and "(1 bad chunks)" in out


def test_verify_reports_a_catalog_that_cannot_be_read(repo, tree, clock, monkeypatch, capsys):
    _backup(repo, TreeDisk(tree))
    path, _, entry = _latest(repo)
    _, catalog = read_dynamic_index(repo.resolve(path) / entry["index"])
    repo.store.path_for(catalog[0][1]).unlink()
    monkeypatch.setattr(cli, "open_repository", lambda cfg, target: repo)
    assert cli.cmd_verify(None, _args(snapshot=path)) == 1
    out = capsys.readouterr().out
    assert out.startswith("ERROR") and "rootfs: catalog unreadable" in out


def test_verify_finds_a_chunk_too_short_for_a_file_piece(repo, tree, clock, monkeypatch, capsys):
    _backup(repo, TreeDisk(tree))
    path, _, entry = _latest(repo)
    _, catalog = read_dynamic_index(repo.resolve(path) / entry["index"])
    big = next(e for e in load_catalog(catalog, repo.store.read) if e.path == b"var/lib/db.bin")
    digest = big.extents[0].digest
    real_read = repo.store.read
    monkeypatch.setattr(repo.store, "read", lambda d: real_read(d)[:100] if d == digest else real_read(d))
    monkeypatch.setattr(cli, "open_repository", lambda cfg, target: repo)
    assert cli.cmd_verify(None, _args(snapshot=path)) == 1
    assert "1 chunks too short" in capsys.readouterr().out


def test_restore_writes_the_container_as_a_tar_archive(repo, tree, tmp_path, clock, monkeypatch, capsys):
    _backup(repo, TreeDisk(tree))
    path, _, _ = _latest(repo)
    monkeypatch.setattr(cli, "open_repository", lambda cfg, target: repo)
    out = tmp_path / "rootfs.tar"
    assert cli.cmd_restore(
        _lock_only(tmp_path), _args(snapshot=path, disk="rootfs", output=str(out), path=None)) == 0
    assert "restored as a tar archive" in capsys.readouterr().out
    _check_restore(out.read_bytes(), tree, tmp_path)


def test_restore_of_one_path_writes_only_what_it_holds(repo, tree, tmp_path, clock, monkeypatch, capsys):
    _backup(repo, TreeDisk(tree))
    path, _, _ = _latest(repo)
    monkeypatch.setattr(cli, "open_repository", lambda cfg, target: repo)
    out = tmp_path / "etc.tar"
    assert cli.cmd_restore(
        _lock_only(tmp_path), _args(snapshot=path, disk="rootfs", output=str(out), path="/etc/")) == 0
    with tarfile.open(out) as t:
        names = sorted(t.getnames())
        assert t.extractfile("./etc/hostname").read() == b"ct7\n"
    assert names == ["./etc", "./etc/hostname", "./etc/passwd", "./etc/passwd.lnk"]  # as tar -C . names them
    assert "etc/ from rootfs" in capsys.readouterr().out

    one = tmp_path / "hostname.tar"
    assert cli.cmd_restore(
        _lock_only(tmp_path), _args(snapshot=path, disk="rootfs", output=str(one), path="etc/hostname")) == 0
    with tarfile.open(one) as t:
        assert t.getnames() == ["./etc/hostname"]
    with pytest.raises(ConfigError, match="not in rootfs"):
        cli.cmd_restore(
        _lock_only(tmp_path), _args(snapshot=path, disk="rootfs", output=str(tmp_path / "x.tar"), path="nowhere"))


def test_a_failed_restore_of_a_container_leaves_no_partial_archive(repo, tree, tmp_path, clock, monkeypatch):
    _backup(repo, TreeDisk(tree))
    path, _, entry = _latest(repo)
    _, catalog = read_dynamic_index(repo.resolve(path) / entry["index"])
    big = next(e for e in load_catalog(catalog, repo.store.read) if e.path == b"var/lib/db.bin")
    repo.store.path_for(big.extents[-1].digest).unlink()  # read once part of the archive is written
    monkeypatch.setattr(cli, "open_repository", lambda cfg, target: repo)
    out = tmp_path / "rootfs.tar"
    with pytest.raises(cli.RestoreFailed, match=f"chunk {big.extents[-1].digest.hex()} missing from the target"):
        cli.cmd_restore(_lock_only(tmp_path), _args(snapshot=path, disk="rootfs", output=str(out), path=None))
    assert not out.exists()


def test_restore_of_one_path_needs_a_disk_backed_up_file_by_file(repo, tree, tmp_path, clock, monkeypatch):
    _backup(repo, TreeDisk(tree), container_format="tar")
    path, _, _ = _latest(repo)
    monkeypatch.setattr(cli, "open_repository", lambda cfg, target: repo)
    with pytest.raises(ConfigError, match="not backed up file by file"):
        cli.cmd_restore(
        _lock_only(tmp_path), _args(snapshot=path, disk="rootfs", output=str(tmp_path / "x.tar"), path="etc"))


def test_list_counts_a_files_disk_by_the_size_of_its_files(repo, tree, clock, monkeypatch, capsys):
    result = _backup(repo, TreeDisk(tree))
    monkeypatch.setattr(cli, "open_repository", lambda cfg, target: repo)
    assert cli.cmd_list(None, _args()) == 0
    assert "1 disk(s)" in capsys.readouterr().out
    assert read_manifest(repo.resolve(_latest(repo)[0]))["disks"][0]["size"] == result.disks[0].size


def test_restore_of_a_hard_link_alone_gives_the_file(repo, tree, tmp_path, clock, monkeypatch):
    _write(tree / "www" / "x")
    os.link(tree / "var" / "lib" / "db.bin", tree / "www" / "db.lnk")  # after var/lib/db.bin in tree order
    _backup(repo, TreeDisk(tree))
    path, _, _ = _latest(repo)
    monkeypatch.setattr(cli, "open_repository", lambda cfg, target: repo)
    out = tmp_path / "www.tar"
    assert cli.cmd_restore(
        _lock_only(tmp_path), _args(snapshot=path, disk="rootfs", output=str(out), path="www")) == 0
    with tarfile.open(out) as t:
        link = t.getmember("./www/db.lnk")
        assert link.isfile() and t.extractfile(link).read() == (tree / "var" / "lib" / "db.bin").read_bytes()


# --------------------------------------------------------------------------- a tree that shrank


@pytest.fixture
def small_limits(monkeypatch):
    """The warning from the first entry and byte, for trees of a few files."""
    monkeypatch.setattr(jobs, "SHRINK_MIN_ENTRIES", 1)
    monkeypatch.setattr(jobs, "SHRINK_MIN_BYTES", 1)


def test_a_tree_much_smaller_than_the_previous_backup_is_warned(repo, tree, clock, caplog, small_limits):
    # Seen on a node: a walk that entered no directory gave 22 entries instead of 50 444, "OK"
    _backup(repo, TreeDisk(tree))
    _, _, before = _latest(repo)
    for name in ("etc", "var"):
        shutil.rmtree(tree / name)
    with caplog.at_level(logging.WARNING):
        result = _backup(repo, TreeDisk(tree), full_read=True)
    assert result.ok  # kept: a container may really have been emptied
    _, _, entry = _latest(repo)
    assert entry["files"]["entries"] < before["files"]["entries"] * jobs.SHRINK_RATIO
    assert "less than half of the previous backup" in entry["warning"]
    assert f"{entry['files']['entries']} entries instead of {before['files']['entries']}" in entry["warning"]
    assert "of files instead of" in entry["warning"]
    assert "rootfs: less than half of the previous backup" in caplog.text
    # not counted as the full read it was asked to be: the next one is not put off
    assert entry["full_read"] == before["full_read"]


def test_a_tree_that_did_not_shrink_has_no_warning(repo, tree, clock, caplog, small_limits):
    _backup(repo, TreeDisk(tree))
    _write(tree / "etc" / "new.conf", b"x")
    with caplog.at_level(logging.WARNING):
        _backup(repo, TreeDisk(tree))
    _, _, entry = _latest(repo)
    assert "warning" not in entry and "less than half" not in caplog.text


def test_a_tree_smaller_than_the_tar_archive_before_is_warned(repo, tree, clock, small_limits):
    disk = TreeDisk(tree, scan=False)
    disk.tar = b"a tar archive " * (1024 * 1024)  # 14 MiB, the tree about 2 MiB
    _backup(repo, disk)
    _backup(repo, TreeDisk(tree))
    _, _, entry = _latest(repo)
    assert "of files instead of 14.0 MiB" in entry["warning"] and "entries instead of" not in entry["warning"]


def test_the_warning_needs_a_previous_backup_of_the_disk_that_was_large_enough():
    big = {"disks": [{"key": "rootfs", "size": 10 * jobs.SHRINK_MIN_BYTES, "files": {"entries": 10 * jobs.SHRINK_MIN_ENTRIES}}]}
    assert "entries instead of" in jobs._shrunk("rootfs", big, 22, 10 * jobs.SHRINK_MIN_BYTES)
    assert jobs._shrunk("rootfs", big, 9 * jobs.SHRINK_MIN_ENTRIES, 9 * jobs.SHRINK_MIN_BYTES) == ""
    assert jobs._shrunk("mp0", big, 0, 0) == ""  # no previous backup of this disk
    assert jobs._shrunk("rootfs", None, 0, 0) == ""
    small = {"disks": [{"key": "rootfs", "size": jobs.SHRINK_MIN_BYTES - 1, "files": {"entries": jobs.SHRINK_MIN_ENTRIES - 1}}]}
    assert jobs._shrunk("rootfs", small, 0, 0) == ""  # a small tree may halve
    odd = {"disks": [{"key": "rootfs", "size": "big", "files": []}, "not a disk"]}
    assert jobs._shrunk("rootfs", odd, 0, 0) == ""
