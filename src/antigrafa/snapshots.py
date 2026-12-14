"""The snapshots Antigrafa left on the sources (``antigrafa snapshots``, the Snapshots page).

One per incremental disk is expected: the base of the guest's next backup. Any other
only takes space, more and more: the snapshot of a run that was killed, or of a guest no
longer backed up. Each is told apart by the last backup of its guest in every target.

Only this server's are ever deleted: those with its id in their name (``snapnames``), and
those its own backups name with their storage's own id (the older names have no id).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .config import Config, ConfigError
from .index import read_manifest
from .operations import machine_id, open_repository
from .platforms.base import Platform, StorageSnapshot
from .snapnames import SNAP_PREFIX, parse, server_id

log = logging.getLogger(__name__)

BASE = "base"
LEFTOVER = "leftover"
PLATFORM = "platform"
ELSEWHERE = "elsewhere"
UNKNOWN = "unknown"
OTHER_SERVER = "other-server"
NO_OWNER = "no-owner"
NOT_OURS = (OTHER_SERVER, NO_OWNER)

MEANING = {
    BASE: "base of the next backup",
    LEFTOVER: "left over: no backup uses it",
    PLATFORM: "left over, in the snapshot list of Proxmox",
    ELSEWHERE: "copy on another node than the guest's (replication, migration)",
    NO_OWNER: "made by an older version, which did not write whose it is: if no Antigrafa server uses it, "
              "delete it by hand",
}

Key = tuple[str, str, str]


@dataclass(frozen=True)
class Entry:
    snapshot: StorageSnapshot
    state: str
    why: str  # shown to the user

    @property
    def ours(self) -> bool:
        """Made by this server: nothing else is ever deleted."""
        return self.state not in NOT_OURS

    @property
    def key(self) -> Key:
        """Tells it from any other, also from a later one with the same name."""
        return self.snapshot.host, self.snapshot.path, self.snapshot.uid

    @property
    def taken(self) -> datetime | None:
        parsed = parse(self.snapshot.name)
        return parsed[1] if parsed else None

    def age(self, now: datetime | None = None) -> str:
        if self.taken is None:
            return "?"
        hours = max(0, int(((now or datetime.now(timezone.utc)) - self.taken).total_seconds() // 3600))
        return f"{hours // 24} d" if hours >= 48 else f"{hours} h"


def last_bases(cfg: Config, source: str, guests) -> tuple[set[tuple[str, str]], list[str]]:
    """(name, id) of the snapshots the last backup of each guest kept, in any target, and
    the targets or backups that could not be read (a base may then be unknown)."""
    bases, problems = set(), []
    for target in sorted(cfg.targets):
        try:
            repo = open_repository(cfg, target)
            owner = repo.owner()
        except Exception as exc:
            problems.append(f"target {target}: {exc}")
            continue
        if owner not in (None, machine_id(cfg)):  # the snapshots its backups name are not ours
            problems.append(f"target {target}: {repo.root} belongs to another Antigrafa server")
            continue
        for g in guests:
            try:
                latest = repo.latest_backup(source, g.kind, g.id)
                disks = (read_manifest(latest).get("disks") or []) if latest else []
                kept = [d["source_snapshot"] for d in disks if d.get("source_snapshot")]
                bases.update((str(k["name"]), str(k["guid"])) for k in kept)
            except Exception as exc:
                problems.append(f"target {target}: last backup of {g.label}: {exc}")
    return bases, problems


def survey(cfg: Config, platform: Platform, guest_ids: list[str] | None = None) -> tuple[list[Entry], list[str]]:
    """Every Antigrafa snapshot of ``platform`` (of ``guest_ids`` only), this server's and
    the others', and what could not be looked at."""
    me = server_id(machine_id(cfg))
    found, problems = platform.storage_snapshots(SNAP_PREFIX)
    if guest_ids:
        found = [s for s in found if s.guest_id in guest_ids]
    guests = {s.guest.id: s.guest for s in found if s.guest}
    bases, unread = last_bases(cfg, platform.name, guests.values())
    entries = [_entry(s, me, bases, unread) for s in found]
    entries.sort(key=lambda e: (int(e.snapshot.guest_id), e.snapshot.host, e.snapshot.path))
    return entries, problems + unread


def _entry(s: StorageSnapshot, me: str, bases: set[tuple[str, str]], unread: list[str]) -> Entry:
    maker = (parse(s.name) or ("", None))[0]
    used = (s.name, s.uid) in bases  # named by our own backups: ours, whatever its name
    if maker != me and not used:
        if maker:
            return Entry(s, OTHER_SERVER, f"of another Antigrafa server ({maker})")
        return Entry(s, NO_OWNER, MEANING[NO_OWNER])
    if s.problem:
        return Entry(s, UNKNOWN, s.problem)
    if s.in_platform:
        return Entry(s, PLATFORM, MEANING[PLATFORM])
    if s.guest is None:
        return Entry(s, UNKNOWN, "no such guest, or a template, or not visible to the token")
    if s.host != s.guest.host and not s.shared:
        return Entry(s, ELSEWHERE, MEANING[ELSEWHERE])
    if used:
        return Entry(s, BASE, MEANING[BASE])
    if unread:
        return Entry(s, UNKNOWN, "a backup could not be read: it may be the base of the next one")
    return Entry(s, LEFTOVER, MEANING[LEFTOVER])


@dataclass(frozen=True)
class Scope:
    """What to delete, among this server's snapshots: those no backup uses (``leftovers``),
    those of ``guest_ids``, those named (``keys``), or ``every`` one (a server retired)."""

    leftovers: bool = False
    guest_ids: tuple[str, ...] = ()
    keys: frozenset[Key] = frozenset()
    every: bool = False

    def __post_init__(self) -> None:
        if not (self.leftovers or self.guest_ids or self.keys or self.every):
            raise ConfigError("--delete needs --leftovers, --guest or --all")


def choose(entries: list[Entry], scope: Scope) -> tuple[list[Entry], list[str]]:
    """What ``scope`` deletes, and why some snapshots stay."""
    chosen, kept = [], []
    for e in entries:
        s = e.snapshot
        if (scope.keys and e.key not in scope.keys) or (scope.guest_ids and s.guest_id not in scope.guest_ids):
            continue
        why = _kept(e, scope)
        if why is None:
            chosen.append(e)
        elif why:
            kept.append(f"{s.host}: {s.path}: {why}")
    return chosen, kept


def _kept(e: Entry, scope: Scope) -> str | None:
    """Why it stays ("": as expected, not worth a line); None: it goes."""
    s = e.snapshot
    if not e.ours:
        expected = e.state == OTHER_SERVER and (scope.leftovers or scope.every)
        return "" if expected else e.why
    if s.problem:
        return e.why
    if scope.leftovers and e.state not in (LEFTOVER, PLATFORM):
        return "" if e.state == BASE else e.why
    # A killed backup leaves its lock on the guest: it must not stop the cleanup of a server
    # retired. Proxmox does refuse to delete a snapshot of its own list on a locked guest
    if s.lock and (s.in_platform or not scope.every):
        return f"{s.guest.label if s.guest else s.guest_id} is locked ({s.lock})"
    return None


@dataclass
class Removal:
    """What a deletion did."""

    deleted: list[Entry] = field(default_factory=list)
    failed: list[tuple[Entry, str]] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)  # asked for, but not to be deleted: why
    changed: int = 0  # asked for, but not the same any more when the deletion started
    cancelled: bool = False
    problems: list[str] = field(default_factory=list)  # what could not be looked at
    left: list[Entry] = field(default_factory=list)  # ``every``: this server's, still there

    @property
    def complete(self) -> bool:
        """``every``: nothing of this server is left."""
        return not (self.left or self.problems or self.cancelled)


def remove(cfg: Config, platform: Platform, scope: Scope, wanted: Iterable[Entry] | None = None,
           cancel: threading.Event | None = None) -> Removal:
    """Delete what ``scope`` chooses. The caller holds the run lock: the nodes are looked at
    again, as a backup may have ended since ``wanted`` was shown, and one of these be its
    base now. ``wanted``: only those, in the state they were shown."""
    entries, problems = survey(cfg, platform, list(scope.guest_ids) or None)
    chosen, kept = choose(entries, scope)
    out = Removal(kept=kept, problems=problems)
    if wanted is not None:
        shown = {(e.key, e.state) for e in wanted}
        chosen = [e for e in chosen if (e.key, e.state) in shown]
        out.changed = len(shown) - len(chosen)
    elif scope.keys:
        out.changed = len(scope.keys - {e.key for e in entries})
    for e in chosen:
        if cancel is not None and cancel.is_set():
            out.cancelled = True
            break
        error = _delete(platform, e)
        if error:  # the others are tried anyway
            out.failed.append((e, error))
        else:
            out.deleted.append(e)
    if scope.every:
        entries, out.problems = survey(cfg, platform)
        out.left = [e for e in entries if e.ours]
    return out


def _delete(platform: Platform, e: Entry) -> str:
    """Delete one; the error, "" when it is gone."""
    s = e.snapshot
    try:
        platform.delete_storage_snapshot(s)
    except Exception as exc:
        log.error("%s: %s not deleted: %s", s.host, s.path, exc)
        return str(exc) or type(exc).__name__
    log.info("%s: %s deleted (%s)", s.host, s.path, e.why)
    return ""


def retired_lines(source: str, removal: Removal) -> list[str]:
    """After a deletion of every snapshot: what is left of this server on ``source``."""
    if removal.complete:
        lines = [f"{source}: no snapshot of this server is left"]
    else:
        lines = [f"{source}: cleanup NOT complete, {len(removal.left)} snapshot(s) of this server seen"
                 + (", and not everything could be looked at" if removal.problems else "")]
    # What was not deleted may also be of no known server: told even when all of ours is gone
    return lines + [f"  {p}" for p in removal.problems] + [f"  not deleted: {k}" for k in removal.kept]
