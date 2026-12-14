"""One folder per Antigrafa machine in each target: its own chunks and backups, the older
layout moved into it, a folder another machine owns refused, the run lock of the commands."""

import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from test_cleanup import _backup
from test_cli import _reset_logging, config, fake_api, fake_runner, repo_dir  # noqa: F401 - fixtures

from antigrafa import cli, operations, runlock
from antigrafa.cleanup import list_backups
from antigrafa.index import read_index
from antigrafa.config import ConfigError, InstanceConfig, SchedulerConfig
from antigrafa.targets import (
    CHUNKS_DIR,
    INSTANCE_FILE,
    TRASH_DIR,
    Repository,
    TargetConfig,
    TargetOwned,
    TargetUnavailable,
    backup_uuid,
    default_instance_name,
)

T0 = datetime(2026, 11, 1, 22, 30, tzinfo=timezone.utc)
ME, OTHER = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"


def _repo(path, instance=None):
    r = Repository(TargetConfig(name="nas", path=str(path)), instance)
    r.open()
    return r


@pytest.fixture
def legacy(tmp_path):
    """A target of the older layout: chunks, trash and sources right in its path."""
    base = tmp_path / "nas"
    base.mkdir()
    old = Repository(TargetConfig(name="nas", path=str(base)))
    old._set_root(base)  # as before: the root is the path
    old.store.init()
    names = [_backup(old, T0, guest="100"), _backup(old, T0, guest="200", source="lab", kind="ct")]
    (base / TRASH_DIR).mkdir()
    (base / "lost+found").mkdir()  # not Antigrafa's: stays where it is
    uuids = {name.replace(os.sep, "/"): backup_uuid(name, m) for name, m, _ in old.scan_backups()}
    return SimpleNamespace(base=base, names=names, uuids=uuids)


def _listed(repo):
    return {b.path: b.uuid for b in list_backups(repo)}


# --------------------------------------------------------------------------- the name


@pytest.mark.parametrize("host, name", [
    ("PVE-Backup.example.lan", "pve-backup"),
    ("backup01", "backup01"),
    ("Büro 1", "b-ro-1"),
    ("...", "antigrafa"),
    ("", "antigrafa"),
])
def test_the_default_name_is_the_short_host_name(host, name):
    assert default_instance_name(host) == name


def test_the_name_can_be_set():
    assert InstanceConfig(name="site-a").folder == "site-a"
    assert InstanceConfig().folder == "testhost"  # the host name (fixed in the tests)
    with pytest.raises(ValueError, match="invalid instance name"):
        InstanceConfig(name="../up")
    with pytest.raises(ValueError, match="name must be a string"):
        InstanceConfig(name=3)


# --------------------------------------------------------------------------- the folder


def test_a_new_target_gets_this_machine_s_folder(tmp_path):
    repo = _repo(tmp_path / "nas")
    assert repo.root == tmp_path / "nas" / "testhost" and not repo.legacy
    assert (repo.root / CHUNKS_DIR).is_dir() and not (tmp_path / "nas" / CHUNKS_DIR).exists()
    name = _backup(repo, T0)
    assert (tmp_path / "nas" / "testhost" / name / "manifest.json").is_file()


def test_two_machines_never_see_each_other_s_backups(tmp_path):
    a, b = _repo(tmp_path / "nas", "a"), _repo(tmp_path / "nas", "b")
    name = _backup(a, T0)
    assert list(_listed(a)) == [name] and _listed(b) == {}
    assert a.store.chunk_dir != b.store.chunk_dir


def test_the_older_layout_is_read_where_it_is(legacy):
    repo = _repo(legacy.base)
    assert repo.legacy and repo.root == legacy.base
    assert _listed(repo) == legacy.uuids
    assert not (legacy.base / "testhost").exists()  # reading moves nothing


def test_claim_moves_the_older_layout_into_the_machine_s_folder(legacy, caplog):
    repo = _repo(legacy.base)
    chunks = sorted(p.name for p in repo.store.chunk_dir.glob("*/*"))
    with caplog.at_level(logging.INFO):
        repo.claim(ME)
    final = legacy.base / "testhost"
    assert repo.root == final and not repo.legacy
    assert sorted(p.name for p in legacy.base.iterdir()) == ["lost+found", "testhost"]
    assert sorted(p.name for p in final.iterdir()) == [CHUNKS_DIR, INSTANCE_FILE, TRASH_DIR, "cluster1", "lab"]
    assert _listed(repo) == legacy.uuids  # same names, same UUIDs
    assert sorted(p.name for p in repo.store.chunk_dir.glob("*/*")) == chunks
    for b in list_backups(repo):  # every backup reads whole where it now is
        _, _, digests = read_index(repo.root / b.path / "scsi0.img.fidx")
        assert all(repo.store.read(d) for d in digests)
    assert f"target nas: moved into {final} (one folder per Antigrafa machine)" in caplog.text
    assert _listed(_repo(legacy.base)) == legacy.uuids  # opened again: the new layout


def test_a_machine_named_as_a_source_moves_too(legacy):
    repo = _repo(legacy.base, "cluster1")
    repo.claim(ME)
    assert repo.root == legacy.base / "cluster1"
    assert (repo.root / "cluster1" / "vm" / "100").is_dir() and _listed(repo) == legacy.uuids


def test_an_interrupted_move_is_read_and_finished(legacy):
    moving = legacy.base / ".testhost.moving"
    moving.mkdir()
    os.rename(legacy.base / CHUNKS_DIR, moving / CHUNKS_DIR)
    os.rename(legacy.base / "lab", moving / "lab")
    repo = _repo(legacy.base)
    assert repo.legacy and repo.root == moving
    repo.claim(ME)
    assert repo.root == legacy.base / "testhost" and _listed(repo) == legacy.uuids
    assert not moving.exists()


def test_two_machines_moving_the_same_target_never_split_it(legacy):
    a, b = _repo(legacy.base, "a"), _repo(legacy.base, "b")
    assert a.legacy and b.legacy  # both opened before either moved it
    a.claim(ME)
    b.claim(OTHER)  # a took the chunks: b starts a folder of its own
    assert _listed(a) == legacy.uuids and _listed(b) == {}
    assert b.root == legacy.base / "b" and (b.root / CHUNKS_DIR).is_dir()
    assert not (legacy.base / ".b.moving").exists()


def test_a_folder_in_the_way_stops_the_move(legacy):
    (legacy.base / "testhost").mkdir()
    (legacy.base / "testhost" / "something").write_text("x")
    repo = _repo(legacy.base)
    with pytest.raises(TargetUnavailable, match="cannot move the older layout into .*testhost: it exists"):
        repo.claim(ME)
    assert (legacy.base / ".testhost.moving" / CHUNKS_DIR).is_dir()  # nothing lost


def test_an_empty_folder_in_the_way_is_replaced(legacy):
    (legacy.base / "testhost").mkdir()
    repo = _repo(legacy.base)
    repo.claim(ME)
    assert _listed(repo) == legacy.uuids


# --------------------------------------------------------------------------- the owner


def test_claim_marks_the_folder_as_this_machine_s(tmp_path, caplog):
    repo = _repo(tmp_path / "nas")
    with caplog.at_level(logging.INFO):
        repo.claim(ME)
    owner = json.loads((repo.root / INSTANCE_FILE).read_text(encoding="utf-8"))
    assert owner["machine_id"] == ME and owner["instance"] == "testhost" and owner["host"]
    assert "belongs to this machine" in caplog.text
    repo.claim(ME)  # again: fine


def test_a_folder_of_another_machine_is_refused(tmp_path):
    _repo(tmp_path / "nas").claim(OTHER)
    repo = _repo(tmp_path / "nas")
    with pytest.raises(TargetOwned, match=r"belongs to another Antigrafa machine \(.+\): nothing written\. "
                                          r"Give this one its own folder \(\[instance\] name\), or, if it replaces "
                                          r"that machine, delete .*\.instance\.json"):
        repo.claim(ME)


@pytest.mark.parametrize("content", [b"{", b"[1]", b'{"host": "x"}'])
def test_a_marker_that_does_not_say_this_machine_is_refused(tmp_path, content):
    repo = _repo(tmp_path / "nas")
    (repo.root / INSTANCE_FILE).write_bytes(content)
    with pytest.raises(TargetOwned):
        repo.claim(ME)


def test_an_unreadable_marker_is_refused(tmp_path):
    repo = _repo(tmp_path / "nas")
    (repo.root / INSTANCE_FILE).mkdir()  # cannot be read as a file
    with pytest.raises(TargetOwned, match="cannot be read"):
        repo.claim(ME)


# --------------------------------------------------------------------------- the machine id


def _cfg(tmp_path):
    return SimpleNamespace(scheduler=SchedulerConfig(data_dir=str(tmp_path / "sched")))


def test_the_machine_id_is_made_once(tmp_path):
    cfg = _cfg(tmp_path)
    first = operations.machine_id(cfg)
    assert first == operations.machine_id(cfg) == (tmp_path / "sched" / "machine-id").read_text().strip()


def test_a_damaged_machine_id_is_an_error(tmp_path):
    (tmp_path / "sched").mkdir()
    (tmp_path / "sched" / "machine-id").write_text("not an id")
    with pytest.raises(ConfigError, match="not a machine id"):
        operations.machine_id(_cfg(tmp_path))


def test_a_machine_id_being_written_is_waited_for(tmp_path):
    (tmp_path / "sched").mkdir()
    path = tmp_path / "sched" / "machine-id"
    path.write_text("")  # created by another process, not written yet
    threading.Timer(0.1, lambda: path.write_text(ME + "\n")).start()
    assert operations.machine_id(_cfg(tmp_path)) == ME


def test_two_processes_creating_the_machine_id_agree(tmp_path, monkeypatch):
    real_open = open

    def other_process_first(path, mode="r", *args, **kwargs):
        if mode == "x":  # another process created it between our read and our creation
            with real_open(path, "w", encoding="utf-8") as f:
                f.write(OTHER + "\n")
            raise FileExistsError(path)
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", other_process_first)
    assert operations.machine_id(_cfg(tmp_path)) == OTHER


def test_a_machine_id_that_cannot_be_made_is_an_error(tmp_path):
    (tmp_path / "file").write_text("x")
    cfg = SimpleNamespace(scheduler=SchedulerConfig(data_dir=str(tmp_path / "file" / "sched")))
    with pytest.raises(ConfigError, match=r"cannot create .*machine-id \(\[scheduler\] data_dir\)"):
        operations.machine_id(cfg)


# --------------------------------------------------------------------------- the commands


def _held_for(directory, seconds):
    lock = runlock.RunLock(directory)
    assert lock.try_acquire({"by": "scheduler", "job": "nightly"})
    threading.Timer(seconds, lock.release).start()


def test_backup_waits_for_the_run_lock_and_claims_the_folder(config, fake_runner, repo_dir, tmp_path, quick_lock,
                                                               caplog):
    _held_for(tmp_path / "scheduler", 0.3)
    start = time.monotonic()
    assert cli.main(["-c", config, "backup", "--guest", "100"]) == 0
    assert time.monotonic() - start >= 0.25
    assert "waiting for job nightly (started by the scheduler) to end" in caplog.text
    assert (repo_dir / "testhost" / INSTANCE_FILE).is_file()  # the folder is this machine's
    assert runlock.RunLock(tmp_path / "scheduler").holder() is None  # released


def test_backup_to_a_folder_of_another_machine_writes_nothing(config, fake_runner, repo_dir, caplog):
    _repo(repo_dir).claim(OTHER)
    assert cli.main(["-c", config, "backup", "--guest", "100"]) == 1
    assert "belongs to another Antigrafa machine" in caplog.text and fake_runner.last is None


def test_a_backup_cancelled_in_the_queue_from_the_page_stops_the_command(config, fake_runner, tmp_path, quick_lock,
                                                                         caplog):
    caplog.set_level(logging.INFO)
    holder = runlock.RunLock(tmp_path / "scheduler")
    assert holder.try_acquire({"by": "scheduler", "job": "nightly"})

    def cancel_it():
        deadline = time.monotonic() + 10
        while not runlock.RunQueue(tmp_path / "scheduler").entries() and time.monotonic() < deadline:
            time.sleep(0.02)
        [entry] = runlock.RunQueue(tmp_path / "scheduler").entries()
        runlock.RunQueue(tmp_path / "scheduler").cancel(entry["id"], by="carol")

    canceller = threading.Thread(target=cancel_it)
    canceller.start()
    try:
        assert cli.main(["-c", config, "backup", "--guest", "100"]) == 1
    finally:
        canceller.join(10)
        holder.release()
    assert "cancelled from the web page before it started (by carol)" in caplog.text
    assert fake_runner.last is None  # nothing backed up
    assert runlock.RunQueue(tmp_path / "scheduler").entries() == []


def test_restore_waits_for_the_run_lock(config, tmp_path, quick_lock, caplog):
    repo = _repo(tmp_path / "repo")
    name = _backup(repo, T0)
    _held_for(tmp_path / "scheduler", 0.2)
    assert cli.main(["-c", config, "restore", name, "scsi0", str(tmp_path / "disk.img")]) == 0
    assert "waiting for job nightly (started by the scheduler) to end" in caplog.text
    assert (tmp_path / "disk.img").stat().st_size > 0


def test_delete_moves_the_older_layout_first(config, legacy, tmp_path, capsys):
    text = open(config, encoding="utf-8").read().replace((tmp_path / "repo").as_posix(), legacy.base.as_posix())
    with open(config, "w", encoding="utf-8") as f:
        f.write(text)
    gone, kept = legacy.names
    assert cli.main(["-c", config, "delete", "--yes", gone]) == 0
    assert "1 backup(s) deleted" in capsys.readouterr().out
    moved = _repo(legacy.base)
    assert moved.root == legacy.base / "testhost" and list(_listed(moved)) == [kept]


def test_a_file_in_place_of_the_machine_s_folder_is_refused(tmp_path):
    (tmp_path / "nas").mkdir()
    (tmp_path / "nas" / "testhost").write_text("x")
    with pytest.raises(TargetUnavailable, match="testhost cannot be created"):
        _repo(tmp_path / "nas")


def test_an_older_layout_without_trash_moves_too(legacy):
    os.rmdir(legacy.base / TRASH_DIR)
    repo = _repo(legacy.base)
    repo.claim(ME)
    assert _listed(repo) == legacy.uuids and not (repo.root / TRASH_DIR).exists()


def test_a_machine_id_file_that_cannot_be_written_is_an_error(tmp_path, monkeypatch):
    real_open = open

    def refuse(path, mode="r", *args, **kwargs):
        if mode == "x":
            raise PermissionError("read-only")
        return real_open(path, mode, *args, **kwargs)

    monkeypatch.setattr("builtins.open", refuse)
    with pytest.raises(ConfigError, match="cannot create .*machine-id .*read-only"):
        operations.machine_id(_cfg(tmp_path))


def test_backup_without_a_writable_lock_directory_is_an_error(config, fake_runner, tmp_path, caplog):
    (tmp_path / "scheduler").write_text("a file in the way")
    assert cli.main(["-c", config, "backup", "--guest", "100"]) == 2
    assert "cannot take the run lock in" in caplog.text and fake_runner.last is None
