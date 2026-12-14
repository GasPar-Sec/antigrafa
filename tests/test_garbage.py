"""Garbage collection: the chunks no backup uses removed, nothing else; stopped before
the first removal when a backup cannot be read; the gc job and ``antigrafa gc``."""

import json
import logging
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_cleanup import _backup
from test_cli import _reset_logging, config, repo_dir  # noqa: F401 - fixtures
from test_files_backup import TreeDisk, clock, tree  # noqa: F401 - fixtures
from test_files_backup import _backup as _files_backup

from antigrafa import cli, garbage
from antigrafa import scheduler as sched
from antigrafa.config import Config, ConfigError, JobConfig, SchedulerConfig, Tuning, load_config
from antigrafa.index import read_dynamic_index, read_index
from antigrafa.progress import Progress
from antigrafa.restore import disk_digests
from antigrafa.runlock import RunLock
from antigrafa.targets import INSTANCE_FILE, TRASH_DIR, Repository, TargetConfig

T0 = datetime(2026, 11, 1, 22, 30, tzinfo=timezone.utc)
DAY = timedelta(days=1)


@pytest.fixture
def repo(tmp_path):
    r = Repository(TargetConfig(name="nas", path=str(tmp_path / "nas")))
    r.open()
    return r


def _chunks(repo):
    return sorted(p.name for p in repo.store.chunk_dir.glob("*/*") if not p.name.startswith("."))


def _used(repo):
    """Every chunk the backups of ``repo`` use, as hex names."""
    used = set()
    for path, manifest in repo.list_snapshots():
        for disk in manifest["disks"]:
            used.update(d.hex() for d in disk_digests(repo.store, repo.root / path, disk)[0])
    return used


CHUNK_SIZE = 64 * 1024  # as test_cleanup._backup writes them (test_cli.CHUNK)


def _digests(repo, path):
    return read_index(repo.root / path / "scsi0.img.fidx")[2]


def _add_chunk(repo, path, digest):
    """One more chunk in the disk of a backup."""
    from antigrafa.index import write_index

    digests = _digests(repo, path) + [digest]
    write_index(repo.root / path / "scsi0.img.fidx", len(digests) * CHUNK_SIZE, CHUNK_SIZE, digests)


def _whole(repo):
    """Every backup left reads whole."""
    for path, manifest in repo.list_snapshots():
        for disk in manifest["disks"]:
            for digest in disk_digests(repo.store, repo.root / path, disk)[0]:
                repo.store.read(digest)
    return True


# --------------------------------------------------------------------------- what goes


def test_only_the_chunks_of_deleted_backups_go(repo):
    old, kept = _backup(repo, T0), _backup(repo, T0 + DAY)
    other = _backup(repo, T0, guest="101")
    before = _chunks(repo)
    repo.delete_backup(old)
    result = garbage.collect(repo)
    assert result.removed == 1 and result.backups == 2 and result.marked == 3  # shared zero chunk + 2 of their own
    assert set(_chunks(repo)) == _used(repo) and len(before) - len(_chunks(repo)) == 1
    assert result.removed_bytes > 0 and result.kept == 3 and _whole(repo)
    assert not result.error and not result.failed and not result.cancelled
    assert garbage.collect(repo).removed == 0  # nothing more the second time
    assert {kept, other} == {p.replace(os.sep, "/") for p, _ in repo.list_snapshots()}


def test_a_dry_run_removes_nothing(repo):
    old = _backup(repo, T0)
    _backup(repo, T0 + DAY)
    repo.delete_backup(old)
    before = _chunks(repo)
    result = garbage.collect(repo, dry_run=True)
    assert result.removed == 1 and _chunks(repo) == before
    assert garbage.report_line(result, dry_run=True).startswith(
        "Garbage collection on nas: 1 chunk(s) would be removed (")


def test_a_target_with_no_backup_left_is_emptied(repo):
    repo.delete_backup(_backup(repo, T0))
    result = garbage.collect(repo)
    assert result.removed == 2 and _chunks(repo) == [] and result.backups == 0
    assert list(repo.store.chunk_dir.iterdir()) == []  # the empty folders go too


def test_a_container_backed_up_file_by_file_keeps_its_catalog_and_files(tmp_path, tree, clock):
    repo = Repository(TargetConfig(name="t", path=str(tmp_path / "repo")))
    repo.open()
    _files_backup(repo, TreeDisk(tree))
    (tree / "etc" / "hostname").write_bytes(b"renamed\n")
    (tree / "var" / "lib" / "db.bin").write_bytes(os.urandom(300_000))
    _files_backup(repo, TreeDisk(tree))
    first, _ = repo.list_snapshots()[0]
    path, manifest = repo.list_snapshots()[-1]
    _, catalog = read_dynamic_index(repo.root / path / manifest["disks"][0]["index"])
    repo.delete_backup(first)
    result = garbage.collect(repo)
    assert result.removed > 0 and set(_chunks(repo)) == _used(repo)
    assert {d.hex() for _, d in catalog} <= set(_chunks(repo))  # the catalog's own chunks
    assert _whole(repo)


# --------------------------------------------------------------------------- the space of a deletion


def _listed(repo, *paths):
    from antigrafa.cleanup import list_backups

    return [b for b in list_backups(repo) if b.path in paths]


def test_deleting_with_free_removes_only_the_chunks_no_other_backup_uses(repo, caplog):
    caplog.set_level(logging.INFO)
    orphan = _unused_chunk(repo)  # a chunk a garbage collection would remove: not a candidate
    old, mine = _backup(repo, T0, guest="101"), _backup(repo, T0 + DAY, guest="101")
    shared = repo.store.insert(os.urandom(CHUNK_SIZE))  # used by mine and by a backup kept
    _add_chunk(repo, mine, shared)
    kept = _backup(repo, T0, guest="102")
    _add_chunk(repo, kept, shared)
    before = set(_chunks(repo))
    deleted, freed = garbage.delete_and_free(repo, _listed(repo, old, mine), by="the command line", user="alice")
    assert [b.path for b in deleted.deleted] == [old, mine] and not deleted.failed
    assert freed.candidates == 4 and freed.removed == 2 and freed.still_used == 2 and freed.removed_bytes > 0
    gone = before - set(_chunks(repo))
    assert len(gone) == 2 and shared.hex() not in gone and set(orphan) - set(_chunks(repo)) == set()
    assert _whole(repo) and not freed.error and not freed.unknown
    line = garbage.free_line(freed)
    assert line.startswith("Space freed on nas: 2 chunk(s) removed (") and line.endswith(
        "), 2 still used by other backups")
    assert line in caplog.text and f"backup {old} deleted (VM 101 (web), by the command line, alice)" in caplog.text


def test_deleting_with_free_counts_first_in_a_dry_run(repo):
    old, _ = _backup(repo, T0), _backup(repo, T0 + DAY)
    before = _chunks(repo)
    deleted, freed = garbage.delete_and_free(repo, _listed(repo, old), by="t", dry_run=True)
    assert deleted is None and freed.candidates == 2 and freed.removed == 1 and freed.still_used == 1
    assert _chunks(repo) == before and len(repo.list_snapshots()) == 2  # nothing done
    assert "1 chunk(s) would be removed" in garbage.free_line(freed, dry_run=True)
    _, done = garbage.delete_and_free(repo, _listed(repo, old), by="t")
    assert (done.removed, done.removed_bytes) == (freed.removed, freed.removed_bytes)


def test_the_last_backup_deleted_with_free_takes_every_chunk(repo):
    _, freed = garbage.delete_and_free(repo, _listed(repo, _backup(repo, T0)), by="t")
    assert freed.removed == 2 and _chunks(repo) == []


def test_a_backup_left_that_cannot_be_read_keeps_every_chunk(repo, caplog):
    old = _backup(repo, T0)
    broken = _backup(repo, T0, guest="102")
    (repo.root / broken / "manifest.json").write_bytes(b"{")
    before = _chunks(repo)
    deleted, freed = garbage.delete_and_free(repo, _listed(repo, old), by="t")
    assert [b.path for b in deleted.deleted] == [old] and _chunks(repo) == before  # deleted, nothing freed
    assert freed.removed == 0 and freed.error.startswith(
        f"no chunk removed, a backup left cannot be read: {broken}: manifest unreadable")
    assert garbage.free_line(freed) == f"Space on nas not freed: {freed.error}"
    assert freed.error in caplog.text


def test_the_chunks_of_an_unreadable_backup_deleted_are_left_to_a_garbage_collection(repo, caplog):
    broken, old = _backup(repo, T0, guest="102"), _backup(repo, T0)
    (repo.root / broken / "scsi0.img.fidx").write_bytes(b"not an index")
    chosen = _listed(repo, broken, old)
    deleted, freed = garbage.delete_and_free(repo, chosen, by="t")
    assert len(deleted.deleted) == 2 and freed.unknown == [broken] and freed.candidates == 2
    assert freed.removed == 2  # old's chunks (the zero chunk too: no backup is left)
    assert len(_chunks(repo)) == 1 and garbage.collect(repo).removed == 1  # broken's own chunk, unknown until then
    assert "the chunks of 1 unreadable backup(s) are left to a garbage collection" in garbage.free_line(freed)
    assert f"chunks of {broken} unknown, left to a garbage collection" in caplog.text


def test_a_backup_not_deleted_frees_nothing_of_its_own(repo, monkeypatch):
    first, second = _backup(repo, T0), _backup(repo, T0, guest="101")
    real = Repository.delete_backup

    def refused(self, name):
        if name == second:
            raise PermissionError(13, "Access is denied")
        real(self, name)

    monkeypatch.setattr(Repository, "delete_backup", refused)
    deleted, freed = garbage.delete_and_free(repo, _listed(repo, first, second), by="t")
    assert [b.path for b, _ in deleted.failed] == [second]
    assert freed.candidates == 2 and freed.removed == 1 and _whole(repo)  # first's own chunk only


def test_a_deletion_cancelled_frees_nothing(repo):
    old = _backup(repo, T0)
    cancel = threading.Event()
    cancel.set()
    before = _chunks(repo)
    deleted, freed = garbage.delete_and_free(repo, _listed(repo, old), by="t", cancel=cancel)
    assert deleted.deleted == [] and _chunks(repo) == before
    assert freed.error == "cancelled: the space is freed by the next garbage collection"


def test_a_chunk_freed_that_cannot_be_removed_or_is_gone(repo, monkeypatch, caplog):
    old = _backup(repo, T0)
    [own] = [d for d in _digests(repo, old) if d != repo.store.insert(bytes(CHUNK_SIZE))]
    zero = repo.store.insert(bytes(CHUNK_SIZE))
    real = Path.unlink

    def unlink(self, missing_ok=False):
        if self.name == own.hex():
            raise PermissionError(13, "Access is denied")
        real(self, missing_ok=missing_ok)

    repo.store.path_for(zero).unlink()  # gone meanwhile: not an error
    monkeypatch.setattr(Path, "unlink", unlink)
    _, freed = garbage.delete_and_free(repo, _listed(repo, old), by="t")
    assert freed.failed == 1 and freed.removed == 0 and freed.still_used == 1
    assert "1 chunk(s) could not be removed" in garbage.free_line(freed)
    assert f"chunk {own.hex()} not removed" in caplog.text


def test_deleting_a_container_backed_up_file_by_file_frees_what_a_collection_would(tmp_path, tree, clock):
    from antigrafa.cleanup import list_backups

    repo = Repository(TargetConfig(name="t", path=str(tmp_path / "repo")))
    repo.open()
    _files_backup(repo, TreeDisk(tree))
    (tree / "var" / "lib" / "db.bin").write_bytes(os.urandom(300_000))
    _files_backup(repo, TreeDisk(tree))
    first = list_backups(repo)[0]
    _, counted = garbage.delete_and_free(repo, [first], by="t", dry_run=True)
    _, freed = garbage.delete_and_free(repo, [first], by="t")
    assert freed.removed == counted.removed > 0 and set(_chunks(repo)) == _used(repo) and _whole(repo)
    assert garbage.collect(repo).removed == 0  # nothing left for a garbage collection


# --------------------------------------------------------------------------- its progress


class Phases(Progress):
    """A progress that records each task with the total announced when it started."""

    def __init__(self):
        super().__init__(unit="items", enabled=False)
        self.started = []

    def task(self, total=None, name="", approximate=False):
        task = super().task(total, name=name, approximate=approximate)
        self.started.append((name, total, self._overall()[0]))  # the overall total, this task in
        return task


def test_the_garbage_collection_counts_the_backups_read_then_the_folders_swept(repo):
    old, _ = _backup(repo, T0), _backup(repo, T0 + DAY)
    repo.delete_backup(old)
    folders = len([p for p in repo.store.chunk_dir.iterdir() if p.is_dir()])
    progress = Phases()
    result = garbage.collect(repo, progress=progress)
    # The sweep is announced from the start: the overall total never shrinks
    assert progress.started == [("nas: backups read", 1, 1 + folders),
                                ("nas: chunk folders swept", folders, 1 + folders)]
    snap = progress.snapshot()
    assert snap["done"] == snap["total"] == result.backups + folders and snap["percent"] == 100
    assert snap["tasks"] == [] and snap["unit"] == "items"


def test_a_garbage_collection_stopped_drops_the_sweep_it_announced(repo):
    broken = _backup(repo, T0)
    (repo.root / broken / "manifest.json").write_bytes(b"{")
    progress = Phases()
    assert garbage.collect(repo, progress=progress).error
    assert [name for name, _, _ in progress.started] == ["nas: backups read"]
    assert progress.snapshot()["total"] == 1


def test_freeing_the_space_counts_the_backups_left_then_the_chunks_checked(repo):
    old, _ = _backup(repo, T0), _backup(repo, T0 + DAY)
    progress = Phases()
    _, freed = garbage.delete_and_free(repo, _listed(repo, old), by="t", progress=progress)
    assert progress.started == [("nas: backups read", 1, 3), ("nas: chunks of the deleted backups", 2, 3)]
    assert progress.snapshot()["done"] == 3 and freed.removed == 1
    broken = _backup(repo, T0, guest="102")
    (repo.root / broken / "manifest.json").write_bytes(b"{")
    progress = Phases()
    garbage.delete_and_free(repo, _listed(repo, _backup(repo, T0, guest="103")), by="t", progress=progress)
    assert [name for name, _, _ in progress.started] == ["nas: backups read"]  # stopped: nothing checked


def test_gc_shows_its_progress_on_the_terminal(gc_config, capsys):
    assert cli.main(["-c", gc_config.path, "--progress", "gc"]) == 0
    captured = capsys.readouterr()
    assert "gc " in captured.err and "local: " in captured.err  # the bar, then erased for the summary
    assert "Garbage collection on local: 1 chunk(s) removed" in captured.out


# --------------------------------------------------------------------------- what stops it


def _unused_chunk(repo):
    old = _backup(repo, T0)
    _backup(repo, T0 + DAY)
    repo.delete_backup(old)
    return _chunks(repo)


def test_an_unreadable_manifest_stops_it_before_any_removal(repo, caplog):
    _unused_chunk(repo)
    broken = _backup(repo, T0, guest="102")
    (repo.root / broken / "manifest.json").write_bytes(b"{")
    before = _chunks(repo)
    result = garbage.collect(repo)
    assert _chunks(repo) == before and result.removed == 0
    assert result.error.startswith(f"stopped, nothing removed: {broken}: manifest unreadable")
    assert result.error.endswith("(antigrafa delete removes a backup that cannot be read)")
    assert garbage.report_line(result) == f"Garbage collection on nas: {result.error}"
    assert "garbage collection stopped, nothing removed" in caplog.text


def test_a_missing_index_stops_it(repo):
    _unused_chunk(repo)
    kept = _backup(repo, T0, guest="102")
    (repo.root / kept / "scsi0.img.fidx").unlink()
    before = _chunks(repo)
    result = garbage.collect(repo)
    assert result.error.startswith(f"stopped, nothing removed: {kept}: disk scsi0: ") and _chunks(repo) == before


def test_a_missing_catalog_chunk_stops_it(tmp_path, tree, clock):
    repo = Repository(TargetConfig(name="t", path=str(tmp_path / "repo")))
    repo.open()
    _files_backup(repo, TreeDisk(tree))
    path, manifest = repo.list_snapshots()[-1]
    _, catalog = read_dynamic_index(repo.root / path / manifest["disks"][0]["index"])
    repo.store.path_for(catalog[0][1]).unlink()  # the files it points to are unknown
    before = _chunks(repo)
    result = garbage.collect(repo)
    assert "disk rootfs: " in result.error and _chunks(repo) == before


# --------------------------------------------------------------------------- what else it cleans


def test_an_unfinished_backup_goes_with_its_chunks_and_empty_folders(repo, caplog):
    kept = _backup(repo, T0)
    killed = repo.create_snapshot_dir("cluster1", "vm", "300", T0)  # a run killed: no manifest
    digest = repo.store.insert(os.urandom(64))
    from antigrafa.index import write_index

    write_index(killed / "scsi0.img.fidx", 64, 64, [digest])
    with caplog.at_level(logging.INFO):
        result = garbage.collect(repo)
    assert result.unfinished == ["cluster1/vm/300/2026-11-01T22-30-00Z"]
    assert not (repo.root / "cluster1" / "vm" / "300").exists()  # its guest folder too
    assert (repo.root / "cluster1" / "vm").is_dir() and digest.hex() not in _chunks(repo)
    assert "unfinished backup cluster1/vm/300/2026-11-01T22-30-00Z removed" in caplog.text
    assert "1 unfinished backup(s) removed" in garbage.report_line(result)
    assert [p.replace(os.sep, "/") for p, _ in repo.list_snapshots()] == [kept]


def test_the_last_backup_of_a_source_takes_its_folders_with_it(repo):
    killed = repo.create_snapshot_dir("lab", "ct", "7", T0)
    garbage.collect(repo)
    assert not (repo.root / "lab").exists() and not killed.exists()


def test_the_folder_of_a_guest_with_no_backup_left_goes(repo):
    repo.delete_backup(_backup(repo, T0, guest="100"))
    kept = _backup(repo, T0, guest="101")
    (repo.root / "cluster1" / "vm" / "102").mkdir()
    (repo.root / "other-machine" / "cluster1").mkdir(parents=True)  # not a source of ours
    garbage.collect(repo)
    assert sorted(p.name for p in (repo.root / "cluster1" / "vm").iterdir()) == ["101"]
    assert (repo.root / "other-machine" / "cluster1").is_dir()
    assert [p.replace(os.sep, "/") for p, _ in repo.list_snapshots()] == [kept]


def test_a_dry_run_lists_the_unfinished_backups_and_keeps_them(repo):
    killed = repo.create_snapshot_dir("cluster1", "vm", "300", T0)
    result = garbage.collect(repo, dry_run=True)
    assert result.unfinished == ["cluster1/vm/300/2026-11-01T22-30-00Z"] and killed.is_dir()
    assert "1 unfinished backup(s) would be removed" in garbage.report_line(result, dry_run=True)


def test_the_trash_is_emptied(repo):
    (repo.root / TRASH_DIR / "old").mkdir(parents=True)
    garbage.collect(repo)
    assert list((repo.root / TRASH_DIR).iterdir()) == []


def test_temporary_files_go_and_anything_else_stays(repo):
    _backup(repo, T0)
    folder = next(repo.store.chunk_dir.iterdir())
    (folder / ".abcd.1.2.tmp").write_bytes(b"half a chunk")
    (folder / "notes.txt").write_text("not a chunk")
    (folder / ("z" * 64)).write_text("not a digest")
    (repo.store.chunk_dir / "README").write_text("a file among the chunk folders")
    assert garbage.collect(repo, dry_run=True).temporary == 1 and (folder / ".abcd.1.2.tmp").exists()
    result = garbage.collect(repo)
    assert result.temporary == 1 and not (folder / ".abcd.1.2.tmp").exists()
    assert (repo.store.chunk_dir / "README").exists()
    assert (folder / "notes.txt").exists() and (folder / ("z" * 64)).exists()
    assert "1 temporary file(s) removed" in garbage.report_line(result)


def test_a_cancel_stops_the_sweep(repo):
    repo.delete_backup(_backup(repo, T0))
    cancel = threading.Event()
    cancel.set()
    result = garbage.collect(repo, cancel=cancel)
    assert result.cancelled and result.removed == 0 and len(_chunks(repo)) == 2
    assert garbage.report_line(result).endswith("(cancelled before the end)")


def test_a_chunk_that_cannot_be_removed_is_reported(repo, monkeypatch, caplog):
    repo.delete_backup(_backup(repo, T0))
    real = Path.unlink
    stuck = repo.store.chunk_dir.glob("*/*").__next__().name

    def unlink(self, missing_ok=False):
        if self.name == stuck:
            raise PermissionError("read-only")
        return real(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    result = garbage.collect(repo)
    assert result.failed == 1 and result.removed == 1 and _chunks(repo) == [stuck]
    assert f"chunk {stuck} not removed: read-only" in caplog.text
    assert "1 chunk(s) could not be removed" in garbage.report_line(result)
    assert garbage.summary([result])["error"] == "nas: 1 chunk(s) not removed"


def test_a_chunk_removed_meanwhile_is_not_an_error(repo, monkeypatch):
    repo.delete_backup(_backup(repo, T0))
    real = Path.stat

    def gone(self, *args, **kwargs):
        if self.parent.parent == repo.store.chunk_dir:
            raise FileNotFoundError(self)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", gone)
    result = garbage.collect(repo)
    assert result.removed == 0 and not result.failed


# --------------------------------------------------------------------------- targets


@pytest.fixture
def lab(tmp_path):
    cfg = Config(
        sources={"cluster1": SimpleNamespace(name="cluster1")},
        targets={name: TargetConfig(name=name, path=str(tmp_path / name)) for name in ("nas", "usb")},
        tuning=Tuning(chunk_size_mib=1),
        jobs={},
        scheduler=SchedulerConfig(data_dir=str(tmp_path / "sched")),
    )
    (tmp_path / "nas").mkdir()
    repo = Repository(cfg.targets["nas"])
    repo.open()
    repo.delete_backup(_backup(repo, T0))
    _backup(repo, T0 + DAY)
    cfg.targets["usb"] = TargetConfig(name="usb", path=str(tmp_path / "unplugged" / "usb"))
    return SimpleNamespace(cfg=cfg, repo=repo)


def test_collect_targets_goes_on_after_a_target_that_fails(lab, caplog):
    caplog.set_level(logging.INFO)
    results = garbage.collect_targets(lab.cfg, ["usb", "nas"])
    assert results[0].error and results[1].removed == 1
    assert (lab.repo.root / INSTANCE_FILE).is_file()  # the folder claimed before writing
    assert garbage.summary(results)["error"].startswith("usb: ")
    assert "Garbage collection on nas: 1 chunk(s) removed" in caplog.text


def test_a_dry_run_claims_nothing(lab):
    [result] = garbage.collect_targets(lab.cfg, ["nas"], dry_run=True)
    assert result.removed == 1 and not (lab.repo.root / INSTANCE_FILE).exists()


def test_a_folder_of_another_machine_is_never_collected(lab):
    (lab.repo.root / INSTANCE_FILE).write_text(json.dumps({"machine_id": "someone else", "host": "b"}))
    before = _chunks(lab.repo)
    [result] = garbage.collect_targets(lab.cfg, ["nas"])
    assert "belongs to another Antigrafa machine (b)" in result.error and _chunks(lab.repo) == before


def test_targets_cancelled_before_their_turn(lab):
    cancel = threading.Event()
    cancel.set()
    assert [r.error for r in garbage.collect_targets(lab.cfg, ["nas", "usb"], cancel=cancel)] == ["cancelled"] * 2


# --------------------------------------------------------------------------- the job


def test_a_gc_job_collects_every_target_and_records_it(lab, caplog):
    caplog.set_level(logging.INFO)
    lab.cfg.targets.pop("usb")
    lab.cfg.jobs = {"gc": JobConfig(name="gc", type="gc", schedule="0 3 * * 0")}
    result, lines = sched.execute_job(lab.cfg, lab.cfg.jobs["gc"], by="scheduler")
    assert {k: result[k] for k in ("kind", "state", "removed", "kept", "error")} == {
        "kind": "gc", "state": "ok", "removed": 1, "kept": 2, "error": ""}
    assert result["removed_bytes"] > 0 and lines[0].startswith("Garbage collection on nas: 1 chunk(s) removed")
    assert sched.read_job_state(lab.cfg.scheduler.directory, "gc")["last"] == result
    assert "job gc: garbage collection on nas" in caplog.text and "job gc ended: ok" in caplog.text


def test_a_gc_job_on_one_target_that_fails(lab):
    lab.cfg.jobs = {"gc": JobConfig(name="gc", type="gc", target="usb", schedule="0 3 * * 0")}
    result, _ = sched.execute_job(lab.cfg, lab.cfg.jobs["gc"], by="cli")
    assert result["state"] == "failed" and result["error"].startswith("usb: ")
    assert len(_chunks(lab.repo)) == 3  # nas not touched


def test_a_cancelled_gc_job(lab):
    lab.cfg.jobs = {"gc": JobConfig(name="gc", type="gc", schedule="0 3 * * 0")}
    cancel = threading.Event()
    cancel.set()
    result, _ = sched.execute_job(lab.cfg, lab.cfg.jobs["gc"], by="cli", cancel=cancel)
    assert result["state"] == "cancelled" and len(_chunks(lab.repo)) == 3


def test_a_gc_job_is_followed_as_a_gc(lab):
    from antigrafa.liverun import LiveRun

    lab.cfg.targets.pop("usb")
    lab.cfg.jobs = {"gc": JobConfig(name="gc", type="gc", schedule="0 3 * * 0")}
    with LiveRun(lab.cfg.scheduler.directory, "gc", by="cli", publish=60) as live:
        sched.execute_job(lab.cfg, lab.cfg.jobs["gc"], by="cli", live=live)
    data = json.loads(live.path.read_text())
    assert data["kind"] == "gc" and data["state"] == "ok" and data["target"] == "nas"
    assert live.progress.unit == "items" and live.progress.done == live.progress.total > 0  # followed on the page


def test_a_gc_job_run_from_the_page_reports_its_progress(lab):
    lab.cfg.targets.pop("usb")
    progress = Progress(unit="items", enabled=False)
    result, _ = sched.execute_gc(lab.cfg, JobConfig(name="gc", type="gc", schedule="0 3 * * 0"), by="web",
                                 progress=progress)
    assert result["removed"] == 1 and progress.done == progress.total > 0


def test_the_scheduler_takes_the_lock_as_a_gc(lab):
    lab.cfg.jobs = {"gc": JobConfig(name="gc", type="gc", schedule="0 3 * * 0")}
    seen = {}

    def execute(cfg, job, **kwargs):
        seen.update(RunLock(cfg.scheduler.directory).holder())
        return {}, []

    sched.Scheduler("x", load=lambda path: lab.cfg, execute=execute).run_job("gc")
    assert seen["what"] == "gc"


def test_a_gc_job_in_the_configuration(tmp_path):
    path = tmp_path / "antigrafa.toml"
    path.write_text(f'[target.nas]\npath = "{tmp_path.as_posix()}"\n[target.usb]\npath = "{tmp_path.as_posix()}"\n'
                    '[job.gc]\ntype = "gc"\nschedule = "0 3 * * 0"\n')
    cfg = load_config(path)
    assert cfg.jobs["gc"].type == "gc" and cfg.jobs["gc"].target == ""
    summary = {j["name"]: j for j in sched.job_summaries(cfg)}["gc"]
    assert summary["what"] == "chunks no backup uses removed from every target" and summary["type"] == "gc"
    path.write_text(path.read_text() + "keep_last = 3\n")
    with pytest.raises(ConfigError, match=r"\[job.gc\]: keep_last: only for a backup job; a gc job removes the "
                                          "chunks no backup uses"):
        load_config(path)


# --------------------------------------------------------------------------- the command


@pytest.fixture
def gc_config(config, repo_dir):
    """The command line's target with a deleted backup, and one left."""
    repo = Repository(TargetConfig(name="local", path=str(repo_dir)))
    repo.open()
    repo.delete_backup(_backup(repo, T0, source="cluster1"))
    _backup(repo, T0 + DAY, source="cluster1")
    repo.create_snapshot_dir("cluster1", "vm", "300", T0)  # a run killed
    return SimpleNamespace(path=config, repo=repo)


def test_gc_dry_run_counts_what_it_would_remove_and_changes_nothing(gc_config, capsys):
    assert cli.main(["-c", gc_config.path, "gc", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "Garbage collection on local: 1 chunk(s) would be removed" in out
    assert "  unfinished backup to remove: cluster1/vm/300/2026-11-01T22-30-00Z" in out
    assert "dry run: nothing changed" in out and len(_chunks(gc_config.repo)) == 3


def test_gc_removes_unused_chunks_and_unfinished_backups(gc_config, capsys):
    assert cli.main(["-c", gc_config.path, "gc", "--target", "local"]) == 0
    out = capsys.readouterr().out
    assert "Garbage collection on local: 1 chunk(s) removed" in out and "1 unfinished backup(s) removed" in out
    assert "  unfinished backup removed: cluster1/vm/300/2026-11-01T22-30-00Z" in out
    assert len(_chunks(gc_config.repo)) == 2 and _whole(gc_config.repo)


def test_delete_with_gc_counts_then_frees_the_space(gc_config, capsys):
    repo = gc_config.repo
    [(path, _)] = repo.list_snapshots()
    name = path.replace(os.sep, "/")
    assert cli.main(["-c", gc_config.path, "delete", "--gc", "--dry-run", name]) == 0
    out = capsys.readouterr().out
    assert "Space freed on local: 2 chunk(s) would be removed (" in out and "dry run: 1 backup(s)" in out
    assert len(_chunks(repo)) == 3 and len(repo.list_snapshots()) == 1
    assert cli.main(["-c", gc_config.path, "delete", "--gc", "--yes", name]) == 0
    out = capsys.readouterr().out
    assert "1 backup(s) deleted\n" in out and "antigrafa gc frees" not in out
    assert "Space freed on local: 2 chunk(s) removed (" in out and ", 0 still used by other backups" in out
    assert len(_chunks(repo)) == 1  # the chunk of the backup deleted before: left to a garbage collection


def test_delete_with_gc_that_cannot_free_fails(gc_config, capsys):
    repo = gc_config.repo
    [(path, _)] = repo.list_snapshots()
    broken = _backup(repo, T0 + 2 * DAY, source="cluster1", guest="102")
    (repo.root / broken / "manifest.json").write_bytes(b"{")
    assert cli.main(["-c", gc_config.path, "delete", "--gc", "--yes", path.replace(os.sep, "/")]) == 1
    assert "Space on local not freed: no chunk removed, a backup left cannot be read" in capsys.readouterr().out


def test_gc_waits_until_no_backup_runs(gc_config, tmp_path, quick_lock, caplog):
    caplog.set_level(logging.INFO)
    lock = RunLock(tmp_path / "scheduler")
    assert lock.try_acquire({"by": "scheduler", "job": "nightly"})
    timer = threading.Timer(0.3, lock.release)
    timer.start()
    try:
        assert cli.main(["-c", gc_config.path, "gc"]) == 0
    finally:
        timer.join()
    assert "waiting until no backup or restore runs (now: job nightly (started by the scheduler)" in caplog.text
    assert len(_chunks(gc_config.repo)) < 3  # collected once the backup ended


def test_gc_reports_a_backup_that_cannot_be_read(gc_config, capsys):
    path, _ = gc_config.repo.list_snapshots()[0]
    (gc_config.repo.root / path / "manifest.json").write_bytes(b"{")
    assert cli.main(["-c", gc_config.path, "gc"]) == 1
    assert "stopped, nothing removed" in capsys.readouterr().out and len(_chunks(gc_config.repo)) == 3


def test_job_list_shows_the_last_gc(gc_config, capsys):
    with open(gc_config.path, "a") as f:
        f.write('[job.gc]\ntype = "gc"\nschedule = "0 3 * * 0"\n')
    cfg = load_config(gc_config.path)
    sched.execute_job(cfg, cfg.jobs["gc"], by="cli")
    assert cli.main(["-c", gc_config.path, "job", "list"]) == 0
    out = capsys.readouterr().out
    assert "  what:  chunks no backup uses removed from every target" in out
    assert ", 1 chunk(s) removed (" in out


# --------------------------------------------------------------------------- real backups of every format

MiB = 1024 * 1024
SHARED = os.urandom(MiB)  # one chunk of data that every guest below holds


def _tar_disk(data):
    """A container root file system read as one tar archive (``container_format = "tar"``)."""
    from test_jobs import MemoryDisk

    disk = MemoryDisk("rootfs", data)
    disk.format = "tar"
    return disk


def _raw(disk):
    """The bytes a restore of a raw or tar disk gives back (zero chunks are not stored)."""
    out = b"".join(chunk if chunk is not None else bytes(disk.chunk_size) for chunk in disk.chunks())
    return out[: disk.size]


def _run_backups(repo, platform, guests):
    from antigrafa.jobs import BackupRunner

    runner = BackupRunner(Tuning(chunk_size_mib=1, container_format="files"), platform, repo)
    try:
        results = runner.run(guests)
    finally:
        runner.close()
    assert all(r.ok for r in results), [r.error for r in results]


@pytest.fixture
def every_format(tmp_path, tree, clock):
    """Two backups of a VM (raw), a container read as tar and a container read file by file
    ("files"), every one holding the same 1 MiB chunk; then the first backup of each deleted."""
    from test_jobs import MemoryDisk, MemoryPlatform
    from test_treestore import _write

    from antigrafa.platforms.base import Guest

    repo = Repository(TargetConfig(name="nas", path=str(tmp_path / "nas")))
    repo.open()
    guests = [Guest("100", "vm", "web", "pve1"), Guest("200", "ct", "dns", "pve1"), Guest("300", "ct", "files", "pve1")]
    _write(tree / "shared.bin", SHARED)
    vm, ct = MemoryDisk("scsi0", SHARED + os.urandom(MiB)), _tar_disk(SHARED + os.urandom(MiB))
    platform = MemoryPlatform(guests, {"100": [vm], "200": [ct], "300": [TreeDisk(tree)]})
    _run_backups(repo, platform, guests)
    first = {p.replace(os.sep, "/") for p, _ in repo.list_snapshots()}
    vm.data, ct.data = SHARED + os.urandom(MiB), SHARED + os.urandom(MiB)  # each guest changes
    (tree / "var" / "lib" / "db.bin").write_bytes(os.urandom(MiB + 777))
    _run_backups(repo, platform, guests)
    kept = {p.replace(os.sep, "/") for p, _ in repo.list_snapshots()} - first
    for path in sorted(first):
        repo.delete_backup(path)
    return SimpleNamespace(repo=repo, tree=tree, vm=vm, ct=ct, kept=kept, before=set(_chunks(repo)))


def _check_every_backup_restores(repo, every_format, tmp_path):
    """Each backup left restores to what its guest held when it was backed up."""
    from antigrafa import restore
    from test_files_backup import _check_restore

    for path, manifest in repo.list_snapshots():
        [disk] = restore.backup_disks(repo, repo.resolve(path), manifest)
        guest = manifest["guest"]["id"]
        if guest == "100":
            assert _raw(disk) == every_format.vm.data
        elif guest == "200":
            assert disk.format == "tar" and _raw(disk) == every_format.ct.data
        else:
            _check_restore(b"".join(disk.chunks()), every_format.tree, tmp_path)


@pytest.mark.parametrize("how", ["garbage collection", "deletion that frees its space"])
def test_a_chunk_shared_by_every_format_survives_and_every_backup_left_restores(every_format, tmp_path, how):
    from antigrafa.chunkstore import digest_of

    repo = every_format.repo
    shared = digest_of(SHARED).hex()
    formats = {}
    for path, manifest in repo.list_snapshots():
        [entry] = manifest["disks"]
        formats[entry["format"]] = {d.hex() for d in disk_digests(repo.store, repo.root / path, entry)[0]}
    assert set(formats) == {"raw", "tar", "files"} and all(shared in used for used in formats.values())

    if how == "garbage collection":
        removed = garbage.collect(repo).removed
    else:  # the backups left deleted again with their space freed: the same chunks must stay
        from antigrafa.cleanup import list_backups

        _backup(repo, T0, guest="999")  # one more backup, deleted with its space freed
        [extra] = [b for b in list_backups(repo) if b.guest_id == "999"]
        _, freed = garbage.delete_and_free(repo, [extra], by="t")
        assert freed.removed == 2 and freed.still_used == 0  # its own two (a 64 KiB zero chunk is not shared)
        removed = garbage.collect(repo).removed  # then the first backups' chunks
    assert removed > 0 and shared in _chunks(repo) and set(_chunks(repo)) == _used(repo)
    assert {p.replace(os.sep, "/") for p, _ in repo.list_snapshots()} == every_format.kept
    _check_every_backup_restores(repo, every_format, tmp_path)


def test_after_a_garbage_collection_verify_passes(every_format, tmp_path, capsys):
    repo = every_format.repo
    path = tmp_path / "antigrafa.toml"
    path.write_text(f'[target.nas]\npath = "{repo.base.as_posix()}"\n'
                    f'[scheduler]\ndata_dir = "{(tmp_path / "sched").as_posix()}"\n'
                    f'[instance]\nname = "{repo.instance}"\n', encoding="utf-8")
    assert garbage.collect(repo).removed > 0
    assert cli.main(["-c", str(path), "verify"]) == 0
    lines = capsys.readouterr().out.replace(os.sep, "/").splitlines()
    assert sorted(line.split()[1] for line in lines if line.startswith("OK")) == sorted(every_format.kept)
    assert not any(line.startswith("ERROR") for line in lines)


def test_two_sources_in_one_target_never_lose_each_others_chunks(tmp_path, clock):
    """Guest 100 of two clusters in the same target: deleting one cluster's backups never
    takes a chunk the other one uses, even one they share."""
    from antigrafa.platforms.base import Guest
    from test_jobs import MemoryDisk, MemoryPlatform

    repo = Repository(TargetConfig(name="nas", path=str(tmp_path / "nas")))
    repo.open()
    guest = Guest("100", "vm", "web", "pve1")
    own = os.urandom(MiB)  # only the east cluster's guest holds it
    west = MemoryPlatform([guest], {"100": [MemoryDisk("scsi0", SHARED + os.urandom(MiB))]})
    east = MemoryPlatform([guest], {"100": [MemoryDisk("scsi0", SHARED + own)]})
    west.name, east.name = "west", "east"
    _run_backups(repo, west, [guest])
    _run_backups(repo, east, [guest])
    paths = sorted(p.replace(os.sep, "/") for p, _ in repo.list_snapshots())
    assert [p.split("/")[0] for p in paths] == ["east", "west"]
    repo.delete_backup(paths[1])  # the west cluster's only backup

    from antigrafa import restore
    from antigrafa.chunkstore import digest_of

    result = garbage.collect(repo)
    assert result.removed == 1  # the west guest's own chunk; the shared one stays for east
    assert {digest_of(SHARED).hex(), digest_of(own).hex()} <= set(_chunks(repo)) and _whole(repo)
    [(path, manifest)] = repo.list_snapshots()
    [disk] = restore.backup_disks(repo, repo.resolve(path), manifest)
    assert _raw(disk) == SHARED + own


# --------------------------------------------------------------------------- how long each phase took


def _clock(monkeypatch, *ticks):
    """The garbage collection's clock gives these times, one per reading."""
    times = iter(ticks)
    monkeypatch.setattr(garbage, "time", SimpleNamespace(monotonic=lambda: next(times)))


def test_the_report_says_how_long_each_phase_took(repo, monkeypatch):
    old = _backup(repo, T0)
    _backup(repo, T0 + DAY)
    repo.delete_backup(old)
    folders = len([p for p in repo.store.chunk_dir.iterdir() if p.is_dir()])
    _clock(monkeypatch, 100.0, 150.0, 150.0, 165.0)  # read from 100 to 150, swept from 150 to 165
    result = garbage.collect(repo)
    assert (result.read_seconds, result.sweep_seconds) == (50.0, 15.0)
    assert garbage.report_lines(result) == [
        garbage.report_line(result),
        f"Took 1m 05s on nas: 1 backup(s) read in 50s, {folders} chunk folder(s) swept in 15s"]
    assert garbage.summary([result, result])["read_seconds"] == 100.0
    assert garbage.summary([result, result])["sweep_seconds"] == 30.0


def test_a_collection_stopped_while_reading_says_how_long_it_read(repo, monkeypatch):
    path = _backup(repo, T0)
    (repo.root / path / "manifest.json").write_bytes(b"{")
    _clock(monkeypatch, 0.0, 7.0)
    result = garbage.collect(repo)
    assert result.error and result.read_seconds == 7.0 and result.sweep_seconds == 0.0
    assert garbage.report_lines(result)[1] == "Took 7s on nas: 0 backup(s) read in 7s, stopped before the sweep"


def test_a_cancelled_sweep_says_so_in_its_duration(repo, monkeypatch):
    repo.delete_backup(_backup(repo, T0))
    cancel = threading.Event()
    cancel.set()
    _clock(monkeypatch, 0.0, 1.0, 1.0, 3.0)
    result = garbage.collect(repo, cancel=cancel)
    assert result.cancelled and garbage.duration_line(result).endswith("swept in 2s (cancelled)")


def test_a_target_that_fails_before_reading_has_no_duration(tmp_path):
    cfg = Config(sources={}, targets={"gone": TargetConfig(name="gone", path=str(tmp_path / "no" / "such"))},
                 tuning=Tuning(), jobs={}, scheduler=SchedulerConfig(data_dir=str(tmp_path / "sched")))
    [result] = garbage.collect_targets(cfg, ["gone"], dry_run=True)
    assert result.error and not result.started and garbage.report_lines(result) == [garbage.report_line(result)]


def test_gc_prints_how_long_it_took(gc_config, capsys):
    assert cli.main(["-c", gc_config.path, "gc"]) == 0
    out = capsys.readouterr().out
    assert re.search(r"^Took \d+s on local: 1 backup\(s\) read in \d+s, \d+ chunk folder\(s\) swept in \d+s$",
                     out, re.MULTILINE)


def test_a_gc_job_logs_how_long_it_took(gc_config, caplog):
    caplog.set_level(logging.INFO)
    with open(gc_config.path, "a") as f:
        f.write('[job.gc]\ntype = "gc"\nschedule = "0 3 * * 0"\n')
    cfg = load_config(gc_config.path)
    sched.execute_job(cfg, cfg.jobs["gc"], by="cli")
    assert re.search(r"Took \d+s on local: 1 backup\(s\) read in", caplog.text)
    state = json.loads((cfg.scheduler.directory / "jobs" / "gc.json").read_text(encoding="utf-8"))
    assert "read_seconds" in json.dumps(state) and "sweep_seconds" in json.dumps(state)
