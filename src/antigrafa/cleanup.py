"""Deleting backups: which ones, and their deletion under the run lock.

A backup deleted is its directory, never a chunk: chunks are shared by every backup of
the target, and only a garbage collection, which reads every backup left, may tell that
one is no longer used. A protected backup (``antigrafa protect``) is never deleted.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .config import ConfigError
from .runlock import RunLock, describe
from .targets import Repository, as_uuid, backup_parts, backup_time, backup_uuid

log = logging.getLogger(__name__)

KIND_LABELS = {"vm": "VM", "ct": "CT"}


class RunBusy(Exception):
    """Another backup, restore or deletion runs: nothing was done."""


@dataclass
class Backup:
    path: str  # source/kind/guest id/time, always with "/"
    source: str
    kind: str
    guest_id: str
    time: datetime  # UTC
    manifest: dict
    protected: bool = False
    uuid: str = ""
    unreadable: str = ""  # why its manifest cannot be read ("": it reads)

    @property
    def guest(self) -> tuple[str, str, str]:
        return self.source, self.kind, self.guest_id

    @property
    def label(self) -> str:
        if self.unreadable:
            return f"{KIND_LABELS.get(self.kind, self.kind)} {self.guest_id} ({self.unreadable})"
        name = (self.manifest.get("guest") or {}).get("name")
        return f"{KIND_LABELS.get(self.kind, self.kind)} {self.guest_id}" + (f" ({name})" if name else "")

    @property
    def size(self) -> int:
        return sum(d.get("size", 0) for d in self.manifest.get("disks", []))


def list_backups(repo: Repository) -> list[Backup]:
    """Every complete backup of the target, oldest first within each guest; one whose
    manifest cannot be read too, to be deleted (its ``unreadable`` says why)."""
    found = []
    for path, manifest, why in repo.scan_backups():
        path = path.replace("\\", "/")
        try:
            source, kind, guest_id, when = backup_parts(path)
        except ValueError as exc:  # not made by Antigrafa: never chosen, never deleted
            log.warning("%s: %s skipped: %s", repo.cfg.name, path, exc)
            continue
        found.append(Backup(path, source, kind, guest_id, backup_time(when), manifest,
                            repo.is_protected(repo.root / path), backup_uuid(path, manifest), why))
    return found


def parse_before(text: str) -> datetime:
    """``YYYY-MM-DD`` or ``YYYY-MM-DDTHH:MM``, local time unless a zone is given."""
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise ConfigError(f"--before {text}: use YYYY-MM-DD or YYYY-MM-DDTHH:MM") from None
    return moment.astimezone(timezone.utc)  # a naive time is taken as local time


@dataclass
class Selection:
    chosen: list[Backup] = field(default_factory=list)
    protected: list[Backup] = field(default_factory=list)  # matched, but kept
    warnings: list[str] = field(default_factory=list)


def select_backups(
    backups: list[Backup],
    paths: Iterable[str] = (),
    guests: Iterable[str] = (),
    source: str | None = None,
    before: datetime | None = None,
) -> Selection:
    """The backups to delete: the ``paths`` named (a name or a UUID), or those of ``guests`` (from ``source``,
    taken before ``before``). A protected backup named is refused; one matched by its guest
    is kept and reported."""
    paths, guests = list(paths), set(guests)
    if bool(paths) == bool(guests):
        raise ConfigError("name the backups to delete, or use --guest (not both)")
    if paths and (source or before):
        raise ConfigError("--source and --before only apply with --guest")
    by_path = {b.path: b for b in backups}
    by_uuid = {b.uuid: b for b in backups}
    selection = Selection()
    if paths:
        for name in paths:
            wanted = as_uuid(name)
            if wanted is not None:
                backup = by_uuid.get(wanted)
            else:
                try:
                    backup = by_path.get("/".join(backup_parts(name)))
                except ValueError as exc:
                    raise ConfigError(f"{exc}; or give its UUID") from None
            if backup is None:
                raise ConfigError(f"no backup {name} (see 'antigrafa list')")
            if backup in selection.chosen:  # named twice
                continue
            if backup.protected:
                raise ConfigError(f"{backup.path} is protected: antigrafa unprotect {backup.path} to delete it")
            selection.chosen.append(backup)
    else:
        for b in backups:
            if b.guest_id in guests and (source is None or b.source == source) and (before is None or b.time < before):
                (selection.protected if b.protected else selection.chosen).append(b)
        missing = guests - {b.guest_id for b in backups if source is None or b.source == source}
        if missing:
            raise ConfigError(f"no backup of guest(s) {', '.join(sorted(missing))}"
                              + (f" from {source}" if source else ""))
    selection.warnings = latest_warnings(backups, selection.chosen)
    return selection


def latest_warnings(backups: list[Backup], chosen: list[Backup]) -> list[str]:
    """What deleting ``chosen`` changes for the next backup of each guest."""
    gone = {b.path for b in chosen}
    out = []
    for guest in dict.fromkeys(b.guest for b in chosen):
        mine = sorted((b for b in backups if b.guest == guest), key=lambda b: b.time)
        left = [b for b in mine if b.path not in gone]
        label = f"{mine[-1].label} from {guest[0]}"
        if not left:
            out.append(f"{label}: no backup left; its next backup reads and sends everything")
        elif mine[-1].path in gone:
            out.append(f"{label}: its latest backup deleted; the next one starts from {left[-1].path}"
                       " (a container or an incremental disk is read whole once)")
    return out


@contextmanager
def run_lock(directory: Path, info: dict) -> Iterator[RunLock]:
    """The run lock, at once or never: RunBusy when a backup, restore or deletion runs."""
    lock = RunLock(directory)
    try:
        got = lock.try_acquire(info)
    except OSError as exc:
        raise ConfigError(f"cannot take the run lock in {directory}: {exc}") from None
    if not got:
        raise RunBusy(f"{describe(lock.holder())} is running: try again once it ends")
    try:
        yield lock
    finally:
        lock.release()


@dataclass
class DeleteResult:
    deleted: list[Backup] = field(default_factory=list)
    failed: list[tuple[Backup, str]] = field(default_factory=list)


def delete_backups(repo: Repository, chosen: list[Backup], by: str, user: str = "",
                   cancel: threading.Event | None = None) -> DeleteResult:
    """Delete ``chosen`` (the caller holds the run lock); each failure is logged, the
    others still deleted. ``cancel`` set: the next ones are not deleted."""
    result = DeleteResult()
    left = repo.empty_trash()
    if left:
        log.info("%s: %d backup(s) of an interrupted deletion removed", repo.cfg.name, left)
    who = f"{by}{f', {user}' if user else ''}"
    for backup in chosen:
        if cancel is not None and cancel.is_set():
            log.warning("%s: deletion cancelled, %d backup(s) not deleted", repo.cfg.name,
                        len(chosen) - len(result.deleted) - len(result.failed))
            break
        try:
            repo.delete_backup(backup.path)
        except Exception as exc:  # the others are still deleted
            error = str(exc) or type(exc).__name__
            log.error("%s: %s not deleted: %s", repo.cfg.name, backup.path, error)
            result.failed.append((backup, error))
            continue
        log.info("%s: backup %s deleted (%s, by %s)", repo.cfg.name, backup.path, backup.label, who)
        result.deleted.append(backup)
    return result

