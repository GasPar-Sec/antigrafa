"""Applying the retention of the backup jobs to their targets: ``antigrafa prune``, a job
of type "prune", or the Manage page of the web interface.

Each backup job covers its guests in its target: the ids of ``guests``, or with
``all = true`` every guest of its source in the target (one no longer on the source
too), minus ``exclude``. The backups of a guest are pruned when a job in the scope
(the job run, or every enabled backup job with a retention) covers it; what is kept
then comes from every backup job covering it, enabled or not (see ``antigrafa.retention``).
A guest that no job covers is never pruned; nor is one that a job without a retention
covers. Backups made by ``antigrafa backup`` count with those of the jobs.

Deleting is ``antigrafa.cleanup.delete_backups``: the caller holds the run lock, except
for a dry run. Chunks stay until a garbage collection.
"""

from __future__ import annotations

import logging
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone, tzinfo

from .cleanup import Backup, DeleteResult, delete_backups, list_backups
from .config import Config, ConfigError, JobConfig
from .operations import open_repository
from .retention import keep_reasons
from .targets import TargetUnavailable

log = logging.getLogger(__name__)

NOT_PREVIEWED = "due since the preview: deleted next time"


@dataclass
class GuestPlan:
    target: str
    guest: tuple[str, str, str]  # source, kind, id
    label: str
    jobs: list[str]  # the backup jobs whose retention applies
    keep: list[tuple[Backup, str]] = field(default_factory=list)  # newest first, with why
    remove: list[Backup] = field(default_factory=list)  # newest first


@dataclass
class TargetOutcome:
    target: str
    guests: list[GuestPlan] = field(default_factory=list)
    result: DeleteResult | None = None  # None: a dry run, or the target failed
    error: str = ""

    @property
    def remove(self) -> list[Backup]:
        return [b for g in self.guests for b in g.remove]

    @property
    def kept(self) -> int:
        return sum(len(g.keep) for g in self.guests)


def job_target(cfg: Config, job: JobConfig) -> str:
    return job.target or next(iter(cfg.targets))  # "": the only one (checked when loaded)


def job_source(cfg: Config, job: JobConfig) -> str:
    return job.source or next(iter(cfg.sources), "")


def covers(cfg: Config, job: JobConfig, source: str, guest_id: str) -> bool:
    """``job`` backs up this guest (to its target)."""
    if job.type != "backup" or source != job_source(cfg, job) or guest_id in job.exclude:
        return False
    return job.all or guest_id in job.guests


def jobs_in_scope(cfg: Config, name: str | None = None) -> list[JobConfig]:
    """The backup jobs whose guests are pruned: the one named, those of the prune job
    named (every enabled backup job with a retention, on its target), or all of them."""
    if name is not None:
        job = cfg.jobs.get(name)
        if job is None:
            raise ConfigError(f"unknown job {name} ({', '.join(sorted(cfg.jobs)) or 'none configured'})")
        if job.type == "backup":
            if not job.retention.active:
                raise ConfigError(f"job {name} has no retention (keep_last, keep_daily...): every backup is kept")
            return [job]
    every = [j for _, j in sorted(cfg.jobs.items()) if j.type == "backup" and j.enabled and j.retention.active]
    if name is not None and cfg.jobs[name].target:  # a prune job limited to one target
        every = [j for j in every if job_target(cfg, j) == cfg.jobs[name].target]
    return every


def targets_of(cfg: Config, scope: list[JobConfig], only: str | None = None) -> list[str]:
    if only is not None and only not in cfg.targets:
        raise ConfigError(f"unknown target: {only}")
    found = {job_target(cfg, j) for j in scope}
    return sorted(found if only is None else found & {only})


def plan_target(cfg: Config, target: str, scope: list[JobConfig], backups: list[Backup], now: datetime,
                tz: tzinfo | None = None) -> list[GuestPlan]:
    """What the retention keeps and deletes of the guests ``scope`` covers in ``target``."""
    mine = [j for j in scope if job_target(cfg, j) == target]
    backing = [j for _, j in sorted(cfg.jobs.items()) if j.type == "backup" and job_target(cfg, j) == target]
    groups: dict[tuple[str, str, str], list[Backup]] = defaultdict(list)
    for b in backups:
        groups[b.guest].append(b)
    plans = []
    for guest, theirs in sorted(groups.items()):
        source, _, guest_id = guest
        if not any(covers(cfg, j, source, guest_id) for j in mine):
            continue
        jobs = [j for j in backing if covers(cfg, j, source, guest_id)]
        reasons = keep_reasons(theirs, [(j.name, j.retention) for j in jobs], now, tz)
        newest_first = sorted(theirs, key=lambda b: b.time, reverse=True)
        readable = [b for b in newest_first if not b.unreadable]
        plan = GuestPlan(target, guest, f"{(readable or newest_first)[0].label} from {source}", [j.name for j in jobs])
        for b in newest_first:
            if b.path in reasons:
                plan.keep.append((b, reasons[b.path]))
            else:
                plan.remove.append(b)
        plans.append(plan)
    return plans


def prune(
    cfg: Config,
    scope: list[JobConfig],
    targets: list[str],
    *,
    by: str,
    user: str = "",
    dry_run: bool = False,
    cancel: threading.Event | None = None,
    now: datetime | None = None,
    tz: tzinfo | None = None,
    only: set[str] | None = None,
) -> list[TargetOutcome]:
    """Apply the retention of ``scope`` to ``targets``; a target that fails does not stop
    the others. Not a dry run: the caller holds the run lock. ``only``: the paths of the
    backups that may be deleted (those of a preview the user confirmed); one the
    retention would delete now but is not among them is kept, until the next time."""
    now = now or datetime.now(timezone.utc)
    outcomes = []
    for name in targets:
        outcome = TargetOutcome(name)
        outcomes.append(outcome)
        if cancel is not None and cancel.is_set():
            outcome.error = "cancelled"
            continue
        try:
            repo = open_repository(cfg, name, claim=not dry_run)
            outcome.guests = plan_target(cfg, name, scope, list_backups(repo), now, tz)
            if only is not None:
                for plan in outcome.guests:
                    later = [b for b in plan.remove if b.path not in only]
                    plan.remove = [b for b in plan.remove if b.path in only]
                    plan.keep += [(b, NOT_PREVIEWED) for b in later]
                    plan.keep.sort(key=lambda kept: kept[0].time, reverse=True)
            if not dry_run:
                outcome.result = delete_backups(repo, outcome.remove, by=by, user=user, cancel=cancel)
                done = len(outcome.result.deleted) + len(outcome.result.failed)
                if done < len(outcome.remove):  # stopped by ``cancel``
                    outcome.error = f"cancelled, {len(outcome.remove) - done} backup(s) not deleted"
        except (ConfigError, TargetUnavailable, OSError) as exc:
            outcome.error = str(exc) or type(exc).__name__
            log.error("retention on %s: %s", name, outcome.error)
    return outcomes


def summary(outcomes: list[TargetOutcome]) -> dict:
    """For the job's state: how many deleted, kept, failed; the errors of the targets."""
    deleted = sum(len(o.result.deleted) for o in outcomes if o.result)
    failed = sum(len(o.result.failed) for o in outcomes if o.result)
    errors = [f"{o.target}: {o.error}" for o in outcomes if o.error]
    if failed:
        errors.append(f"{failed} backup(s) not deleted")
    return {"deleted": deleted, "kept": sum(o.kept for o in outcomes), "failed": failed, "error": "; ".join(errors)}


def report_lines(outcomes: list[TargetOutcome], dry_run: bool = False) -> list[str]:
    """One line per target: what was deleted (or would be), what was kept."""
    if not outcomes:
        return ["Retention: no backup job has one (keep_last, keep_daily...): nothing to do"]
    out = []
    for o in outcomes:
        if o.error and o.result is None:
            out.append(f"Retention on {o.target}: not applied: {o.error}")
            continue
        if dry_run or o.result is None:
            done = f"{len(o.remove)} backup(s) would be deleted"
        else:
            done = f"{len(o.result.deleted)} backup(s) deleted" + (
                f", {len(o.result.failed)} failed" if o.result.failed else "")
        out.append(f"Retention on {o.target}: {done}, {o.kept} kept, {len(o.guests)} guest(s)"
                   + (f" ({o.error})" if o.error else ""))
    return out
