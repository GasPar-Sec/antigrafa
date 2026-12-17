"""Backups and restores started from the web interface, in the background.

Nothing here depends on Django: the views only call ``BackupManager``.

Everything that can be checked quickly is checked before ``start`` (or
``start_restore``) returns (the configuration, the destination, the guests, the
token's rights, the backup to restore), so that the page shows the error at once.
The run then goes on in its own thread; the page follows it through ``status``. Each
run is also written to the scheduler's ``runs/`` directory when it starts and when it
ends, as the scheduler's jobs are (see ``antigrafa.liverun``): the last runs (state,
results, log, report) stay listed after the server or the machine restarts.

Several runs at once, here and with the scheduler and the command line: a run holds a
run slot of the scheduler's directory (see ``antigrafa.runlock``). Up to
``max_parallel_jobs`` backups and restores run at once; a deletion, a prune or a garbage
collection runs once nothing else does. A run that cannot start at once is accepted all
the same: it waits at the end of the queue shared with the scheduler and the command line
(``RunQueue``), shows as "waiting" (and says what it waits for) until its turn, and can be
cancelled meanwhile. ``queue`` lists that queue, wherever its runs were started;
``move_queued`` and ``cancel_queued`` change it. Each run's log has its own lines only (see ``antigrafa.logscope``).
A job started from the page ("run now") records its start and result in the job's
state, as the scheduler does: a backup job, a prune job (the retention) or a gc job (the
garbage collection), each followed in the run panel.

The backups of a target can be protected, and deleted, from the Manage page; its
garbage collection can be run there too, or only counted (``start_gc``), and its
retention applied after a preview (``retention_preview``, ``start_prune``), without a gc
or prune job.

The jobs run by the scheduler (or ``antigrafa job run``) show among the runs of this
server, with their progress, results and log, and can be cancelled from here: their
process writes them to the scheduler's directory (see ``antigrafa.liverun``).
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from ..config import Config, ConfigError, load_config
from ..jobs import BackupRunner, GuestResult
from .. import cleanup, garbage, liverun, logscope, prune, snapshots
from .. import scheduler as jobs_state
from ..liverun import guest_dict, result_dict
from ..operations import (backup_state, machine_id, new_data_line, open_platform, open_repository, report_lines,
                          select_guests)
from ..overview import SIZES_FILE, SizeCache, disk_usage, machine_info, root_path
from ..platforms.base import Guest, PlatformError, RestoreRequest
from ..progress import Progress
from ..restore import restore_guest
from ..runlock import (QUEUE_POLL, Place, RunCancelled, RunLock, RunQueue, Ticket, describe, for_run, locks_dir,
                       turns_for, wake_all, write_json)
from ..snapnames import server_id
from ..targets import BackupNotFound, ManifestUnreadable, backup_manifest, backup_uuid, mount_fstype

log = logging.getLogger(__name__)

HISTORY = 20  # runs kept in memory and in runs/
LOG_LINES = 2000  # log lines kept per run
LOG_FORMAT = "%(asctime)s %(levelname)-7s %(message)s"


RESTORE_MODES = ("new", "overwrite", "disk-only")
# No guest to follow: on a target (prune and gc: also jobs), or on the nodes of a source (snapshots)
MAINTENANCE = ("prune", "gc", "delete", "snapshots")
KIND_LABELS = {"prune": "retention", "gc": "garbage collection", "delete": "deletion",
               "snapshots": "snapshot deletion"}  # in messages
STOP_MODES = ("", "stop", "force-stop")
ACTIVE = ("waiting", "running", "cancelling")  # a run not ended yet
LOCK_POLL = 2.0  # seconds between two tries of a waiting run


class Busy(Exception):
    """A run cannot be started now."""


def _now() -> datetime:
    return datetime.now().astimezone()


@dataclass
class Run:
    id: int
    user: str
    source: str
    target: str
    guests: list[Guest]
    started: datetime = field(default_factory=_now)
    progress: Progress = field(default_factory=lambda: Progress(label="backup", enabled=False))
    cancel: threading.Event = field(default_factory=threading.Event)
    # (waiting ->) running -> (cancelling ->) ok | failed | cancelled
    state: str = "running"
    waiting: str = ""  # while it waits for its turn: what it waits for
    cancelled_by: str = ""
    results: list[GuestResult] = field(default_factory=list)
    finished: datetime | None = None
    error: str = ""  # the run itself failed (not one guest)
    report: list[str] = field(default_factory=list)
    logs: deque = field(default_factory=lambda: deque(maxlen=LOG_LINES))  # the last lines
    log_total: int = 0  # lines ever logged (the oldest may be gone from ``logs``)
    kind: str = "backup"  # or "restore", or a prune, gc or delete run (see MAINTENANCE)
    # A restore: the backup restored (path in the target), what was asked, what was done
    backup: str = ""
    request: RestoreRequest | None = None
    message: str = ""
    job: str = ""  # a [job.<name>] started from the page
    outcome: dict | None = None  # a prune or gc job: its result, as written to the job's state
    lock: RunLock | None = field(default=None, repr=False)
    ticket: Ticket | None = field(default=None, repr=False)  # its place in the queue while it waits
    uid: str = ""  # its file in runs/ (see liverun)

    def __post_init__(self) -> None:
        if not self.uid:  # starts with the start time, as the scheduler's: pruned in order
            self.uid = f"{self.started:%Y%m%dT%H%M%S%f}-{os.getpid()}-web{self.id}"

    def add_log(self, line: str) -> None:
        self.logs.append(line)
        self.log_total += 1

    @property
    def active(self) -> bool:
        return self.state in ACTIVE

    def summary(self, state: str = "") -> dict:
        """``state``: the final state, before ``self.state`` says it (written to runs/)."""
        state = state or self.state
        if self.kind == "restore":
            done = 0 if state in ACTIVE else 1
            ok = 1 if state == "ok" else 0
        else:
            done = len(self.results)
            ok = sum(1 for r in self.results if r.ok)
        return {
            "id": self.id,
            "kind": self.kind,
            "user": self.user,
            "source": self.source,
            "target": self.target,
            "state": state,
            "started": self.started.isoformat(),
            "finished": self.finished.isoformat() if self.finished else None,
            "guests_total": len(self.guests),
            "guests_done": done,
            "guests_ok": ok,
            "guests_failed": done - ok,
            "guest": self.guests[0].label if self.kind == "restore" and self.guests else "",
            "job": self.job,
        }

    def details(self, logs_after: int = 0, state: str = "") -> dict:
        """Everything about the run; ``logs_after``: only the log lines after that many;
        ``state``: as for ``summary``."""
        lines, total = list(self.logs), self.log_total
        first = total - len(lines)  # number of the oldest line kept
        return {
            **self.summary(state),
            "cancelled_by": self.cancelled_by,
            "error": self.error,
            "guests": [guest_dict(g) for g in self.guests],
            "progress": self.progress.snapshot() if self.state in ("running", "cancelling") and not state else None,
            "waiting": self.waiting if self.state == "waiting" and not state else "",
            "results": [result_dict(r) for r in self.results],
            "report": self.report,
            "backup": self.backup,
            "restore": _request_dict(self.request) if self.request else None,
            "message": self.message,
            "outcome": self.outcome,
            "log_total": total,
            "logs": lines[max(logs_after - first, 0) :] if logs_after <= total else lines,
        }


class ExternalRun:
    """A job run by another process (the scheduler, ``antigrafa job run``), as its file says."""

    def __init__(self, run_id: int, uid: str, data: dict) -> None:
        self.id = run_id
        self.uid = uid
        self.data = data
        self.kind = data.get("kind") or "backup"
        self.state = data.get("state") or "failed"
        self.started = data.get("started") or ""

    @property
    def active(self) -> bool:
        return self.state in liverun.ACTIVE

    def summary(self) -> dict:
        return {"id": self.id, **{k: self.data.get(k) for k in liverun.SUMMARY_KEYS}, "external": True}

    def details(self, logs_after: int = 0) -> dict:
        lines = list(self.data.get("logs") or [])
        total = int(self.data.get("log_total") or 0)
        first = total - len(lines)
        out = {k: v for k, v in self.data.items() if k not in ("pid", "heartbeat")}
        return {**out, **self.summary(), "logs": lines[max(logs_after - first, 0):] if logs_after <= total else lines}


def _started(run) -> str:
    return run.started if isinstance(run, ExternalRun) else run.started.isoformat()


def _request_dict(r: RestoreRequest) -> dict:
    mode = "overwrite" if r.overwrite else "disk-only" if r.disk_only else "new"
    return {"guest_id": r.guest_id, "host": r.host, "storage": r.storage, "mode": mode, "stop": r.stop,
            "start": r.start}


def catalog_dict(b: cleanup.Backup, latest: bool, retention: str | None = None) -> dict:
    """One backup of a target, as the Manage page lists it. ``retention``: why the retention
    keeps it, "" when it deletes it, None when no backup job with a retention covers it."""
    guest = b.manifest.get("guest") or {}
    return {
        "path": b.path,
        "uuid": b.uuid,
        "source": b.source,
        "kind": b.kind,
        "id": b.guest_id,
        "name": guest.get("name") or "",
        "host": guest.get("host") or "",
        "time": b.time.isoformat(),
        "size": b.size,
        "protected": b.protected,
        "unreadable": b.unreadable,
        "latest": latest,
        # "": not locked (any more); else the end of the retention lock
        "locked_until": b.locked_until.isoformat() if b.locked() else "",
        "retention": None if retention is None else {"keep": bool(retention), "why": retention},
    }


def snapshot_dict(e: snapshots.Entry) -> dict:
    """A snapshot on the nodes, as the Snapshots page lists it."""
    s = e.snapshot
    return {
        "key": list(e.key),  # names it in a deletion
        "guest": s.guest.label if s.guest else f"guest {s.guest_id}",
        "host": s.host,
        "storage": s.storage,
        "path": s.path,
        "taken": e.taken.isoformat() if e.taken else "",
        "used": s.used,
        "state": e.state,
        "why": e.why,
        "lock": s.lock,
        "ours": e.ours,
        "deletable": bool(snapshots.choose([e], snapshots.Scope(keys=frozenset([e.key])))[0]),
    }


def backup_dict(path: str, manifest: dict) -> dict:
    """One backup of a target, as the restore page lists it."""
    guest = manifest.get("guest") or {}
    disks = manifest.get("disks") or []
    parts = path.split("/")
    return {
        "path": path,
        "uuid": backup_uuid(path, manifest),
        "source": manifest.get("source") or parts[0],
        "kind": guest.get("kind") or (parts[1] if len(parts) > 1 else ""),
        "id": str(guest.get("id") or (parts[2] if len(parts) > 2 else "")),
        "name": guest.get("name") or "",
        "host": guest.get("host") or "",
        "time": manifest.get("time") or "",
        "size": sum(int(d.get("size") or 0) for d in disks),
        "disks": [{"key": d.get("key"), "volume": d.get("volume"), "size": d.get("size")} for d in disks],
    }


class _RunLog(logging.Handler):
    """Copies the engine's log records into the log of the run they belong to (see
    ``antigrafa.logscope``): with several runs at once, each shows its own lines."""

    def __init__(self, manager: BackupManager) -> None:
        super().__init__()
        self.manager = manager
        self.setFormatter(logging.Formatter(LOG_FORMAT, datefmt="%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:
        uid = logscope.current.get()
        if not uid or record.name.startswith(__package__):
            return
        run = self.manager.own_run(uid)
        if run is not None:
            run.add_log(self.format(record))


class BackupManager:
    def __init__(
        self,
        config_path: str,
        load: Callable[[str], Config] = load_config,
        runner_class=BackupRunner,
    ) -> None:
        self.config_path = config_path
        self._load = load
        self._runner_class = runner_class
        self._lock = threading.Lock()
        self._turn_lock = threading.Lock()  # a new run: its place among the waiting runs
        self._runs: deque[Run] = deque(maxlen=HISTORY)  # newest first
        self._threads: dict[int, threading.Thread] = {}
        self._next_id = 1
        self._external_ids: dict[str, int] = {}  # file of a job run elsewhere -> its id here
        self._external_cache: dict = {}  # the files already read (see liverun.read_runs)
        self._log = _RunLog(self)
        logging.getLogger("antigrafa").addHandler(self._log)
        self._sizes = SizeCache()  # space taken by each destination, measured in the background

    def close(self) -> None:
        logging.getLogger("antigrafa").removeHandler(self._log)
        self._sizes.stop()

    # ----------------------------------------------------------------- reading

    def config(self) -> Config:
        """Read again on every use: changes to the file apply without a restart."""
        return self._load(self.config_path)

    def choices(self) -> dict:
        cfg = self.config()
        return {"sources": sorted(cfg.sources), "targets": sorted(cfg.targets)}

    def guests(self, source: str | None) -> list[dict]:
        platform = open_platform(self.config(), source or None)
        guests = platform.guests()
        if not guests:
            platform.check_access([])  # nothing visible: no guest, or no right?
        return [guest_dict(g) for g in guests]

    def backups(self, target: str | None) -> list[dict]:
        """The complete backups of a target, the most recent first."""
        repo = open_repository(self.config(), target or None)
        found = [backup_dict(path.replace("\\", "/"), manifest) for path, manifest in repo.list_snapshots()]
        return sorted(found, key=lambda b: (b["time"], b["path"]), reverse=True)

    def catalog(self, target: str | None) -> list[dict]:
        """Every backup of a target for the Manage page, the most recent first: those whose
        manifest cannot be read too (they can be deleted), whether each is protected, and
        whether it is the latest of its guest."""
        repo = open_repository(self.config(), target or None)
        found = cleanup.list_backups(repo)
        latest = {}
        for b in found:
            if b.guest not in latest or b.time > latest[b.guest].time:
                latest[b.guest] = b
        plan = self._retention_now(repo.cfg.name, found)
        out = [catalog_dict(b, latest[b.guest] is b, plan.get(b.path)) for b in found]
        return sorted(out, key=lambda b: (b["time"], b["path"]), reverse=True)

    def _retention_now(self, target: str, found: list[cleanup.Backup]) -> dict[str, str]:
        """What the retention of the backup jobs decides now for each backup of ``target``:
        path -> why it is kept, or "" when it would be deleted (absent: no job covers it)."""
        cfg = self.config()
        scope = prune.jobs_in_scope(cfg)
        if target not in prune.targets_of(cfg, scope):
            return {}
        plan: dict[str, str] = {}
        for g in prune.plan_target(cfg, target, scope, found, datetime.now(timezone.utc)):
            plan.update({b.path: why for b, why in g.keep})
            plan.update({b.path: "" for b in g.remove})
        return plan

    def lock_days(self, target: str | None) -> int:
        """The retention lock of a target, in days (0: none): the configuration's, or the
        higher one written in the target."""
        return open_repository(self.config(), target or None).lock_days()

    def target_info(self, target: str | None) -> dict:
        """For the Manage page: the retention lock of a target, when its retention runs next
        (a prune job), and its last garbage collection."""
        cfg = self.config()
        name = cfg.target(target or None).name
        summaries = {j["name"]: j for j in jobs_state.job_summaries(cfg)}
        upcoming = []
        for job_name, job in cfg.jobs.items():
            applies = job.type == "prune" and job.target in ("", name)
            when = summaries[job_name]["next"] if applies else None
            if when:
                upcoming.append((datetime.fromisoformat(when), job_name, when))
        first = min(upcoming, default=None)
        return {"lock_days": self.lock_days(name),
                "next_retention": {"time": first[2], "job": first[1]} if first else None,
                "last_gc": garbage.last_collections(cfg.scheduler.directory).get(name)}

    def protect(self, target: str | None, names: list[str], protected: bool = True) -> list[str]:
        """Protect backups from deletion, or allow it again; the names changed. Like
        ``antigrafa protect``: no run lock (a marker file in the backup)."""
        if not names:
            raise ConfigError("choose the backups to protect" if protected else "choose the backups to unprotect")
        repo = open_repository(self.config(), target or None)
        found = []
        for name in names:  # all checked first: nothing changed if one is unknown
            try:
                found.append(repo.find_backup(name))
            except (BackupNotFound, ValueError) as exc:
                raise ConfigError(str(exc)) from None
        changed = [name for name in dict.fromkeys(found) if repo.protect(name, protected)]
        for name in changed:
            log.info("%s: backup %s %s", repo.cfg.name, name, "protected" if protected else "no longer protected")
        return changed

    def delete(self, target: str | None, names: list[str], user: str = "", dry_run: bool = False,
               free: bool = False) -> dict:
        """Delete backups named (their name or UUID). ``dry_run``: what would be deleted and
        what it changes for the next backups, nothing done and no lock. Otherwise once
        nothing else runs, chosen again then: at once when nothing runs (the result
        returned), else in the background, waiting for its turn (``{"run": id}``). ``free``:
        then remove the chunks no other backup uses; it reads every backup left, so it always
        runs in the background, followed like a backup: ``{"run": id}``."""
        if not names:
            raise ConfigError("choose the backups to delete")
        cfg = self.config()
        if dry_run:
            repo = open_repository(cfg, target or None)
            selection = cleanup.select_backups(cleanup.list_backups(repo), names)
            return {"target": repo.cfg.name, "backups": [b.path for b in selection.chosen],
                    "size": sum(b.size for b in selection.chosen), "warnings": selection.warnings}
        if not free:
            lock = self._lock_for(cfg, "deletion")
            if self._try_lock(lock, cfg, {"by": "web", "what": "deletion", "user": user, "job": ""}):
                try:
                    repo = open_repository(cfg, target or None)
                    repo.claim(machine_id(cfg))  # the paths stay the same if the folder moves
                    selection = cleanup.select_backups(cleanup.list_backups(repo), names)
                    result = cleanup.delete_backups(repo, selection.chosen, by="the web page", user=user)
                finally:
                    lock.release()
                return {"target": repo.cfg.name, "deleted": [b.path for b in result.deleted],
                        "failed": [{"path": b.path, "error": error} for b, error in result.failed],
                        "warnings": selection.warnings}
        return {"run": self._start_delete(cfg, target, names, user, free).id}

    def _start_delete(self, cfg: Config, target: str | None, names: list[str], user: str, free: bool) -> Run:
        target = cfg.target(target or None).name
        # Said at once (a backup unknown or protected); chosen again when its turn comes
        cleanup.select_backups(cleanup.list_backups(open_repository(cfg, target)), names)

        def work(run: Run, cfg: Config) -> None:
            repo = open_repository(cfg, target)
            repo.claim(machine_id(cfg))  # the paths stay the same if the folder moves
            selection = cleanup.select_backups(cleanup.list_backups(repo), names)
            for warning in selection.warnings:
                log.warning("%s", warning)
            if free:
                deleted, freed = garbage.delete_and_free(repo, selection.chosen, by="the web page", user=run.user,
                                                         cancel=run.cancel, progress=run.progress)
            else:
                deleted, freed = cleanup.delete_backups(repo, selection.chosen, by="the web page",
                                                        user=run.user), None
            errors = [f"{len(deleted.failed)} backup(s) not deleted"] if deleted.failed else []
            if freed is not None and (freed.error or freed.failed):
                errors.append(freed.error or f"{freed.failed} chunk(s) not removed")
            error = "; ".join(errors)
            state = "cancelled" if run.cancel.is_set() else "failed" if error else "ok"
            run.outcome = {"kind": "delete", "started": run.started.isoformat(), "finished": _now().isoformat(),
                           "state": state, "by": "web", "user": run.user, "deleted": len(deleted.deleted),
                           "failed": len(deleted.failed), "removed": freed.removed if freed else 0,
                           "removed_bytes": freed.removed_bytes if freed else 0, "error": error}
            run.report = [f"{len(deleted.deleted)} backup(s) deleted"
                          + (f", {len(deleted.failed)} failed" if deleted.failed else "")]
            run.report += [f"{b.path}: not deleted: {why}" for b, why in deleted.failed]
            if freed is not None:
                run.report.append(garbage.free_line(freed))

        return self._start_on_target("delete", user, target, work)

    def snapshots(self, source: str | None) -> dict:
        """The Antigrafa snapshots on the nodes of a source, this server's and the others',
        and what could not be looked at."""
        cfg = self.config()
        platform = open_platform(cfg, source or None)
        entries, problems = snapshots.survey(cfg, platform)
        return {"source": platform.name, "server": server_id(machine_id(cfg)),
                "snapshots": [snapshot_dict(e) for e in entries], "problems": problems}

    def delete_snapshots(self, source: str | None, keys: list[list[str]] | None = None, every: bool = False,
                         user: str = "") -> Run:
        """Delete snapshots of this server on the nodes of ``source``: those named, or
        ``every`` one (before the server is retired). In the background once nothing else
        runs, looked at again then; another server's are never deleted."""
        cfg = self.config()
        name = cfg.source(source or None).name
        if bool(keys) == every:
            raise ConfigError("choose the snapshots to delete")
        scope = snapshots.Scope(keys=frozenset((host, path, uid) for host, path, uid in keys or ()), every=every)

        def work(run: Run, cfg: Config) -> None:
            done = snapshots.remove(cfg, open_platform(cfg, name), scope, cancel=run.cancel)
            run.report = [f"{len(done.deleted)} snapshot(s) deleted"
                          + (f", {len(done.failed)} failed" if done.failed else "")
                          + (f", {done.changed} already gone or replaced" if done.changed else "")]
            run.report += [f"{e.snapshot.host}: {e.snapshot.path}: not deleted: {why}" for e, why in done.failed]
            if every:
                run.report += snapshots.retired_lines(name, done)
                error = "" if done.complete else "cleanup not complete: see the report"
            else:
                run.report += [f"not deleted: {line}" for line in done.kept]
                stay = len(done.failed) + len(done.kept)
                error = f"{stay} snapshot(s) not deleted" if stay else ""
            state = "cancelled" if done.cancelled else "failed" if error else "ok"
            run.outcome = {"kind": "snapshots", "started": run.started.isoformat(), "finished": _now().isoformat(),
                           "state": state, "by": "web", "user": run.user, "deleted": len(done.deleted),
                           "failed": len(done.failed), "error": "" if done.cancelled else error}

        return self._start_maintenance_run("snapshots", user, name, f"the nodes of {name}", work)

    def restore_locations(self, source: str | None, kind: str) -> list[dict]:
        """The nodes of a source and, for each, the storages a guest of ``kind`` can go to."""
        if kind not in ("vm", "ct"):
            raise ConfigError(f"unknown guest kind {kind!r}")
        return open_platform(self.config(), source or None).restore_locations(kind)

    def own_run(self, uid: str) -> Run | None:
        """A run of this server, by its id in runs/."""
        with self._lock:
            return next((r for r in self._runs if r.uid == uid), None)

    def run(self, run_id: int) -> Run | ExternalRun | None:
        with self._lock:
            run = next((r for r in self._runs if r.id == run_id), None)
        if run is None:
            run = next((r for r in self._external_runs() if r.id == run_id), None)
        return run

    def _directory(self):
        try:
            return self.config().scheduler.directory
        except ConfigError:
            return None

    def _external_runs(self, directory=None) -> list[ExternalRun]:
        """The jobs run by the scheduler or ``antigrafa job run``, oldest first."""
        directory = directory if directory is not None else self._directory()
        if directory is None:
            return []
        now = _now()
        found = []
        for uid, data in liverun.read_runs(directory, self._external_cache):
            with self._lock:
                if uid not in self._external_ids:
                    self._external_ids[uid] = self._next_id
                    self._next_id += 1
                run_id = self._external_ids[uid]
            found.append(ExternalRun(run_id, uid, liverun.shown(data, now)))
        return found

    def status(self) -> dict:
        """The runs of this server and of the scheduler, newest first. "busy": something
        runs or waits, here or elsewhere; "external": the first run of another process (the
        scheduler, the command line), if any, with "run": its id in the list when it is a job."""
        with self._lock:
            own = list(self._runs)
        busy = any(r.active for r in own)
        directory = self._directory()
        mine = {r.uid for r in own}  # their file: this server shows them from memory
        others = [r for r in self._external_runs(directory) if r.uid not in mine] if directory is not None else []
        runs = sorted(own + others, key=_started, reverse=True)[:HISTORY]
        external = None
        if directory is not None:
            try:
                holders = RunLock(directory).holders()
            except OSError:
                holders = []
            holder = next((h for h in holders if h.get("uid") not in mine), None)
            if holder is not None:
                external = {**holder, "label": describe(holder)}
                running = next((r for r in others if r.active and r.data.get("job") == holder.get("job")), None)
                if running is not None:
                    external["run"] = running.id
        return {"busy": busy or external is not None, "runs": [r.summary() for r in runs], "external": external,
                "queue": self.queue()}

    # ----------------------------------------------------------------- queue

    def queue(self) -> list[dict]:
        """The runs that wait for their turn, first to start first, wherever they were
        started (this page, the scheduler, the command line): what each is, and its run on
        this page when it has one."""
        directory = self._directory()
        if directory is None:
            return []
        try:
            entries = RunQueue(directory).entries()
        except OSError as exc:
            log.warning("cannot read the queue in %s: %s", directory, exc)
            return []
        with self._lock:
            own = {r.uid: r.id for r in self._runs}
        return [{
            "id": e["id"],
            "position": i + 1,
            "label": describe(e),
            "what": e.get("what", ""),
            "job": e.get("job", ""),
            "by": e.get("by", ""),
            "user": e.get("user", ""),
            "since": e.get("since"),
            "run": own.get(e.get("uid")),  # None: not a run of this page (yet)
            "cancelled": bool(e.get("cancelled")),
        } for i, e in enumerate(entries)]

    def move_queued(self, entry_id: str, offset: int, user: str = "") -> bool:
        """Move a waiting run up (-1) or down (+1) one place; False when it no longer waits or
        is already at that end."""
        if offset not in (-1, 1):
            raise ConfigError("a run moves one place up or down")
        directory = self._directory()
        if directory is None:
            return False
        try:
            moved = RunQueue(directory).move(entry_id, offset)
        except OSError as exc:
            raise ConfigError(f"cannot change the queue in {directory}: {exc}") from None
        if moved:
            log.info("queue: run %s moved %s by %s", entry_id, "up" if offset < 0 else "down", user or "?")
        return moved

    def cancel_queued(self, entry_id: str, user: str = "") -> bool:
        """Cancel a run before it starts, wherever it was started: a run of this page as its
        cancel button does; a job of the scheduler or a command, in its process, which
        stops waiting within a second. False when it no longer waits."""
        directory = self._directory()
        if directory is None:
            return False
        entry = next((e for e in RunQueue(directory).entries() if e["id"] == entry_id), None)
        if entry is None:
            return False
        with self._lock:
            run = next((r for r in self._runs if entry.get("uid") and r.uid == entry.get("uid")), None)
        if run is not None:
            return self.cancel(run.id, user)
        try:
            cancelled = RunQueue(directory).cancel(entry_id, by=user)
        except OSError as exc:
            raise ConfigError(f"cannot change the queue in {directory}: {exc}") from None
        if cancelled is not None:
            log.warning("queue: %s cancelled before it started by %s", describe(cancelled), user or "?")
        return cancelled is not None

    # ----------------------------------------------------------------- overview

    def running(self) -> list[dict]:
        """Every run going on now or waiting for its turn, whatever its kind (backup,
        restore...) and wherever it runs (here or the scheduler), newest first, each with its
        overall progress."""
        found = []
        for summary in self.status()["runs"]:
            if summary["state"] not in ACTIVE:
                continue
            run = self.run(summary["id"])
            progress = run.details().get("progress") if run is not None else None
            found.append({**summary, "progress": progress})
        return found

    def overview(self, measure: bool = False) -> dict:
        """This machine, the backups of the runs listed, the hosts of each source, and the
        disks: the system disk and those of the destinations, with the space Antigrafa takes
        (``measure``: measured again now, unless a run is going on)."""
        cfg = self.config()
        return {
            "machine": machine_info(),
            "backups": self._backup_counts(),
            "sources": [self._source_hosts(cfg, name) for name in sorted(cfg.sources)],
            "disks": self._disks(cfg, measure),
        }

    def _backup_counts(self) -> dict:
        """Over the backups listed on the page (the last runs, kept across restarts)."""
        runs = [r for r in self.status()["runs"] if r["kind"] == "backup" and r["state"] not in ACTIVE]

        def last(state: str) -> str | None:
            return max((r["finished"] or r["started"] for r in runs if r["state"] == state), default=None)

        return {
            "runs": len(runs),
            "runs_ok": sum(1 for r in runs if r["state"] == "ok"),
            "runs_failed": sum(1 for r in runs if r["state"] == "failed"),
            "guests_ok": sum(r["guests_ok"] for r in runs),
            "guests_failed": sum(r["guests_failed"] for r in runs),
            "last_ok": last("ok"),
            "last_failed": last("failed"),
        }

    def _source_hosts(self, cfg: Config, name: str) -> dict:
        try:
            hosts, error = open_platform(cfg, name).hosts(), ""
        except (ConfigError, PlatformError, OSError) as exc:
            hosts, error = [], str(exc)
        return {"name": name, "type": getattr(cfg.sources[name], "type", ""), "hosts": hosts, "error": error}

    def _disks(self, cfg: Config, measure: bool = False) -> list[dict]:
        """One entry per filesystem: the system disk first, then those of the destinations.
        Destinations on one filesystem share its entry; one that cannot be reached has
        its own, with the error."""
        self._sizes.keep_in(cfg.scheduler.directory / SIZES_FILE)
        busy = any(run["state"] in ACTIVE for run in self.status()["runs"])
        root = root_path()
        system = {"name": "System disk", "path": root, "system": True, "targets": [], **disk_usage(root)}
        disks = {system["device"]: system}
        unreachable = []
        for name in sorted(cfg.targets):
            target = cfg.targets[name]
            entry = {"name": name, "path": target.path, "kind": target.kind}
            try:
                usage = self._target_usage(target)
            except OSError as exc:
                unreachable.append({"name": name, "path": target.path, "system": False, "targets": [entry],
                                    "error": str(exc)})
                continue
            entry.update(self._sizes.get(target.path, busy, measure))
            # As Proxmox Backup Server counts it: the backups stored whole, over the space they
            # take (compression included). None: no backup, or not measured yet
            whole = entry.get("backed_up")
            entry["deduplication"] = whole / entry["bytes"] if whole and entry["bytes"] else None
            disk = disks.setdefault(usage["device"], {"name": name, "path": target.path, "system": False,
                                                      "targets": [], **usage})
            disk["targets"].append(entry)
        for disk in disks.values():
            sizes = [t["bytes"] for t in disk["targets"]]
            measured = all(b is not None for b in sizes)
            disk["antigrafa"] = sum(sizes) if measured else None
            disk["measuring"] = any(t["measuring"] for t in disk["targets"])
            disk["error"] = ""
            del disk["device"]
        return list(disks.values()) + unreachable

    @staticmethod
    def _target_usage(target) -> dict:
        """Space of the filesystem of a destination; OSError when it cannot be reached."""
        if not os.path.isdir(target.path):
            raise OSError(f"{target.path} does not exist")
        if target.kind == "nfs":
            try:
                fstype = mount_fstype(target.path)
            except OSError:
                fstype = None
            if not fstype or not fstype.startswith("nfs"):
                raise OSError(f"{target.path} is not on an NFS mount")
        return disk_usage(target.path)

    def jobs(self) -> dict:
        """The [job.<name>] sections: what, when, next and last run; and the scheduler's state."""
        cfg = self.config()
        return {
            "scheduler": jobs_state.scheduler_status(cfg.scheduler.directory),
            "jobs": jobs_state.job_summaries(cfg),
        }

    def start_job(self, name: str, user: str = "") -> Run:
        """Run a job now, from the page: followed here like any backup."""
        job = self.config().jobs.get(name)
        if job is None:
            raise ConfigError(f"unknown job {name}")
        with self._lock:
            again = next((r for r in self._runs if r.job == name and r.state in ACTIVE), None)
            mine = {r.uid for r in self._runs}
        if again is None:  # or run by the scheduler (or antigrafa job run)
            again = next((r for r in self._external_runs() if r.uid not in mine and r.state in ACTIVE
                          and r.data.get("job") == name), None)
        if again is not None:
            raise Busy(f"job {name} is already {again.state} (#{again.id}): it runs once at a time")
        if job.type in ("prune", "gc"):
            return self._start_maintenance(job, user)
        return self.start(source=job.source or None, target=job.target or None, guests=job.guests, every=job.all,
                          exclude=job.exclude, user=user, job=name)

    # ----------------------------------------------------------------- control

    def _start_maintenance(self, job, user: str) -> Run:
        """A prune or gc job: on the target only, in the background, followed like a backup."""
        execute = jobs_state.execute_prune if job.type == "prune" else jobs_state.execute_gc

        def work(run: Run, cfg: Config) -> None:
            more = {"progress": run.progress} if job.type == "gc" else {}  # a prune: its log says where it is
            # It records the job's start and result itself, as for the scheduler
            run.outcome, run.report = execute(cfg, job, by="web", user=run.user, cancel=run.cancel, **more)

        return self._start_on_target(job.type, user, job.target, work, job=job.name)

    def start_gc(self, target: str | None, user: str = "", dry_run: bool = False) -> Run:
        """The garbage collection of one target now, without a gc job: followed like a backup.
        ``dry_run``: only counts what it would remove (under the run lock all the same: the
        count is the one a collection started now would find)."""
        if not target:
            raise ConfigError("choose the destination")

        def work(run: Run, cfg: Config) -> None:
            started = run.started
            results = garbage.collect_targets(cfg, [target], dry_run=dry_run, cancel=run.cancel,
                                              progress=run.progress)
            done = garbage.summary(results)
            error = done.pop("error")
            state = "cancelled" if run.cancel.is_set() else "failed" if error else "ok"
            run.outcome = {"kind": "gc", "started": started.isoformat(), "finished": _now().isoformat(),
                           "state": state, "by": "web", "user": run.user, **done, "error": error,
                           "dry_run": dry_run}
            run.report = []
            for result in results:
                lines = garbage.report_lines(result, dry_run=dry_run)
                run.report.append(lines[0])
                run.report += [f"unfinished backup {'to remove' if dry_run else 'removed'}: {name}"
                               for name in result.unfinished]
                run.report += lines[1:]

        return self._start_on_target("gc", user, target, work,
                                     message="Dry run: it only counts what it would remove; nothing is removed."
                                     if dry_run else "")

    def retention_preview(self, target: str | None) -> dict:
        """What the retention of the backup jobs would delete and keep now on ``target``
        (every enabled backup job with one, as ``antigrafa prune``): per guest, each backup
        kept with why, each deleted. No lock: nothing is done."""
        if not target:
            raise ConfigError("choose the destination")
        cfg = self.config()
        scope = prune.jobs_in_scope(cfg)
        targets = prune.targets_of(cfg, scope, target)
        outcomes = prune.prune(cfg, scope, targets, by="the web page", dry_run=True)
        guests = [g for o in outcomes for g in o.guests]
        remove = [b for g in guests for b in g.remove]
        return {
            "target": cfg.target(target).name,
            "jobs": [j.name for j in scope if prune.job_target(cfg, j) == target],
            "guests": [{"label": g.label, "jobs": g.jobs,
                        "keep": [{"path": b.path, "time": b.time.isoformat(), "why": why} for b, why in g.keep],
                        "remove": [{"path": b.path, "time": b.time.isoformat(), "size": b.size} for b in g.remove]}
                       for g in guests],
            "delete": len(remove),
            "size": sum(b.size for b in remove),
            "kept": sum(len(g.keep) for g in guests),
            "error": "; ".join(o.error for o in outcomes if o.error),
        }

    def start_prune(self, target: str | None, backups: list[str], user: str = "") -> Run:
        """Apply the retention on ``target`` now, followed like a backup: planned again under
        the run lock, it deletes only ``backups`` (those of the preview the user confirmed);
        one due since the preview is kept until the next time."""
        if not target:
            raise ConfigError("choose the destination")
        if not backups:
            raise ConfigError("the preview deletes nothing: nothing to apply")
        only = set(backups)

        def work(run: Run, cfg: Config) -> None:
            scope = prune.jobs_in_scope(cfg)
            outcomes = prune.prune(cfg, scope, prune.targets_of(cfg, scope, target), by="the web page",
                                   user=run.user, cancel=run.cancel, only=only)
            done = prune.summary(outcomes)
            error = done.pop("error")
            state = "cancelled" if run.cancel.is_set() else "failed" if error else "ok"
            run.outcome = {"kind": "prune", "started": run.started.isoformat(), "finished": _now().isoformat(),
                           "state": state, "by": "web", "user": run.user, **done, "error": error}
            run.report = prune.report_lines(outcomes)
            later = sum(1 for o in outcomes for g in o.guests for _, why in g.keep if why == prune.NOT_PREVIEWED)
            if later:
                run.report.append(f"{later} backup(s) due since the preview kept: deleted next time")

        return self._start_on_target("prune", user, target, work)

    def _start_on_target(self, kind: str, user: str, target: str, work: Callable[[Run, Config], None], *,
                         job: str = "", message: str = "") -> Run:
        """A deletion, a prune or a garbage collection, on ``target`` or on every target: in
        the background once nothing else runs, followed like a backup. ``work(run, cfg)``
        sets ``run.outcome`` (its ``state`` is the run's) and ``run.report``."""
        cfg = self.config()
        if target:
            target = cfg.target(target).name  # an unknown target: said at once
        return self._start_maintenance_run(kind, user, "", target or "every target", work, job=job, message=message)

    def _start_maintenance_run(self, kind: str, user: str, source: str, where: str,
                               work: Callable[[Run, Config], None], *, job: str = "", message: str = "") -> Run:
        """``where``: what it works on, as the page says it ("on <where>")."""
        cfg = self.config()
        with self._lock:
            run = Run(self._next_id, user, source, where, [], kind=kind, job=job, message=message)
            run.progress = Progress(label=kind, unit="items", enabled=False)  # backups read, chunks...
            self._next_id += 1
        self._launch(run, cfg, kind, lambda run: self._execute_maintenance(run, cfg, work))
        log.info("%s %d started by %s: %son %s%s", kind, run.id, user, f"job {job} " if job else "", run.target,
                 f" ({message})" if message else "")
        return run

    def _execute_maintenance(self, run: Run, cfg: Config, work: Callable[[Run, Config], None]) -> None:
        try:
            work(run, cfg)
            run.error = (run.outcome or {}).get("error") or ""
        except BaseException as exc:  # what fails in a target is in its result: this is the rest
            log.error("%s %d failed: %s", run.kind, run.id, exc or type(exc).__name__)
            run.error = str(exc) or type(exc).__name__
        finally:
            self._finish(run, None, 0)

    def start(
        self,
        *,
        source: str | None,
        target: str | None,
        guests: list[str] | None = None,
        every: bool = False,
        exclude: list[str] | None = None,
        user: str = "",
        job: str = "",
    ) -> Run:
        """Check everything, then start the backup in the background (raises on error): at
        once if a run slot is free, else when one is."""
        cfg = self.config()
        platform = open_platform(cfg, source or None)
        repo = open_repository(cfg, target or None)  # this machine's folder: claimed when its turn comes
        selected = select_guests(platform.guests(), guests, every, exclude)
        if not selected:
            raise ConfigError("no guest to back up")
        platform.check_access(selected)  # every right, before the first snapshot
        with self._lock:
            run = Run(self._next_id, user, platform.name, repo.cfg.name, selected, job=job)
            self._next_id += 1
        runner = self._runner_class(
            cfg.tuning, platform, repo, progress=run.progress, cancel=run.cancel, on_result=run.results.append,
            locks=locks_dir(cfg.scheduler.directory),
        )

        def prepare() -> None:  # its turn has come
            repo.claim(machine_id(cfg))
            if job:
                jobs_state.record_start(cfg.scheduler.directory, job, _now())

        self._launch(run, cfg, "backup", lambda run: self._execute(run, runner, prepare))
        log.info("backup %d started by %s: %d guest(s) of %s to %s%s", run.id, user, len(selected), run.source,
                 run.target, f" (job {job})" if job else "")
        return run

    # ----------------------------------------------------------------- turns

    @staticmethod
    def _lock_for(cfg: Config, what: str) -> RunLock:
        """The run slots a run of kind ``what`` takes (see ``antigrafa.runlock``)."""
        return for_run(cfg.scheduler.directory, what, cfg.tuning.max_parallel_jobs)

    @staticmethod
    def _try_lock(lock: RunLock, cfg: Config, info: dict) -> bool:
        """The lock now, if no run waits in the queue and the slots are free."""
        try:
            return lock.try_first(info)
        except OSError as exc:
            raise ConfigError(f"cannot take the run lock in {cfg.scheduler.directory} ([scheduler] data_dir): "
                              f"{exc}") from None

    @staticmethod
    def _waits_for(lock: RunLock, place: Place | None = None) -> str:
        """What a run that cannot start waits for, as the page says it: the runs before it
        in the queue, else what runs."""
        if place is not None and place.ahead:
            n = len(place.ahead)
            return f"in the queue, {n} run{'s' if n > 1 else ''} before it (next: {describe(place.ahead[0])})"
        try:
            running = [describe(h) for h in lock.holders()]
        except OSError:
            running = []
        if lock.exclusive:
            return "until nothing else runs" + (f": {', '.join(running)}" if running else "")
        return (f"for a free run slot ({lock.slots} at once, [tuning] max_parallel_jobs)"
                + (f": {', '.join(running)}" if running else ""))

    def _launch(self, run: Run, cfg: Config, what: str, body: Callable[[Run], None]) -> None:
        """Start ``run`` in its thread: at once if the queue is empty and a slot is free, else
        it waits for its turn at the end of the queue shared with the scheduler and the
        command line ("waiting", cancellable, moved up or down from the page). ``body(run)``
        then runs it and ends it (``_finish``)."""
        lock = self._lock_for(cfg, what)
        info = {"by": "web", "what": what, "user": run.user, "job": run.job, "run": run.id, "uid": run.uid}
        with self._turn_lock:  # two runs started at the same moment: one after the other
            try:
                ticket = lock.enqueue(info)
                place = lock.try_turn(ticket, info)
            except OSError as exc:
                raise ConfigError(f"cannot take the run lock in {cfg.scheduler.directory} ([scheduler] data_dir): "
                                  f"{exc}") from None
            if place is None:
                run.lock = lock
            else:
                run.ticket = ticket
                run.state = "waiting"
                run.waiting = self._waits_for(lock, place)
        thread = threading.Thread(target=self._in_turn, args=(run, cfg, lock, info, body),
                                  name=f"{run.kind}-{run.id}", daemon=True)
        try:
            with self._lock:
                self._runs.appendleft(run)
                self._threads[run.id] = thread
                self._external_ids[run.uid] = run.id
            self._save(run, new=True)
            thread.start()
        except BaseException:
            lock.release()
            if run.ticket is not None:
                RunQueue(lock.directory).leave(run.ticket)
                run.ticket = None
            with self._lock:
                self._threads.pop(run.id, None)
            raise

    def _in_turn(self, run: Run, cfg: Config, lock: RunLock, info: dict, body: Callable[[Run], None]) -> None:
        logscope.current.set(run.uid)  # its log lines, and those of the threads it starts
        events = logging.getLogger("antigrafa.jobs")  # not antigrafa.web: shown in the run's log
        if run.lock is None:
            events.info("%s #%d waits %s", KIND_LABELS.get(run.kind, run.kind), run.id, run.waiting)
            turns = turns_for(lock.directory)
            ticket = run.ticket
            try:
                while True:
                    if run.cancel.is_set():
                        self._end_unstarted(run, "cancelled")
                        return
                    seen = turns.wakes()
                    try:
                        place = lock.try_turn(ticket, info)
                    except RunCancelled as exc:  # from the queue, by another server's page
                        run.cancelled_by = exc.by
                        self._end_unstarted(run, "cancelled")
                        return
                    except OSError as exc:
                        run.error = (f"cannot take the run lock in {cfg.scheduler.directory} ([scheduler] "
                                     f"data_dir): {exc}")
                        self._end_unstarted(run, "failed")
                        return
                    if place is None:
                        if run.cancel.is_set():  # cancelled while it took its turn
                            lock.release()
                            self._end_unstarted(run, "cancelled")
                            return
                        break
                    run.waiting = self._waits_for(lock, place)
                    # Woken when a slot is freed here, the queue changes here, or it is
                    # cancelled; else looks again (a slot freed or an order changed elsewhere)
                    turns.wait(seen, min(LOCK_POLL, QUEUE_POLL))
            finally:
                if ticket.fd is not None:
                    RunQueue(lock.directory).leave(ticket)
                run.ticket = None
            run.lock = lock
            with self._lock:
                if run.state == "waiting":
                    run.state = "running"
            run.waiting = ""
            events.info("%s #%d: its turn has come, it starts", KIND_LABELS.get(run.kind, run.kind), run.id)
        body(run)

    def _end_unstarted(self, run: Run, state: str) -> None:
        """A run that never got its turn: cancelled while it waited, or it could not wait."""
        run.finished = _now()
        run.waiting = ""
        self._save(run, state=state)
        with self._lock:
            self._threads.pop(run.id, None)
        run.state = state
        log.info("%s %d ended before it started: %s", run.kind, run.id, state)

    def _save(self, run: Run, *, new: bool = False, state: str = "") -> None:
        """Write the run to runs/, so that it stays listed after a restart. ``state``: its
        final state, before ``run.state`` says it. Never stops the run."""
        directory = self._directory()
        if directory is None:
            return
        data = run.details(state=state)
        now = _now().isoformat()
        try:
            folder = directory / liverun.RUNS_DIR
            if new:
                folder.mkdir(parents=True, exist_ok=True)
                liverun.prune(directory, keep=HISTORY - 1)
            write_json(folder / f"{run.uid}.json", {**data, "pid": os.getpid(), "heartbeat": now})
        except OSError as exc:
            log.warning("%s %d: cannot write it to %s (not listed after a restart): %s", run.kind, run.id,
                        directory / liverun.RUNS_DIR, exc)

    def start_restore(
        self,
        *,
        target: str | None,
        backup: str,
        guest_id: str = "",
        host: str = "",
        storage: str = "",
        mode: str = "new",
        stop: str = "",
        start: bool = False,
        user: str = "",
    ) -> Run:
        """Check the request and the backup, then restore it in the background (raises on
        error): at once if a run slot is free, else when one is.

        ``mode``: "new" (the id must be free), "overwrite" or "disk-only"; ``guest_id``:
        "" for the original id. The platform checks the rest (id, storages) when it starts.
        """
        if mode not in RESTORE_MODES:
            raise ConfigError(f"unknown restore mode {mode!r}")
        if stop not in STOP_MODES:
            raise ConfigError(f"unknown stop mode {stop!r}")
        if stop and mode != "overwrite":
            raise ConfigError("stopping the guest first only applies when replacing it")
        if start and mode == "disk-only":
            raise ConfigError("disk-only does not change the guest: nothing to start")
        if guest_id and not guest_id.isdigit():
            raise ConfigError(f"{guest_id!r} is not a guest id")
        cfg = self.config()
        repo = open_repository(cfg, target or None)
        try:
            repo.resolve(backup)  # never outside the target
            backup = repo.find_backup(backup)  # its name or its UUID
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
        except BackupNotFound:
            raise ConfigError(f"no backup {backup} in target {repo.cfg.name}") from None
        backup_dir = repo.backup_dir(backup)
        try:
            manifest = backup_manifest(backup_dir)
        except ManifestUnreadable as exc:
            raise ConfigError(f"{backup}: {exc}") from None
        platform = open_platform(cfg, manifest.get("source") or None)
        original = manifest.get("guest") or {}
        request = RestoreRequest(
            guest_id=guest_id or str(original.get("id", "")), host=host, storage=storage,
            overwrite=mode == "overwrite", disk_only=mode == "disk-only", stop=stop, start=start,
        )
        guest = Guest(request.guest_id, str(original.get("kind", "")), str(original.get("name", "")),
                      host or str(original.get("host", "")))
        locks = locks_dir(cfg.scheduler.directory)  # a backup of the guest it replaces runs first
        with self._lock:
            run = Run(self._next_id, user, platform.name, repo.cfg.name, [guest], kind="restore",
                      backup=backup, request=request)
            run.progress = Progress(label="restore", enabled=False)
            self._next_id += 1
        self._launch(run, cfg, "restore", lambda run: self._execute_restore(run, platform, repo, locks))
        log.info("restore %d started by %s: %s from %s as %s (%s)", run.id, user, backup, run.target,
                 request.guest_id, mode)
        return run

    def _execute_restore(self, run: Run, platform, repo, locks: Path | None = None) -> None:
        start = time.monotonic()
        try:
            run.message = restore_guest(platform, repo, run.backup, run.request, run.progress, run.cancel,
                                        locks=locks)
        except BaseException as exc:  # shown on the page; the platform cleaned up what it created
            logging.getLogger("antigrafa.restore").error("restore %d failed: %s", run.id, exc or type(exc).__name__)
            run.error = str(exc) or type(exc).__name__
        finally:
            self._finish(run, None, time.monotonic() - start)

    def _execute(self, run: Run, runner, prepare: Callable[[], None]) -> None:
        start = time.monotonic()
        try:
            prepare()
            runner.run(run.guests)
        except Exception as exc:  # the engine itself failed: report it on the page
            logging.getLogger("antigrafa.jobs").exception("backup %d failed", run.id)
            run.error = str(exc) or type(exc).__name__
        finally:
            try:
                runner.close()
            finally:
                self._finish(run, runner, time.monotonic() - start)

    def _finish(self, run: Run, runner, elapsed: float) -> None:
        if run.kind == "backup":
            try:
                run.report = report_lines(run.results, run.started, elapsed)[1:]
                new_data = new_data_line(runner.controller.stats())
                if new_data:
                    run.report.append(new_data)
            except Exception as exc:  # pragma: no cover - a report problem never hides the end of the run
                run.report = [f"report unavailable: {exc}"]
        run.finished = _now()
        if run.kind == "restore":
            # Cancelled only if it stopped: a cancel that came too late leaves a finished restore
            state = "ok" if not run.error else "cancelled" if run.cancel.is_set() else "failed"
        elif run.kind in MAINTENANCE:
            state = (run.outcome or {}).get("state") or ("cancelled" if run.cancel.is_set() else "failed")
        else:
            state = backup_state(len(run.guests), run.results, run.error, run.cancel.is_set())
        if run.job and run.kind not in MAINTENANCE:  # before the run shows as ended: the job's result is there
            try:
                directory = self.config().scheduler.directory
            except ConfigError as exc:
                log.warning("job %s: its result is not recorded: %s", run.job, exc)
            else:
                result = jobs_state.job_result(run.started, state, len(run.guests), run.results, by="web",
                                               user=run.user, error=run.error)
                jobs_state.record_end(directory, run.job, result)
        self._save(run, state=state)  # before the next run may start
        with self._lock:
            self._threads.pop(run.id, None)
        if run.lock is not None:
            run.lock.release()
        run.lock = None
        run.state = state  # last: a run seen ended never keeps the next one from starting
        log.info("%s %d ended: %s", run.kind, run.id, run.state)

    def cancel(self, run_id: int, user: str = "") -> bool:
        """Ask a run of this server to stop: a backup (snapshots deleted, partial backups
        removed), a restore (what it created removed, the guest replaced unlocked), or a run
        still waiting for its turn (it never starts). A job of the scheduler: its process is
        asked, and stops it within a second."""
        with self._lock:
            run = next((r for r in self._runs if r.id == run_id), None)
            if run is not None:
                if run.state not in ("waiting", "running"):
                    return False
                run.state = "cancelling"
                run.cancelled_by = user
                run.cancel.set()
        if run is None:
            return self._cancel_external(run_id, user)
        wake_all()  # waiting: it ends now, and the next one may start
        with logscope.within(run.uid):  # in the run's own log
            logging.getLogger("antigrafa.jobs").warning("%s %d: cancel requested by %s", run.kind, run_id,
                                                        user or "?")
        return True

    def _cancel_external(self, run_id: int, user: str) -> bool:
        directory = self._directory()
        run = next((r for r in self._external_runs(directory) if r.id == run_id), None)
        if run is None or run.state != "running":
            return False
        try:
            liverun.request_cancel(directory, run.uid, user)
        except OSError as exc:
            raise ConfigError(f"cannot ask the scheduler to cancel job {run.data.get('job')}: {exc}") from None
        log.warning("job %s (run %d): cancel requested by %s", run.data.get("job"), run_id, user or "?")
        return True

    def shutdown(self, timeout: float | None = None) -> None:
        """Server stopping: cancel the runs of this server (running or waiting) and wait for
        their cleanup (snapshots)."""
        with self._lock:
            runs = [r for r in self._runs if r.state in ("waiting", "running")]
            threads = list(self._threads.values())
        for run in runs:
            self.cancel(run.id, "server shutdown")
        deadline = None if timeout is None else time.monotonic() + timeout
        for thread in threads:
            thread.join(None if deadline is None else max(0.0, deadline - time.monotonic()))
        self.close()
