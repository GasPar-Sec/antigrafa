"""The retention lock: no backup younger than ``retention_lock_days`` is deleted, whatever
asks; written in the target, raised but never lowered."""

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from test_cleanup import _backup, _chunks
from test_cli import _reset_logging, config, repo_dir  # noqa: F401 - fixtures
from test_retention import _b, _kept
from test_web import lab, _wait  # noqa: F401 - fixtures

from antigrafa import cli, garbage, prune
from antigrafa.cleanup import delete_backups, list_backups, select_backups
from antigrafa.config import Config, ConfigError, JobConfig, SchedulerConfig, Tuning, load_config
from antigrafa.retention import Retention
from antigrafa.targets import (
    LOCK_FILE,
    BackupLocked,
    LockUnreadable,
    Repository,
    TargetConfig,
    TargetUnavailable,
)

UTC = timezone.utc
DAY = timedelta(days=1)
NOW = datetime.now(UTC).replace(microsecond=0)
MACHINE = "6f1c3b0e-8a52-4d7e-9b1a-2c4f5e6d7a81"


def _repo(tmp_path, days=0, name="nas"):
    r = Repository(TargetConfig(name=name, path=str(tmp_path / "repo"), retention_lock_days=days))
    r.open()
    return r


def _ago(days, hours=0):
    return NOW - timedelta(days=days, hours=hours)


def _stored(repo):
    return json.loads((repo.root / LOCK_FILE).read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- the setting


@pytest.mark.parametrize("value", [-1, True, "180", 1.5])
def test_retention_lock_days_is_a_whole_number_of_days(tmp_path, value):
    with pytest.raises(ValueError, match="retention_lock_days must be a whole number of days"):
        TargetConfig(name="nas", path=str(tmp_path), retention_lock_days=value)


def test_retention_lock_days_is_read_from_the_target_section(tmp_path):
    path = tmp_path / "antigrafa.toml"
    path.write_text(f'[target.nas]\npath = "{tmp_path.as_posix()}"\nretention_lock_days = 180\n', encoding="utf-8")
    assert load_config(path).targets["nas"].retention_lock_days == 180
    path.write_text(f'[target.nas]\npath = "{tmp_path.as_posix()}"\nretention_lock_days = -3\n', encoding="utf-8")
    with pytest.raises(ConfigError, match=r"\[target.nas\]: retention_lock_days must be"):
        load_config(path)


# --------------------------------------------------------------------------- in the target


def test_no_lock_by_default_and_nothing_written(tmp_path):
    repo = _repo(tmp_path)
    repo.claim(MACHINE)
    assert repo.lock_days() == 0 and not (repo.root / LOCK_FILE).exists()


def test_the_lock_applies_from_the_configuration_before_it_is_written(tmp_path):
    repo = _repo(tmp_path, days=30)  # not claimed: nothing written yet
    assert repo.lock_days() == 30 and not (repo.root / LOCK_FILE).exists()


def test_the_lock_is_written_by_the_first_run_that_writes(tmp_path, caplog):
    repo = _repo(tmp_path, days=30)
    with caplog.at_level(logging.WARNING):
        repo.claim(MACHINE)
    stored = _stored(repo)
    assert stored["days"] == 30 and [h["days"] for h in stored["history"]] == [30]
    assert "retention lock of 30 days" in caplog.text and "never be lowered" in caplog.text


def test_the_lock_is_raised_never_lowered_nor_removed(tmp_path, caplog):
    _repo(tmp_path, days=30).claim(MACHINE)
    raised = _repo(tmp_path, days=90)
    raised.claim(MACHINE)
    assert _stored(raised)["days"] == 90 and [h["days"] for h in _stored(raised)["history"]] == [30, 90]

    for days in (10, 0):  # the configuration lowered, then the setting removed
        lowered = _repo(tmp_path, days=days)
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            lowered.claim(MACHINE)
        assert lowered.lock_days() == 90 and _stored(lowered)["days"] == 90
        assert f"retention_lock_days = {days}, but the target keeps its lock of 90 days" in caplog.text


@pytest.mark.parametrize(("content", "why"), [
    ("{not json", "cannot be read"),
    ('{"days": "many"}', "holds no number of days"),
    ('{"days": -1}', "holds no number of days"),
    ("[]", "holds no number of days"),
    ('{"days": true}', "holds no number of days"),
])
def test_a_lock_that_cannot_be_read_deletes_nothing_and_is_left_as_it_is(tmp_path, caplog, content, why):
    repo = _repo(tmp_path, days=5)
    old = _backup(repo, _ago(400))
    (repo.root / LOCK_FILE).write_text(content, encoding="utf-8")
    with pytest.raises(LockUnreadable, match="no backup is deleted until"):
        repo.lock_days()
    assert issubclass(LockUnreadable, TargetUnavailable)
    with caplog.at_level(logging.ERROR):
        repo.claim(MACHINE)  # a backup still runs; the lock is not rewritten (that could lower it)
    assert (repo.root / LOCK_FILE).read_text(encoding="utf-8") == content and why in caplog.text
    with pytest.raises(LockUnreadable):
        repo.delete_backup(old)
    with pytest.raises(LockUnreadable):
        list_backups(repo)
    assert len(repo.list_snapshots()) == 1


def test_the_lock_lives_in_the_machine_folder(tmp_path):
    repo = _repo(tmp_path, days=7)
    repo.claim(MACHINE)
    assert (tmp_path / "repo" / repo.instance / LOCK_FILE).is_file()
    assert not (tmp_path / "repo" / LOCK_FILE).exists()


def test_a_target_of_the_older_layout_gets_its_lock_once_moved(tmp_path):
    base = tmp_path / "repo"
    (base / ".chunks").mkdir(parents=True)
    repo = _repo(tmp_path, days=7)
    assert repo.legacy
    repo.claim(MACHINE)
    assert not repo.legacy and repo.root == base / repo.instance and _stored(repo)["days"] == 7


# --------------------------------------------------------------------------- deleting


def test_a_backup_younger_than_the_lock_is_never_deleted(tmp_path):
    repo = _repo(tmp_path, days=30)
    young, old = _backup(repo, _ago(29, 23)), _backup(repo, _ago(30, 1))
    with pytest.raises(BackupLocked, match=f"{young} is locked until .* UTC \\(retention lock of 30 days\\)"):
        repo.delete_backup(young)
    repo.delete_backup(old)
    assert [p.replace(os.sep, "/") for p, _ in repo.list_snapshots()] == [young]


def test_unprotecting_a_locked_backup_does_not_make_it_deletable(tmp_path):
    repo = _repo(tmp_path, days=30)
    name = _backup(repo, _ago(1))
    repo.protect(name)
    repo.protect(name, False)
    with pytest.raises(BackupLocked):
        repo.delete_backup(name)


def test_the_age_comes_from_the_name_not_from_the_file_dates(tmp_path):
    repo = _repo(tmp_path, days=30)
    name = _backup(repo, _ago(2))
    old = time.time() - 400 * 86400  # copied with its dates changed, for instance
    for path in (repo.root / name, *(repo.root / name).iterdir()):
        os.utime(path, (old, old))
    with pytest.raises(BackupLocked):
        repo.delete_backup(name)


def test_a_lock_written_in_the_target_holds_without_the_configuration(tmp_path):
    _repo(tmp_path, days=30).claim(MACHINE)
    repo = _repo(tmp_path, days=0)  # retention_lock_days removed from antigrafa.toml
    name = _backup(repo, _ago(3))
    with pytest.raises(BackupLocked, match="retention lock of 30 days"):
        repo.delete_backup(name)


def test_each_backup_is_listed_with_the_end_of_its_lock(tmp_path):
    repo = _repo(tmp_path, days=30)
    young, old = _backup(repo, _ago(3)), _backup(repo, _ago(40))
    found = {b.path: b for b in list_backups(repo)}
    assert found[young].locked_until == _ago(3) + 30 * DAY and found[young].locked()
    assert found[old].locked_until == _ago(40) + 30 * DAY and not found[old].locked()
    (tmp_path / "other").mkdir()
    assert all(b.locked_until is None for b in list_backups(_repo(tmp_path / "other")))


def test_a_locked_backup_named_is_refused(tmp_path):
    repo = _repo(tmp_path, days=30)
    young, old = _backup(repo, _ago(3)), _backup(repo, _ago(40))
    with pytest.raises(ConfigError, match=f"{young} is locked until .* UTC by the retention lock"):
        select_backups(list_backups(repo), [old, young])
    assert [b.path for b in select_backups(list_backups(repo), [old]).chosen] == [old]


def test_locked_backups_matched_by_their_guest_are_kept_and_reported(tmp_path):
    repo = _repo(tmp_path, days=30)
    young, old = _backup(repo, _ago(3)), _backup(repo, _ago(40))
    sel = select_backups(list_backups(repo), guests=["100"])
    assert [b.path for b in sel.chosen] == [old] and [b.path for b in sel.locked] == [young]
    later = select_backups(list_backups(repo), guests=["100"], now=NOW + 60 * DAY)  # once the lock ends
    assert [b.path for b in later.chosen] == [old, young] and later.locked == []


def test_a_locked_backup_chosen_before_is_still_not_deleted(tmp_path, caplog):
    repo = _repo(tmp_path, days=30)
    young, old = _backup(repo, _ago(3)), _backup(repo, _ago(40))
    chosen = select_backups(list_backups(repo), guests=["100"], now=NOW + 60 * DAY).chosen  # a stale choice
    with caplog.at_level(logging.ERROR):
        result = delete_backups(repo, chosen, by="test")
    assert [b.path for b in result.deleted] == [old]
    assert [(b.path, "locked until" in why) for b, why in result.failed] == [(young, True)]
    assert f"{young} not deleted" in caplog.text


def test_freeing_the_space_keeps_the_chunks_of_a_locked_backup(tmp_path):
    repo = _repo(tmp_path, days=30)
    young, old = _backup(repo, _ago(3)), _backup(repo, _ago(40))
    before = _chunks(repo)
    chosen = select_backups(list_backups(repo), guests=["100"], now=NOW + 60 * DAY).chosen
    deleted, freed = garbage.delete_and_free(repo, chosen, by="test")
    assert [b.path for b in deleted.deleted] == [old] and len(deleted.failed) == 1
    assert freed.removed == 1 and len(_chunks(repo)) == len(before) - 1  # only the old one's own chunk
    assert [p.replace(os.sep, "/") for p, _ in repo.list_snapshots()] == [young]


# --------------------------------------------------------------------------- the retention


def test_a_backup_the_rules_would_delete_is_kept_while_locked():
    now = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    backups = [_b(now - d * DAY, locked_until=now - d * DAY + 5 * DAY) for d in range(8)]
    kept = _kept(backups, Retention(last=2), now=now)
    assert kept[now] == "latest" and kept[now - DAY] == "last (job0)"  # the rules first
    for d in (2, 3, 4):  # younger than the 5 days of the lock
        assert kept[now - d * DAY] == f"locked until {now - d * DAY + 5 * DAY:%Y-%m-%d %H:%M} UTC"
    assert all(now - d * DAY not in kept for d in (5, 6, 7))


def test_a_locked_backup_counts_for_the_rules():
    now = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
    backups = [_b(now - d * DAY, locked_until=now + DAY) for d in range(4)]
    kept = _kept(backups, Retention(last=2), now=now)
    assert [kept[now - d * DAY] for d in range(2)] == ["latest", "last (job0)"]  # not shifted by the lock
    assert kept[now - 2 * DAY].startswith("locked until")


def test_the_retention_keeps_the_locked_backups_of_a_target(tmp_path):
    cfg = Config(sources={"lab": SimpleNamespace(name="lab")},
                 targets={"nas": TargetConfig(name="nas", path=str(tmp_path / "repo"), retention_lock_days=5)},
                 tuning=Tuning(chunk_size_mib=1), jobs={},
                 scheduler=SchedulerConfig(data_dir=str(tmp_path / "sched")))
    (tmp_path / "repo").mkdir()
    repo = Repository(cfg.targets["nas"])
    repo.open()
    paths = [_backup(repo, _ago(d), source="lab", data=bytes(10)) for d in range(10)]  # newest first
    job = JobConfig(name="n", target="nas", all=True, keep_last=1, schedule="@daily")
    cfg.jobs = {"n": job}

    [plan] = prune.prune(cfg, [job], ["nas"], by="test", dry_run=True)
    reasons = {b.path: why for g in plan.guests for b, why in g.keep}
    assert [p for p in paths if p in reasons] == paths[:5] and all(
        reasons[p].startswith("locked until") for p in paths[1:5])
    [done] = prune.prune(cfg, [job], ["nas"], by="test")
    assert len(done.result.deleted) == 5 and not done.result.failed and not done.error
    assert sorted(b.path for b in list_backups(repo)) == sorted(paths[:5])
    assert _stored(repo)["days"] == 5  # the run that wrote first wrote it


def test_a_retention_on_a_target_whose_lock_cannot_be_read_is_an_error(tmp_path):
    cfg = Config(sources={"lab": SimpleNamespace(name="lab")},
                 targets={"nas": TargetConfig(name="nas", path=str(tmp_path / "repo"))},
                 tuning=Tuning(chunk_size_mib=1), jobs={},
                 scheduler=SchedulerConfig(data_dir=str(tmp_path / "sched")))
    (tmp_path / "repo").mkdir()
    repo = Repository(cfg.targets["nas"])
    repo.open()
    for d in range(3):
        _backup(repo, _ago(400 + d), source="lab")
    (repo.root / LOCK_FILE).write_text("{", encoding="utf-8")
    job = JobConfig(name="n", target="nas", all=True, keep_last=1, schedule="@daily")
    cfg.jobs = {"n": job}
    [outcome] = prune.prune(cfg, [job], ["nas"], by="test")
    assert "retention lock" in outcome.error and outcome.result is None
    assert len(repo.list_snapshots()) == 3


# --------------------------------------------------------------------------- the command line


@pytest.fixture
def locked_config(config, repo_dir):
    with open(config, "a", encoding="utf-8") as f:
        f.write("retention_lock_days = 30\n")  # in [target.local], the last section
    repo = Repository(TargetConfig(name="local", path=str(repo_dir)))
    repo.open()
    paths = [_backup(repo, _ago(d)) for d in (40, 3)]  # an old one, a locked one
    return SimpleNamespace(path=config, repo=repo, old=paths[0], young=paths[1])


def test_list_says_until_when_a_backup_is_locked(locked_config, capsys):
    assert cli.main(["-c", locked_config.path, "list"]) == 0
    lines = capsys.readouterr().out.replace(os.sep, "/").splitlines()
    young = next(line for line in lines if line.startswith(locked_config.young))
    old = next(line for line in lines if line.startswith(locked_config.old))
    assert f"locked until {_ago(3) + 30 * DAY:%Y-%m-%d %H:%M} UTC" in young and "locked" not in old


def test_list_still_lists_when_the_lock_cannot_be_read(locked_config, capsys, caplog):
    (locked_config.repo.root / LOCK_FILE).write_text("{", encoding="utf-8")
    with caplog.at_level(logging.ERROR):
        assert cli.main(["-c", locked_config.path, "list"]) == 0
    assert len(capsys.readouterr().out.splitlines()) == 2 and "cannot be read" in caplog.text


def test_delete_dry_run_says_which_backups_the_lock_keeps(locked_config, capsys):
    assert cli.main(["-c", locked_config.path, "delete", "--guest", "100", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert f"kept (locked until {_ago(3) + 30 * DAY:%Y-%m-%d %H:%M} UTC)  {locked_config.young}" in out
    assert "dry run: 1 backup(s) would be deleted" in out


def test_delete_never_deletes_a_locked_backup(locked_config, caplog):
    with caplog.at_level(logging.ERROR):
        assert cli.main(["-c", locked_config.path, "delete", locked_config.young, "--yes"]) == 2
    assert f"{locked_config.young} is locked until" in caplog.text
    assert cli.main(["-c", locked_config.path, "delete", "--guest", "100", "--yes"]) == 0
    assert [p.replace(os.sep, "/") for p, _ in locked_config.repo.list_snapshots()] == [locked_config.young]
    assert _stored(locked_config.repo)["days"] == 30  # written by the deletion


def test_unprotect_says_the_lock_still_keeps_it(locked_config, capsys):
    assert cli.main(["-c", locked_config.path, "protect", locked_config.young, locked_config.old]) == 0
    assert cli.main(["-c", locked_config.path, "unprotect", locked_config.young, locked_config.old]) == 0
    out = capsys.readouterr().out
    assert f"{locked_config.young}: no longer protected, but locked until" in out
    assert f"{locked_config.old}: no longer protected\n" in out


# --------------------------------------------------------------------------- the web page


def test_the_page_shows_the_lock_and_never_deletes_a_locked_backup(lab, tmp_path):
    lab.cfg.targets["local"].retention_lock_days = 30
    repo = Repository(lab.cfg.targets["local"])
    repo.open()
    young, old = _backup(repo, _ago(3), source="lab"), _backup(repo, _ago(40), source="lab")
    rows = {b["path"]: b for b in lab.manager.catalog("local")}
    assert rows[young]["locked_until"] == (_ago(3) + 30 * DAY).isoformat() and rows[old]["locked_until"] == ""
    assert lab.manager.lock_days("local") == 30
    for dry_run in (True, False):
        with pytest.raises(ConfigError, match=f"{young} is locked until"):
            lab.manager.delete("local", [old, young], dry_run=dry_run)
    with pytest.raises(ConfigError, match="is locked until"):
        lab.manager.delete("local", [young], free=True)  # said at once, nothing started
    assert len(lab.manager.catalog("local")) == 2 and not lab.manager.status()["busy"]
    assert lab.manager.delete("local", [old])["deleted"] == [old]


def test_the_page_says_when_the_lock_cannot_be_read(lab, tmp_path):
    repo = Repository(lab.cfg.targets["local"])
    repo.open()
    _backup(repo, _ago(3), source="lab")
    (repo.root / LOCK_FILE).write_text("{", encoding="utf-8")
    for call in (lambda: lab.manager.catalog("local"), lambda: lab.manager.lock_days("local")):
        with pytest.raises(LockUnreadable, match="no backup is deleted until it reads"):
            call()
