"""Deleting backups: the target, the choice of the backups, the run lock and the command."""

import logging
import os
import shutil
from datetime import datetime, timedelta, timezone

import pytest
from test_cli import CHUNK, _reset_logging, backup, config, repo_dir  # noqa: F401 - fixtures

from antigrafa import cleanup, cli
from antigrafa.cleanup import RunBusy, delete_backups, list_backups, run_lock, select_backups
from antigrafa.config import ConfigError
from antigrafa.index import read_index, write_index, write_manifest
from antigrafa.runlock import RunLock
from antigrafa.targets import (
    PROTECTED_NAME,
    TRASH_DIR,
    BackupNotFound,
    BackupProtected,
    Repository,
    TargetConfig,
    backup_parts,
)

T0 = datetime(2026, 11, 1, 22, 30, tzinfo=timezone.utc)
DAY = timedelta(days=1)


@pytest.fixture
def repo(tmp_path):
    r = Repository(TargetConfig(name="nas", path=str(tmp_path / "repo")))
    r.open()
    return r


def _backup(repo, when, guest="100", source="cluster1", kind="vm", data=None, name="web"):
    """A complete backup with one chunk of its own and one shared by every backup."""
    data = data if data is not None else os.urandom(CHUNK)
    digests = [repo.store.insert(bytes(CHUNK)), repo.store.insert(data)]
    snap = repo.create_snapshot_dir(source, kind, guest, when)
    write_index(snap / "scsi0.img.fidx", 2 * CHUNK, CHUNK, digests)
    write_manifest(snap, {"guest": {"id": guest, "kind": kind, "name": name},
                          "disks": [{"key": "scsi0", "format": "raw", "size": 2 * CHUNK, "index": "scsi0.img.fidx"}]})
    return "/".join(snap.relative_to(repo.root).parts)


def _chunks(repo):
    return sorted(p.name for p in repo.store.chunk_dir.glob("*/*"))


# --------------------------------------------------------------------------- the target


def test_a_deleted_backup_leaves_the_listing_and_every_chunk(repo):
    old, new = _backup(repo, T0), _backup(repo, T0 + DAY)
    chunks = _chunks(repo)

    repo.delete_backup(old)

    assert [p.replace(os.sep, "/") for p, _ in repo.list_snapshots()] == [new]
    assert not (repo.root / old).exists() and not any((repo.root / TRASH_DIR).iterdir())
    assert _chunks(repo) == chunks  # only a garbage collection removes chunks
    _, _, digests = read_index(repo.root / new / "scsi0.img.fidx")
    assert all(repo.store.read(d) for d in digests)  # what is left is whole


def test_the_next_backup_of_a_guest_starts_from_the_one_before(repo):
    old, new = _backup(repo, T0), _backup(repo, T0 + DAY)
    repo.delete_backup(new)
    assert repo.latest_backup("cluster1", "vm", "100") == repo.root / old
    repo.delete_backup(old)
    assert repo.latest_backup("cluster1", "vm", "100") is None


def test_backslashes_name_the_same_backup(repo):
    name = _backup(repo, T0)
    repo.delete_backup(name.replace("/", "\\"))
    assert repo.list_snapshots() == []


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("cluster1/vm/100", "not a backup"),
        ("cluster1/vm/100/2026-11-01T22-30-00Z/scsi0.img.fidx", "not a backup"),
        ("cluster1/disk/100/2026-11-01T22-30-00Z", "not a backup"),
        ("cluster1/vm/100/latest", "not a backup time"),
        ("../cluster1/vm/100/2026-11-01T22-30-00Z", "not a backup"),
        (".hidden/vm/100/2026-11-01T22-30-00Z", "invalid source name"),
        ("cluster1/vm/../2026-11-01T22-30-00Z", "invalid guest id"),
        ("/etc/vm/100/2026-11-01T22-30-00Z", "not a backup"),
    ],
)
def test_only_a_backup_path_is_accepted(repo, name, message):
    _backup(repo, T0)
    with pytest.raises(ValueError, match=message):
        repo.delete_backup(name)
    assert len(repo.list_snapshots()) == 1


def test_an_incomplete_backup_is_not_one(repo):
    snap = repo.create_snapshot_dir("cluster1", "vm", "100", T0)  # no manifest: never finished
    name = "/".join(snap.relative_to(repo.root).parts)
    with pytest.raises(BackupNotFound, match="no backup"):
        repo.delete_backup(name)
    assert snap.is_dir()


def test_a_protected_backup_is_never_deleted(repo):
    name = _backup(repo, T0)
    assert repo.protect(name) is True and repo.protect(name) is False  # already
    assert repo.is_protected(repo.root / name)
    with pytest.raises(BackupProtected, match="antigrafa unprotect"):
        repo.delete_backup(name)
    assert repo.protect(name, False) is True and repo.protect(name, False) is False
    repo.delete_backup(name)
    assert repo.list_snapshots() == []


def test_a_deletion_cut_short_never_leaves_half_a_backup(repo, monkeypatch, caplog):
    name, other = _backup(repo, T0), _backup(repo, T0 + DAY)
    rmtree = shutil.rmtree

    def failing(path, *args, **kwargs):
        raise PermissionError(13, "Access is denied", str(path))

    monkeypatch.setattr(shutil, "rmtree", failing)
    with caplog.at_level(logging.WARNING):
        repo.delete_backup(name)  # moved away at once, its removal left for later
    assert [p.replace(os.sep, "/") for p, _ in repo.list_snapshots()] == [other]
    assert len(list((repo.root / TRASH_DIR).iterdir())) == 1 and "cannot remove" in caplog.text

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    assert repo.empty_trash() == 1
    assert not any((repo.root / TRASH_DIR).iterdir())


def test_a_backup_that_cannot_be_moved_stays_whole(repo, monkeypatch):
    name = _backup(repo, T0)

    def refused(src, dst):
        raise PermissionError(13, "Access is denied", str(src))

    monkeypatch.setattr(os, "rename", refused)
    with pytest.raises(PermissionError):
        repo.delete_backup(name)
    assert len(repo.list_snapshots()) == 1


def test_an_empty_trash_is_nothing_to_do(repo):
    assert repo.empty_trash() == 0
    (repo.root / TRASH_DIR).mkdir()
    (repo.root / TRASH_DIR / "stray").write_text("x")
    assert repo.empty_trash() == 1


def test_backup_parts():
    assert backup_parts("east\\ct\\200\\2026-11-01T22-30-00Z") == ("east", "ct", "200", "2026-11-01T22-30-00Z")


# --------------------------------------------------------------------------- which backups


@pytest.fixture
def history(repo):
    """VM 100 of cluster1 on 3 days, VM 100 of another source, CT 200 once."""
    for day in range(3):
        _backup(repo, T0 + day * DAY)
    _backup(repo, T0, source="lab")
    _backup(repo, T0, guest="200", kind="ct", name="dns")
    return repo


def _paths(backups):
    return [b.path for b in backups]


def test_backups_are_listed_with_their_guest_and_time(history):
    backups = list_backups(history)
    assert len(backups) == 5
    first = next(b for b in backups if b.source == "lab")
    assert (first.kind, first.guest_id, first.time, first.label) == ("vm", "100", T0, "VM 100 (web)")
    assert first.size == 2 * CHUNK and not first.protected


def test_backups_named_by_path(history):
    backups = list_backups(history)
    name = "cluster1/vm/100/2026-11-02T22-30-00Z"
    sel = select_backups(backups, [name, name.replace("/", "\\")])  # the same one, once
    assert _paths(sel.chosen) == [name] and sel.warnings == []


def test_backups_of_a_guest_from_one_source_before_a_date(history):
    backups = list_backups(history)
    sel = select_backups(backups, guests=["100"], source="cluster1", before=T0 + DAY + timedelta(hours=1))
    assert _paths(sel.chosen) == ["cluster1/vm/100/2026-11-01T22-30-00Z", "cluster1/vm/100/2026-11-02T22-30-00Z"]
    assert sel.warnings == []  # the latest one is kept

    every = select_backups(backups, guests=["100"])  # both sources
    assert len(every.chosen) == 4
    assert sorted(every.warnings) == [
        "VM 100 (web) from cluster1: no backup left; its next backup reads and sends everything",
        "VM 100 (web) from lab: no backup left; its next backup reads and sends everything",
    ]


def test_deleting_the_latest_backup_says_where_the_next_one_starts(history):
    backups = list_backups(history)
    sel = select_backups(backups, ["cluster1/vm/100/2026-11-03T22-30-00Z"])
    assert sel.warnings == ["VM 100 (web) from cluster1: its latest backup deleted; the next one starts from "
                            "cluster1/vm/100/2026-11-02T22-30-00Z (a container or an incremental disk is read "
                            "whole once)"]


def test_protected_backups_are_kept_or_refused(history):
    history.protect("cluster1/vm/100/2026-11-01T22-30-00Z")
    backups = list_backups(history)
    sel = select_backups(backups, guests=["100"], source="cluster1")
    assert _paths(sel.protected) == ["cluster1/vm/100/2026-11-01T22-30-00Z"] and len(sel.chosen) == 2
    with pytest.raises(ConfigError, match="is protected: antigrafa unprotect"):
        select_backups(backups, ["cluster1/vm/100/2026-11-01T22-30-00Z"])


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({}, "name the backups to delete, or use --guest"),
        ({"paths": ["cluster1/vm/100/2026-11-01T22-30-00Z"], "guests": ["100"]}, "not both"),
        ({"paths": ["cluster1/vm/100/2026-11-01T22-30-00Z"], "source": "lab"}, "only apply with --guest"),
        ({"paths": ["cluster1/vm/100/2030-01-01T00-00-00Z"]}, "no backup cluster1/vm/100/2030"),
        ({"paths": ["cluster1/vm/100"]}, "not a backup"),
        ({"guests": ["999"]}, "no backup of guest"),
        ({"guests": ["200"], "source": "lab"}, "no backup of guest.*200 from lab"),
    ],
)
def test_a_selection_that_names_nothing_is_refused(history, kwargs, message):
    with pytest.raises(ConfigError, match=message):
        select_backups(list_backups(history), **kwargs)


def test_before_is_a_local_time_unless_a_zone_is_given():
    assert cleanup.parse_before("2026-11-02T10:00+02:00") == datetime(2026, 11, 2, 8, tzinfo=timezone.utc)
    assert cleanup.parse_before("2026-11-02") == datetime(2026, 11, 2).astimezone(timezone.utc)
    with pytest.raises(ConfigError, match="YYYY-MM-DD"):
        cleanup.parse_before("yesterday")


# --------------------------------------------------------------------------- deleting, one run at a time


def test_the_run_lock_is_taken_and_released(tmp_path):
    with run_lock(tmp_path, {"by": "cli", "what": "deletion"}):
        assert RunLock(tmp_path).holder()["what"] == "deletion"
    assert RunLock(tmp_path).holder() is None


def test_nothing_is_deleted_while_another_run_holds_the_lock(tmp_path):
    other = RunLock(tmp_path)
    assert other.try_acquire({"by": "scheduler", "job": "nightly", "what": "backup"})
    try:
        with pytest.raises(RunBusy, match="job nightly .*is running: try again"), run_lock(tmp_path, {}):
            pytest.fail("ran without the lock")
    finally:
        other.release()


def test_a_lock_directory_that_cannot_be_written_is_a_clear_error(tmp_path):
    (tmp_path / "file").write_text("x")
    with pytest.raises(ConfigError, match="cannot take the run lock"), run_lock(tmp_path / "file" / "sub", {}):
        pass


def test_a_failed_deletion_does_not_stop_the_others(history, monkeypatch, caplog):
    backups = list_backups(history)
    chosen = select_backups(backups, guests=["100"], source="cluster1").chosen
    real = history.delete_backup

    def delete(name):
        if name.endswith("2026-11-02T22-30-00Z"):
            raise PermissionError(13, "Access is denied")
        real(name)

    monkeypatch.setattr(history, "delete_backup", delete)
    (history.root / TRASH_DIR).mkdir()
    (history.root / TRASH_DIR / "left").mkdir()  # an interrupted deletion: finished first
    with caplog.at_level(logging.INFO):
        result = delete_backups(history, chosen, by="the command line", user="alice")
    assert len(result.deleted) == 2 and [b.path for b, _ in result.failed] == ["cluster1/vm/100/2026-11-02T22-30-00Z"]
    assert "Access is denied" in result.failed[0][1]
    assert "1 backup(s) of an interrupted deletion removed" in caplog.text
    assert "deleted (VM 100 (web), by the command line, alice)" in caplog.text
    assert [b.path for b in list_backups(history) if b.source == "cluster1" and b.kind == "vm"] == \
        ["cluster1/vm/100/2026-11-02T22-30-00Z"]


# --------------------------------------------------------------------------- the commands


@pytest.fixture
def lock_config(config, tmp_path):
    """The command line's configuration, with a run lock of its own."""
    with open(config, "a") as f:
        f.write(f'\n[scheduler]\ndata_dir = "{(tmp_path / "sched").as_posix()}"\n')
    return config


SNAP = "cluster1/vm/100/2026-11-17T22-30-00Z"


def test_delete_dry_run_changes_nothing(lock_config, backup, capsys):
    assert cli.main(["-c", lock_config, "delete", "--dry-run", SNAP]) == 0
    out = capsys.readouterr().out
    assert SNAP in out and "would be deleted, nothing changed" in out
    assert len(backup[0].list_snapshots()) == 1


def test_delete_with_yes(lock_config, backup, capsys, caplog, tmp_path):
    repo, _, digests = backup
    with caplog.at_level(logging.WARNING):
        assert cli.main(["-c", lock_config, "delete", "--yes", SNAP]) == 0
    assert repo.list_snapshots() == [] and all(repo.store.has(d) for d in digests)
    assert "1 backup(s) deleted; their chunks stay" in capsys.readouterr().out
    assert "no backup left" in caplog.text
    assert RunLock(tmp_path / "sched").holder() is None  # released


def test_delete_asks_first(lock_config, backup, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    answers = iter(["n", "oui"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))
    assert cli.main(["-c", lock_config, "delete", SNAP]) == 1
    assert "nothing deleted" in capsys.readouterr().out and len(backup[0].list_snapshots()) == 1
    assert cli.main(["-c", lock_config, "delete", SNAP]) == 0
    assert backup[0].list_snapshots() == []


def test_delete_without_a_terminal_needs_yes(lock_config, backup, monkeypatch, caplog):
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    assert cli.main(["-c", lock_config, "delete", SNAP]) == 2
    assert "add --yes" in caplog.text and len(backup[0].list_snapshots()) == 1


def test_delete_waits_for_nobody(lock_config, backup, tmp_path, caplog):
    other = RunLock(tmp_path / "sched")
    assert other.try_acquire({"by": "web", "what": "restore", "run": 4})
    try:
        assert cli.main(["-c", lock_config, "delete", "--yes", SNAP]) == 1
    finally:
        other.release()
    assert "restore #4 of the web interface is running" in caplog.text
    assert len(backup[0].list_snapshots()) == 1


def test_delete_by_guest(lock_config, backup, capsys):
    repo = backup[0]
    _backup(repo, datetime(2026, 11, 18, 22, 30, tzinfo=timezone.utc))
    assert cli.main(["-c", lock_config, "delete", "--yes", "--guest", "100", "--before", "2026-11-18"]) == 0
    assert [p.replace(os.sep, "/") for p, _ in repo.list_snapshots()] == ["cluster1/vm/100/2026-11-18T22-30-00Z"]
    assert cli.main(["-c", lock_config, "delete", "--guest", "100", "--before", "2026-11-18"]) == 0
    assert "no backup to delete" in capsys.readouterr().out


def test_delete_reports_a_failure(lock_config, backup, monkeypatch, capsys):
    def refused(self, name):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(Repository, "delete_backup", refused)
    assert cli.main(["-c", lock_config, "delete", "--yes", SNAP]) == 1
    assert "0 backup(s) deleted, 1 failed" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (["delete", "--before", "2026-11-18"], "--before only applies with --guest"),
        (["delete"], "name the backups to delete"),
        (["delete", "cluster1/vm/100/x"], "not a backup"),
    ],
)
def test_delete_refuses_a_bad_selection(lock_config, backup, caplog, argv, message):
    assert cli.main(["-c", lock_config, *argv]) == 2
    assert message in caplog.text


def test_protect_and_unprotect(lock_config, backup, capsys, caplog):
    repo = backup[0]
    assert cli.main(["-c", lock_config, "protect", SNAP]) == 0
    assert (repo.root / SNAP / PROTECTED_NAME).is_file()
    assert cli.main(["-c", lock_config, "list"]) == 0
    assert capsys.readouterr().out.rstrip().endswith("protected")

    assert cli.main(["-c", lock_config, "delete", "--yes", SNAP]) == 2
    assert "is protected" in caplog.text
    assert cli.main(["-c", lock_config, "delete", "--yes", "--guest", "100"]) == 0
    assert "kept (protected)" in capsys.readouterr().out and len(repo.list_snapshots()) == 1

    assert cli.main(["-c", lock_config, "protect", SNAP]) == 0
    assert "already protected" in capsys.readouterr().out
    assert cli.main(["-c", lock_config, "unprotect", SNAP]) == 0
    assert "no longer protected" in capsys.readouterr().out
    assert cli.main(["-c", lock_config, "unprotect", "cluster1/vm/100/2030-01-01T00-00-00Z"]) == 2
