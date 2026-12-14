"""Retention: what each rule keeps, which guests a job covers, the prune job,
``antigrafa prune``."""

import json
import logging
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_cleanup import _backup
from test_cli import _reset_logging, config, repo_dir  # noqa: F401 - fixtures

from antigrafa import cli, prune
from antigrafa import scheduler as sched
from antigrafa.cleanup import list_backups
from antigrafa.config import Config, ConfigError, JobConfig, SchedulerConfig, Tuning, load_config
from antigrafa.retention import Retention, keep_reasons
from antigrafa.runlock import RunLock
from antigrafa.targets import Repository, TargetConfig

UTC = timezone.utc
NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
DAY = timedelta(days=1)


def _b(when, protected=False, unreadable="", locked_until=None):
    return SimpleNamespace(path=when.strftime("s/vm/1/%Y-%m-%dT%H-%M-%SZ"), time=when, protected=protected,
                           unreadable=unreadable, locked_until=locked_until)


def _kept(backups, *policies, now=NOW, tz=UTC):
    reasons = keep_reasons(backups, [(f"job{i}", p) for i, p in enumerate(policies)], now, tz)
    return {b.time: reasons[b.path] for b in backups if b.path in reasons}


def _daily(days, per_day=(22,), start=NOW):
    """Backups at these hours of each of the ``days`` days before ``start``, newest first."""
    out = []
    for d in range(days):
        day = (start - d * DAY).replace(minute=0, second=0, microsecond=0)
        out += [_b(day.replace(hour=h)) for h in sorted(per_day, reverse=True) if day.replace(hour=h) <= start]
    return out


# --------------------------------------------------------------------------- the rules


def test_no_rule_keeps_every_backup():
    backups = _daily(10)
    assert not Retention().active
    assert set(_kept(backups, Retention())) == {b.time for b in backups}


def test_keep_last_keeps_the_newest():
    backups = _daily(10)
    kept = _kept(backups, Retention(last=3))
    assert sorted(kept, reverse=True) == [b.time for b in backups[:3]]
    assert kept[backups[0].time] == "latest" and kept[backups[1].time] == "last (job0)"


def test_keep_daily_keeps_the_newest_of_each_day():
    backups = _daily(6, per_day=(2, 14, 22), start=NOW.replace(hour=23))
    kept = _kept(backups, Retention(daily=3))
    days = [NOW.replace(hour=22) - d * DAY for d in range(3)]
    assert sorted(kept, reverse=True) == days  # 22:00 of the three last days, nothing else
    assert all(why in ("latest", "daily (job0)") for why in kept.values())


def test_a_day_covered_by_keep_last_does_not_count_for_keep_daily():
    # As in Proxmox Backup Server: the next rule only counts the periods not yet covered
    backups = _daily(6, per_day=(2, 14, 22), start=NOW.replace(hour=23))
    kept = _kept(backups, Retention(last=2, daily=2))
    today = NOW.replace(hour=22)
    assert sorted(kept, reverse=True) == [today, today.replace(hour=14), today - DAY, today - 2 * DAY]


def test_days_without_a_backup_do_not_count():
    backups = [_b(NOW - d * DAY) for d in (0, 5, 9, 30)]
    assert set(_kept(backups, Retention(daily=3))) == {NOW, NOW - 5 * DAY, NOW - 9 * DAY}


def test_weeks_months_and_years():
    # One backup each 1st and 15th of the month, for three years
    backups = [_b(datetime(y, m, d, 22, tzinfo=UTC)) for y in (2024, 2025, 2026) for m in range(1, 13)
               for d in (1, 15) if datetime(y, m, d, 22, tzinfo=UTC) <= NOW]
    newest_first = sorted(backups, key=lambda b: b.time, reverse=True)
    weekly = _kept(backups, Retention(weekly=2))
    assert sorted(weekly, reverse=True) == [b.time for b in newest_first[:2]]
    monthly = _kept(backups, Retention(monthly=3))
    assert sorted(monthly, reverse=True) == [datetime(2026, 12, 1, 22, tzinfo=UTC),  # the newest of each month
                                             datetime(2026, 11, 15, 22, tzinfo=UTC),
                                             datetime(2026, 10, 15, 22, tzinfo=UTC)]
    yearly = _kept(backups, Retention(yearly=5))
    assert sorted(yearly, reverse=True) == [datetime(2026, 12, 1, 22, tzinfo=UTC),
                                            datetime(2025, 12, 15, 22, tzinfo=UTC),
                                            datetime(2024, 12, 15, 22, tzinfo=UTC)]


def test_a_week_is_the_iso_week_across_new_year():
    # 2026-12-31 (Thursday) and 2027-01-03 (Sunday) are in the same ISO week (2026-W53)
    late, early = datetime(2026, 12, 31, 22, tzinfo=UTC), datetime(2027, 1, 3, 22, tzinfo=UTC)
    older = datetime(2026, 12, 24, 22, tzinfo=UTC)
    kept = _kept([_b(older), _b(late), _b(early)], Retention(weekly=2), now=early)
    assert set(kept) == {early, older}


def test_keep_days_keeps_everything_recent_besides_the_other_rules():
    # 02:00 and 22:00 each day; now is the 4th at noon
    backups = _daily(10, per_day=(2, 22), start=NOW.replace(hour=23))
    kept = _kept(backups, Retention(days=2, daily=5))
    recent = {b.time for b in backups if b.time >= NOW - 2 * DAY}
    evenings = {NOW.replace(hour=22) - d * DAY for d in range(5)}  # daily counts its 5 days on its own
    assert set(kept) == recent | evenings
    assert kept[NOW.replace(hour=2)] == "last 2 days (job0), until 2026-12-06 02:00 UTC" and kept[NOW.replace(hour=22) - 4 * DAY] == "daily (job0)"


def test_the_newest_backup_is_always_kept():
    backups = [_b(NOW - 40 * DAY), _b(NOW - 50 * DAY)]
    assert _kept(backups, Retention(days=7)) == {NOW - 40 * DAY: "latest"}


def test_protected_backups_are_kept_and_not_counted():
    backups = _daily(5)
    backups[1] = _b(backups[1].time, protected=True)
    kept = _kept(backups, Retention(last=2))
    assert kept == {backups[0].time: "latest", backups[1].time: "protected", backups[2].time: "last (job0)"}


def test_a_protected_newest_backup_is_still_the_latest():
    backups = _daily(4)
    backups[0] = _b(backups[0].time, protected=True)
    kept = _kept(backups, Retention(last=1))
    assert kept == {backups[0].time: "protected", backups[1].time: "last (job0)"}


def test_an_unreadable_backup_is_kept_and_never_the_latest():
    backups = _daily(4)
    backups[0] = _b(backups[0].time, unreadable="manifest unreadable: bad JSON")
    kept = _kept(backups, Retention(last=1))
    assert kept == {backups[0].time: "manifest unreadable", backups[1].time: "latest"}


def test_a_guest_whose_manifests_are_all_unreadable_keeps_them():
    backups = [_b(b.time, unreadable="manifest unreadable: bad JSON") for b in _daily(3)]
    assert set(_kept(backups, Retention(last=1)).values()) == {"manifest unreadable"}


def test_two_policies_keep_what_either_keeps():
    backups = _daily(10)
    kept = _kept(backups, Retention(last=2), Retention(days=4))
    assert set(kept) == {b.time for b in backups if b.time >= NOW - 4 * DAY}
    assert kept[backups[1].time] == "last (job0)" and kept[backups[3].time] == (
        f"last 4 days (job1), until {backups[3].time + 4 * DAY:%Y-%m-%d %H:%M} UTC")


def test_a_policy_without_rules_keeps_everything_for_the_others():
    backups = _daily(5)
    kept = _kept(backups, Retention(last=1), Retention())
    assert set(kept) == {b.time for b in backups}
    assert kept[backups[-1].time] == "job job1 keeps every backup"


def test_days_are_those_of_the_local_time():
    plus2 = timezone(timedelta(hours=2))
    # 22:30 UTC on the 2nd is already the 3rd at UTC+2: the same day as the 3rd at 10:00 UTC
    evening, morning = datetime(2026, 12, 2, 22, 30, tzinfo=UTC), datetime(2026, 12, 3, 10, tzinfo=UTC)
    backups = [_b(evening), _b(morning)]
    assert set(_kept(backups, Retention(daily=2), tz=UTC)) == {evening, morning}
    assert set(_kept(backups, Retention(daily=2), tz=plus2)) == {morning}


def test_a_retention_describes_itself():
    assert Retention().describe() == "every backup"
    assert Retention(last=1, daily=7, weekly=1, days=2).describe() == \
        "the last 1, one a day for 7 days, one a week for 1 week, all those of the last 2 days"


# --------------------------------------------------------------------------- the configuration


def _load(tmp_path, jobs, targets=("nas",)):
    path = tmp_path / "antigrafa.toml"
    text = '[source.lab]\ntype = "proxmox"\nurl = "https://pve:8006"\ntoken_id = "a@pve!b"\ntoken_secret = "s"\n'
    for t in targets:
        text += f'[target.{t}]\npath = "{(tmp_path / t).as_posix()}"\n'
    path.write_text(text + jobs, encoding="utf-8")
    return load_config(path)


def test_a_backup_job_takes_a_retention(tmp_path):
    cfg = _load(tmp_path, '[job.n]\nall = true\nschedule = "@daily"\nkeep_last = 3\nkeep_daily = 7\n')
    job = cfg.jobs["n"]
    assert job.type == "backup" and job.retention == Retention(last=3, daily=7)


def test_a_prune_job_needs_no_target(tmp_path):
    cfg = _load(tmp_path, '[job.p]\ntype = "prune"\nschedule = "@daily"\n', targets=("nas", "local"))
    assert cfg.jobs["p"].type == "prune" and cfg.jobs["p"].target == ""


@pytest.mark.parametrize("keys, message", [
    ('all = true\nkeep_last = -1', "keep_last must be a whole number, 0 or more, not -1"),
    ('all = true\nkeep_daily = true', "keep_daily must be a whole number"),
    ('all = true\nkeep_weekly = "4"', "keep_weekly must be a whole number"),
    # prune_after was removed: a configuration that still has it says what replaced it
    ('all = true\nkeep_last = 2\nprune_after = true', "prune_after was removed: the retention is applied by a "
                                                    "prune job"),
    ('all = true\nprune_after = false', "prune_after was removed"),
    ('type = "copy"\nall = true', "type must be 'backup', 'prune', 'gc'"),
    ('type = "prune"\nguests = [1]', "guests: only for a backup job"),
    ('type = "prune"\nkeep_last = 2\nall = true', "all, keep_last: only for a backup job"),
    ('type = "prune"\nsource = "lab"', "source: only for a backup job"),
    ('type = "prune"\ntarget = "nope"', "unknown target 'nope'"),
])
def test_a_wrong_retention_is_refused(tmp_path, keys, message):
    with pytest.raises(ConfigError, match=f"\\[job.j\\]: .*{message}"):
        _load(tmp_path, f'[job.j]\nschedule = "@daily"\n{keys}\n')


# --------------------------------------------------------------------------- pruning a target


T0 = datetime(2026, 11, 1, 22, 30, tzinfo=UTC)


def _job(name, **keys):
    keys.setdefault("schedule", "0 2 * * *")
    if keys.get("type") != "prune":
        keys.setdefault("all", True)
    return JobConfig(name=name, **keys)


@pytest.fixture
def lab(tmp_path):
    """Two targets; on nas, ten days of backups of guests 100, 101 and 102 from lab."""
    cfg = Config(
        sources={"lab": SimpleNamespace(name="lab")},
        targets={name: TargetConfig(name=name, path=str(tmp_path / name)) for name in ("nas", "local")},
        tuning=Tuning(chunk_size_mib=1),
        jobs={},
        scheduler=SchedulerConfig(data_dir=str(tmp_path / "sched")),
    )
    repos = {}
    for name in cfg.targets:
        (tmp_path / name).mkdir()
        repos[name] = Repository(cfg.targets[name])
        repos[name].open()
    for guest in ("100", "101", "102"):
        for day in range(10):
            _backup(repos["nas"], T0 + day * DAY, guest=guest, source="lab", data=bytes(10))
    return SimpleNamespace(cfg=cfg, repos=repos, now=T0 + 9 * DAY + timedelta(hours=1))


def _left(repo, guest=None):
    return sorted(b.path for b in list_backups(repo) if guest is None or b.guest_id == guest)


def _days(repo, guest):
    return [int(p.split("/")[-1][8:10]) for p in _left(repo, guest)]


def test_a_job_prunes_its_own_guests_only(lab, caplog):
    caplog.set_level(logging.INFO)
    lab.cfg.jobs = {"n": _job("n", target="nas", all=False, guests=["100"], keep_last=3)}
    outcomes = prune.prune(lab.cfg, [lab.cfg.jobs["n"]], ["nas"], by="job n", now=lab.now)
    assert _days(lab.repos["nas"], "100") == [8, 9, 10]
    assert len(_left(lab.repos["nas"], "101")) == len(_left(lab.repos["nas"], "102")) == 10
    [o] = outcomes
    assert len(o.result.deleted) == 7 and o.kept == 3 and not o.error
    assert prune.summary(outcomes) == {"deleted": 7, "kept": 3, "failed": 0, "error": ""}
    assert prune.report_lines(outcomes) == ["Retention on nas: 7 backup(s) deleted, 3 kept, 1 guest(s)"]
    assert "backup lab/vm/100/2026-11-01T22-30-00Z deleted (VM 100 (web), by job n)" in caplog.text


def test_every_guest_of_the_source_but_the_excluded_ones(lab):
    lab.cfg.jobs = {"n": _job("n", target="nas", exclude=["102"], keep_last=2)}
    prune.prune(lab.cfg, [lab.cfg.jobs["n"]], ["nas"], by="job n", now=lab.now)
    assert _days(lab.repos["nas"], "100") == _days(lab.repos["nas"], "101") == [9, 10]
    assert len(_left(lab.repos["nas"], "102")) == 10


def test_another_source_or_target_is_not_touched(lab):
    lab.cfg.sources["other"] = SimpleNamespace(name="other")
    lab.cfg.jobs = {"o": _job("o", source="other", target="nas", keep_last=1),
                    "l": _job("l", source="lab", target="local", keep_last=1)}
    scope = prune.jobs_in_scope(lab.cfg)
    outcomes = prune.prune(lab.cfg, scope, prune.targets_of(lab.cfg, scope), by="t", now=lab.now)
    assert len(_left(lab.repos["nas"])) == 30
    assert [o.target for o in outcomes] == ["local", "nas"] and not any(o.guests for o in outcomes)


def test_a_guest_of_two_jobs_keeps_what_either_keeps(lab):
    lab.cfg.jobs = {"a": _job("a", target="nas", keep_last=2),
                    "b": _job("b", target="nas", all=False, guests=["100"], keep_days=4)}
    prune.prune(lab.cfg, [lab.cfg.jobs["a"]], ["nas"], by="job a", now=lab.now)
    assert _days(lab.repos["nas"], "100") == [7, 8, 9, 10]  # b's last 4 days too
    assert _days(lab.repos["nas"], "101") == [9, 10]


def test_a_job_without_retention_keeps_its_guests_whole(lab):
    lab.cfg.jobs = {"a": _job("a", target="nas", keep_last=2), "b": _job("b", target="nas", guests=["101"],
                                                                          all=False)}
    outcomes = prune.prune(lab.cfg, [lab.cfg.jobs["a"]], ["nas"], by="job a", now=lab.now)
    assert len(_left(lab.repos["nas"], "101")) == 10 and _days(lab.repos["nas"], "100") == [9, 10]
    plan = next(g for g in outcomes[0].guests if g.guest[2] == "101")
    assert plan.jobs == ["a", "b"] and not plan.remove


def test_a_disabled_job_is_not_run_but_its_retention_counts(lab):
    lab.cfg.jobs = {"a": _job("a", target="nas", guests=["100"], all=False, keep_last=1),
                    "old": _job("old", target="nas", keep_last=3, enabled=False)}
    scope = prune.jobs_in_scope(lab.cfg)
    assert [j.name for j in scope] == ["a"]
    prune.prune(lab.cfg, scope, ["nas"], by="t", now=lab.now)
    assert _days(lab.repos["nas"], "100") == [8, 9, 10]  # old's last 3 kept
    assert len(_left(lab.repos["nas"], "101")) == 10  # only old covers it: not pruned


def test_only_the_backups_of_the_preview_are_deleted(lab):
    lab.cfg.jobs = {"n": _job("n", target="nas", all=False, guests=["100"], keep_last=3)}
    [preview] = prune.prune(lab.cfg, [lab.cfg.jobs["n"]], ["nas"], by="t", now=lab.now, dry_run=True)
    previewed = {b.path for b in preview.remove[1:]}  # the newest of them was not in the preview
    [o] = prune.prune(lab.cfg, [lab.cfg.jobs["n"]], ["nas"], by="t", now=lab.now, only=previewed)
    assert _days(lab.repos["nas"], "100") == [7, 8, 9, 10] and len(o.result.deleted) == 6
    [plan] = o.guests
    assert plan.keep[-1] == (preview.remove[0], prune.NOT_PREVIEWED) and o.kept == 4
    assert [b.time for b, _ in plan.keep] == sorted((b.time for b, _ in plan.keep), reverse=True)
    [o] = prune.prune(lab.cfg, [lab.cfg.jobs["n"]], ["nas"], by="t", now=lab.now, only=set())
    assert o.result.deleted == [] and _days(lab.repos["nas"], "100") == [7, 8, 9, 10]


def test_a_dry_run_deletes_nothing(lab):
    lab.cfg.jobs = {"n": _job("n", target="nas", keep_last=1)}
    outcomes = prune.prune(lab.cfg, [lab.cfg.jobs["n"]], ["nas"], by="t", dry_run=True, now=lab.now)
    assert len(_left(lab.repos["nas"])) == 30 and outcomes[0].result is None
    assert len(outcomes[0].remove) == 27
    assert prune.report_lines(outcomes, dry_run=True) == [
        "Retention on nas: 27 backup(s) would be deleted, 3 kept, 3 guest(s)"]


def test_protected_backups_are_never_pruned(lab):
    lab.cfg.jobs = {"n": _job("n", target="nas", keep_last=1)}
    first = _left(lab.repos["nas"], "100")[0]
    lab.repos["nas"].protect(first)
    prune.prune(lab.cfg, [lab.cfg.jobs["n"]], ["nas"], by="t", now=lab.now)
    assert _left(lab.repos["nas"], "100") == [first, _left(lab.repos["nas"], "100")[-1]]


def test_a_cancel_stops_the_deletions(lab):
    lab.cfg.jobs = {"n": _job("n", target="nas", keep_last=1)}
    cancel = threading.Event()
    cancel.set()
    outcomes = prune.prune(lab.cfg, [lab.cfg.jobs["n"]], ["nas", "local"], by="t", cancel=cancel, now=lab.now)
    assert len(_left(lab.repos["nas"])) == 30
    assert [o.error for o in outcomes] == ["cancelled"] * 2


def test_a_cancel_midway_says_what_was_left(lab, monkeypatch):
    lab.cfg.jobs = {"n": _job("n", target="nas", keep_last=1)}
    cancel = threading.Event()
    real = Repository.delete_backup

    def delete_then_cancel(self, name):
        real(self, name)
        cancel.set()

    monkeypatch.setattr(Repository, "delete_backup", delete_then_cancel)
    [o] = prune.prune(lab.cfg, [lab.cfg.jobs["n"]], ["nas"], by="t", cancel=cancel, now=lab.now)
    assert len(o.result.deleted) == 1 and o.error == "cancelled, 26 backup(s) not deleted"
    assert prune.summary([o])["error"] == "nas: cancelled, 26 backup(s) not deleted"


def test_a_target_that_fails_does_not_stop_the_others(lab, tmp_path, caplog):
    lab.cfg.jobs = {"n": _job("n", target="nas", keep_last=1), "l": _job("l", target="local", keep_last=1)}
    lab.cfg.targets["local"] = TargetConfig(name="local", path=str(tmp_path / "unplugged" / "drive"))
    outcomes = prune.prune(lab.cfg, prune.jobs_in_scope(lab.cfg), ["local", "nas"], by="t", now=lab.now)
    assert outcomes[0].error and len(_left(lab.repos["nas"])) == 3
    assert prune.report_lines(outcomes)[0].startswith("Retention on local: not applied: ")
    assert prune.summary(outcomes)["error"].startswith("local: ")
    assert "retention on local: " in caplog.text


def test_a_failed_deletion_is_counted(lab, monkeypatch):
    lab.cfg.jobs = {"n": _job("n", target="nas", guests=["100"], all=False, keep_last=8)}

    def refuse(self, name):
        raise PermissionError("read-only")

    monkeypatch.setattr(Repository, "delete_backup", refuse)
    outcomes = prune.prune(lab.cfg, [lab.cfg.jobs["n"]], ["nas"], by="t", now=lab.now)
    assert prune.summary(outcomes) == {"deleted": 0, "kept": 8, "failed": 2, "error": "2 backup(s) not deleted"}
    assert prune.report_lines(outcomes) == ["Retention on nas: 0 backup(s) deleted, 2 failed, 8 kept, 1 guest(s)"]


def test_the_scope_of_a_prune(lab):
    lab.cfg.jobs = {"n": _job("n", target="nas", keep_last=1), "plain": _job("plain", target="nas"),
                    "l": _job("l", target="local", keep_daily=3),
                    "p": _job("p", type="prune"), "pn": _job("pn", type="prune", target="nas")}
    assert [j.name for j in prune.jobs_in_scope(lab.cfg)] == ["l", "n"]
    assert [j.name for j in prune.jobs_in_scope(lab.cfg, "p")] == ["l", "n"]
    assert [j.name for j in prune.jobs_in_scope(lab.cfg, "pn")] == ["n"]
    assert [j.name for j in prune.jobs_in_scope(lab.cfg, "l")] == ["l"]
    assert prune.targets_of(lab.cfg, prune.jobs_in_scope(lab.cfg)) == ["local", "nas"]
    assert prune.targets_of(lab.cfg, prune.jobs_in_scope(lab.cfg), "nas") == ["nas"]
    with pytest.raises(ConfigError, match="job plain has no retention"):
        prune.jobs_in_scope(lab.cfg, "plain")
    with pytest.raises(ConfigError, match="unknown job nope"):
        prune.jobs_in_scope(lab.cfg, "nope")
    with pytest.raises(ConfigError, match="unknown target: nope"):
        prune.targets_of(lab.cfg, [], "nope")
    assert prune.report_lines([]) == ["Retention: no backup job has one (keep_last, keep_daily...): nothing to do"]


# --------------------------------------------------------------------------- jobs


def test_a_prune_job_applies_every_retention_and_records_it(lab, caplog):
    caplog.set_level(logging.INFO)
    lab.cfg.jobs = {"n": _job("n", target="nas", keep_last=2), "p": _job("p", type="prune")}
    result, lines = sched.execute_job(lab.cfg, lab.cfg.jobs["p"], by="scheduler")
    assert {k: result[k] for k in ("kind", "state", "by", "deleted", "kept", "failed", "error")} == {
        "kind": "prune", "state": "ok", "by": "scheduler", "deleted": 24, "kept": 6, "failed": 0, "error": ""}
    assert lines == ["Retention on nas: 24 backup(s) deleted, 6 kept, 3 guest(s)"]
    assert len(_left(lab.repos["nas"])) == 6
    state = sched.read_job_state(lab.cfg.scheduler.directory, "p")
    assert state["last"] == result and state["last_start"] == result["started"]
    assert "job p: retention of 1 backup job(s) on nas" in caplog.text and "job p ended: ok" in caplog.text


def test_a_prune_job_that_fails_says_why(lab, tmp_path):
    lab.cfg.jobs = {"n": _job("n", target="nas", keep_last=2), "p": _job("p", type="prune")}
    lab.cfg.targets["nas"] = TargetConfig(name="nas", path=str(tmp_path / "unplugged" / "drive"))
    result, _ = sched.execute_job(lab.cfg, lab.cfg.jobs["p"], by="cli")
    assert result["state"] == "failed" and result["error"].startswith("nas: ")


def test_a_prune_job_that_cannot_start_fails(lab, monkeypatch):
    lab.cfg.jobs = {"p": _job("p", type="prune")}
    monkeypatch.setattr(prune, "jobs_in_scope", lambda cfg, name: (_ for _ in ()).throw(ConfigError("broken")))
    result, lines = sched.execute_job(lab.cfg, lab.cfg.jobs["p"], by="cli")
    assert (result["state"], result["error"], lines) == ("failed", "broken", [])


def test_a_cancelled_prune_job(lab):
    lab.cfg.jobs = {"n": _job("n", target="nas", keep_last=2), "p": _job("p", type="prune")}
    cancel = threading.Event()
    cancel.set()
    result, _ = sched.execute_job(lab.cfg, lab.cfg.jobs["p"], by="cli", cancel=cancel)
    assert result["state"] == "cancelled" and len(_left(lab.repos["nas"])) == 30


def test_a_prune_job_is_followed_as_a_prune(lab):
    from antigrafa.liverun import LiveRun

    lab.cfg.jobs = {"n": _job("n", target="nas", keep_last=2), "p": _job("p", type="prune")}
    with LiveRun(lab.cfg.scheduler.directory, "p", by="cli", publish=60) as live:
        sched.execute_job(lab.cfg, lab.cfg.jobs["p"], by="cli", live=live)
    data = json.loads(live.path.read_text())
    assert data["kind"] == "prune" and data["state"] == "ok" and data["target"] == "nas"
    assert data["report"] == ["Retention on nas: 24 backup(s) deleted, 6 kept, 3 guest(s)"]


class _NoBackup:
    """A runner that says each guest is backed up, and writes nothing (their backups are
    already in the target)."""

    def __init__(self, *args, on_result=None, **kwargs):
        self.controller = SimpleNamespace(stats=lambda: {"raw_bytes": 0})
        self.on_result = on_result

    def run(self, guests):
        for g in guests:
            self.on_result(SimpleNamespace(guest=g, ok=True, error="", snapshot="", duration=0.0, timings={},
                                           disks=[]))

    def close(self):
        pass


def _guests_job(lab, monkeypatch):
    from antigrafa import operations
    from antigrafa.platforms.base import Guest

    guests = [Guest("100", "vm", "web", "pve1"), Guest("101", "vm", "db", "pve1")]
    monkeypatch.setattr(sched, "prepare_backup", lambda cfg, source, target, ids, every, exclude: (
        SimpleNamespace(name="lab"), operations.open_repository(cfg, target), [g for g in guests if g.id in ids]))


def test_a_backup_job_never_applies_its_retention_itself(lab, monkeypatch):
    # The retention is a prune job's: a backup job only backs up (prune_after was removed)
    _guests_job(lab, monkeypatch)
    lab.cfg.jobs = {"n": _job("n", target="nas", all=False, guests=["100"], keep_last=2)}
    result, lines = sched.execute_job(lab.cfg, lab.cfg.jobs["n"], by="scheduler", runner_class=_NoBackup)
    assert result["state"] == "ok" and "pruned" not in result
    assert not any(line.startswith("Retention") for line in lines)
    assert len(_left(lab.repos["nas"])) == 30
    lab.cfg.jobs["p"] = _job("p", type="prune")
    sched.execute_job(lab.cfg, lab.cfg.jobs["p"], by="scheduler")  # the prune job applies it
    assert _days(lab.repos["nas"], "100") == [9, 10] and len(_left(lab.repos["nas"], "101")) == 10


def test_a_cancelled_backup_job_with_a_retention_deletes_nothing(lab, monkeypatch):
    _guests_job(lab, monkeypatch)
    lab.cfg.jobs = {"n": _job("n", target="nas", all=False, guests=["100"], keep_last=2)}
    cancel = threading.Event()
    cancel.set()
    result, _ = sched.execute_job(lab.cfg, lab.cfg.jobs["n"], by="scheduler", runner_class=_NoBackup, cancel=cancel)
    assert "pruned" not in result and len(_left(lab.repos["nas"])) == 30


def test_a_failing_deletion_never_fails_a_backup_job(lab, monkeypatch):
    # A backup job deletes nothing: only the prune job fails when a deletion does
    _guests_job(lab, monkeypatch)
    lab.cfg.jobs = {"n": _job("n", target="nas", all=False, guests=["100"], keep_last=2),
                    "p": _job("p", type="prune")}
    monkeypatch.setattr(Repository, "delete_backup", lambda self, name: (_ for _ in ()).throw(OSError("busy")))
    result, _ = sched.execute_job(lab.cfg, lab.cfg.jobs["n"], by="scheduler", runner_class=_NoBackup)
    assert result["guests_ok"] == 1 and result["state"] == "ok" and result["error"] == ""
    pruned, _ = sched.execute_job(lab.cfg, lab.cfg.jobs["p"], by="scheduler")
    assert pruned["state"] == "failed" and "8 backup(s) not deleted" in pruned["error"]


def test_the_scheduler_takes_the_lock_as_a_prune(lab):
    lab.cfg.jobs = {"p": _job("p", type="prune")}
    seen = {}

    def execute(cfg, job, **kwargs):
        seen.update(RunLock(cfg.scheduler.directory).holder())
        return {}, []

    scheduler = sched.Scheduler("x", load=lambda path: lab.cfg, execute=execute)
    scheduler.run_job("p")
    assert seen["what"] == "prune" and seen["job"] == "p"


def test_job_summaries_show_the_retention(lab):
    lab.cfg.jobs = {"n": _job("n", target="nas", keep_last=2), "plain": _job("plain", target="nas"),
                    "l": _job("l", target="local", keep_last=1),
                    "p": _job("p", type="prune"), "pn": _job("pn", type="prune", target="nas"),
                    "off": _job("off", type="prune", enabled=False)}
    by_name = {j["name"]: j for j in sched.job_summaries(lab.cfg)}
    # The prune jobs that apply each backup job's retention: those of its target or of every target, enabled
    assert (by_name["n"]["type"], by_name["n"]["retention"], by_name["n"]["pruned_by"]) == ("backup", "the last 2",
                                                                                           ["p", "pn"])
    assert by_name["l"]["pruned_by"] == ["p"]
    assert by_name["plain"]["retention"] == "" and by_name["plain"]["pruned_by"] == []  # nothing to apply
    assert by_name["p"]["pruned_by"] == []
    del lab.cfg.jobs["p"]
    assert {j["name"]: j for j in sched.job_summaries(lab.cfg)}["l"]["pruned_by"] == []
    assert by_name["p"]["what"] == "retention of the backup jobs on every target" and by_name["p"]["type"] == "prune"
    assert by_name["pn"]["what"] == "retention of the backup jobs on nas"


# --------------------------------------------------------------------------- the command line


@pytest.fixture
def prune_config(config, repo_dir, tmp_path):
    """The command line's configuration with a backup job keeping 2 backups, and 5 backups of VM 100."""
    with open(config, "a") as f:
        f.write(f'\n[scheduler]\ndata_dir = "{(tmp_path / "sched").as_posix()}"\n'
                '[job.nightly]\nall = true\nschedule = "@daily"\nkeep_last = 2\n'
                '[job.cleanup]\ntype = "prune"\nevery = "1d"\n')
    repo = Repository(TargetConfig(name="local", path=str(repo_dir)))
    repo.open()
    for day in range(5):
        _backup(repo, T0 + day * DAY, source="cluster1", data=bytes(10))
    return SimpleNamespace(path=config, repo=repo)


def test_prune_dry_run_shows_what_goes_and_why(prune_config, capsys):
    assert cli.main(["-c", prune_config.path, "prune", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "local: VM 100 (web) from cluster1 (jobs nightly): 3 to delete, 2 kept" in out
    assert "  keep    cluster1/vm/100/2026-11-05T22-30-00Z" in out and "latest" in out
    assert "  keep    cluster1/vm/100/2026-11-04T22-30-00Z" in out and "last (nightly)" in out
    assert "  DELETE  cluster1/vm/100/2026-11-01T22-30-00Z" in out
    assert "Retention on local: 3 backup(s) would be deleted, 2 kept, 1 guest(s)" in out
    assert "dry run: nothing changed" in out and len(_left(prune_config.repo)) == 5


def test_prune_with_yes_deletes_without_asking(prune_config, capsys):
    assert cli.main(["-c", prune_config.path, "prune", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "Retention on local: 3 backup(s) deleted, 2 kept, 1 guest(s)" in out
    assert "antigrafa gc frees the space of the chunks no backup uses any more" in out
    assert _days(prune_config.repo, "100") == [4, 5]


def test_prune_asks_first_and_does_nothing_on_no(prune_config, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", lambda question: "n")
    assert cli.main(["-c", prune_config.path, "prune"]) == 1
    assert "nothing deleted" in capsys.readouterr().out and len(_left(prune_config.repo)) == 5
    monkeypatch.setattr("builtins.input", lambda question: "y")
    assert cli.main(["-c", prune_config.path, "prune", "--job", "nightly"]) == 0
    assert len(_left(prune_config.repo)) == 2


def test_prune_with_nothing_to_delete(prune_config, capsys):
    assert cli.main(["-c", prune_config.path, "prune", "--yes"]) == 0
    capsys.readouterr()
    assert cli.main(["-c", prune_config.path, "prune", "--job", "cleanup"]) == 0  # no terminal needed
    assert "Retention on local: 0 backup(s) would be deleted, 2 kept" in capsys.readouterr().out


def test_prune_waits_until_no_backup_runs(prune_config, tmp_path, quick_lock, caplog):
    caplog.set_level(logging.INFO)
    lock = RunLock(tmp_path / "sched")
    assert lock.try_acquire({"by": "scheduler", "job": "nightly"})
    timer = threading.Timer(0.3, lock.release)
    timer.start()
    try:
        assert cli.main(["-c", prune_config.path, "prune", "--yes"]) == 0
    finally:
        timer.join()
    assert "waiting until no backup or restore runs (now: job nightly (started by the scheduler)" in caplog.text
    assert len(_left(prune_config.repo)) < 5  # pruned once the backup ended


def test_prune_without_a_retention(config, capsys, caplog):
    with open(config, "a") as f:
        f.write('[job.plain]\nall = true\nschedule = "@daily"\n')
    assert cli.main(["-c", config, "prune"]) == 0
    assert "no enabled backup job has a retention" in capsys.readouterr().out
    assert cli.main(["-c", config, "prune", "--job", "plain"]) == 2
    assert "job plain has no retention" in caplog.text


def test_prune_of_a_target_no_job_uses(prune_config, tmp_path, capsys):
    path = Path(prune_config.path)
    text = path.read_text(encoding="utf-8").replace("[job.nightly]\n", '[job.nightly]\ntarget = "local"\n')
    path.write_text(text + f'[target.other]\npath = "{tmp_path.as_posix()}"\n', encoding="utf-8")
    assert cli.main(["-c", prune_config.path, "prune", "--target", "other"]) == 0
    assert "no backup job with a retention backs up to other" in capsys.readouterr().out


def test_prune_reports_a_target_that_fails(prune_config, monkeypatch, capsys):
    def unavailable(cfg, name, **kwargs):
        from antigrafa.targets import TargetUnavailable
        raise TargetUnavailable(f"{name}: not mounted")

    monkeypatch.setattr(prune, "open_repository", unavailable)
    assert cli.main(["-c", prune_config.path, "prune", "--dry-run"]) == 1
    assert "Retention on local: not applied: local: not mounted" in capsys.readouterr().out


def test_job_list_shows_the_retention_and_the_last_prune(prune_config, capsys):
    cfg = load_config(prune_config.path)
    sched.execute_job(cfg, cfg.jobs["cleanup"], by="cli")
    sched.record_end(cfg.scheduler.directory, "nightly", {  # as written by a version with prune_after
        "started": T0.isoformat(), "state": "ok", "guests_ok": 1, "guests_total": 1,
        "pruned": {"deleted": 4, "kept": 2, "failed": 0, "error": ""}})
    assert cli.main(["-c", prune_config.path, "job", "list"]) == 0
    out = capsys.readouterr().out
    assert "  keep:  the last 2; applied by cleanup" in out
    assert "  what:  retention of the backup jobs on every target" in out
    assert "1/1 OK" in out and "old backup(s) deleted" not in out
    assert ", 3 deleted, 2 kept" in out


def test_job_list_says_when_no_prune_job_applies_a_retention(prune_config, capsys):
    path = Path(prune_config.path)
    path.write_text(path.read_text(encoding="utf-8").replace('[job.cleanup]\ntype = "prune"\n',
                                                             '[job.cleanup]\ntype = "prune"\nenabled = false\n'),
                    encoding="utf-8")
    assert cli.main(["-c", prune_config.path, "job", "list"]) == 0
    assert "  keep:  the last 2; no prune job applies it (antigrafa prune does)" in capsys.readouterr().out
