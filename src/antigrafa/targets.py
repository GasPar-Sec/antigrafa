"""Backup destinations: local disk or mounted NFS share.

Repository layout: one folder per Antigrafa machine in the target's path (its
"instance", ``[instance] name``, by default the machine's short host name), with its own
chunks and backups. Two machines never share chunks, so neither one's garbage
collection can remove what the other one is writing.

    <path>/<instance>/                             the root of this machine's repository
        .instance.json                             which machine it belongs to (see ``claim``)
        .chunks/...                                shared chunks (deduplication)
        <source>/vm/<guest id>/<timestamp>/        one VM backup
        <source>/ct/<guest id>/<timestamp>/        one container backup
            manifest.json                          written last = backup is complete; its "uuid"
            <disk>.img.fidx | <disk>.tar.fidx      chunk index
            <disk>.catalog.didx                    or, a container file by file: its catalog
            protected                              present: never deleted (see ``protect``)
        .trash/                                    backups being deleted (see ``delete_backup``)
        .retention-lock.json                       the retention lock (see ``lock_days``)

``<source>`` is the name of the ``[source.<name>]`` section: guests of different
clusters or platforms never mix, even when their ids are the same.

A target of the older layout (``.chunks`` and the sources right in ``<path>``) is read
where it is, and moved into the machine's folder by the first run that writes to it
(``claim``, under the run lock).
"""

from __future__ import annotations

import ctypes
import ctypes.util
import errno
import logging
import json
import os
import re
import shutil
import socket
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

from .chunksize import parse_chunk_size
from .chunkstore import ChunkStore
from .index import MANIFEST_NAME, read_manifest, write_manifest
from .platforms.base import KINDS, check_name

TS_FORMAT = "%Y-%m-%dT%H-%M-%SZ"
TRASH_DIR = ".trash"
CHUNKS_DIR = ".chunks"
INSTANCE_FILE = ".instance.json"  # in the machine's folder: which machine it belongs to
PROTECTED_NAME = "protected"
_CLAIMING = threading.Lock()  # claim(): one at a time in this process
LOCK_FILE = ".retention-lock.json"  # in the machine's folder: the retention lock, in days
# The UUID of a backup made before backups had one: derived from its name, so always the same
LEGACY_UUID_NAMESPACE = uuid.UUID("6f1c3b0e-8a52-4d7e-9b1a-2c4f5e6d7a80")

log = logging.getLogger(__name__)


class TargetUnavailable(Exception):
    pass


class BackupNotFound(Exception):
    pass


class BackupProtected(Exception):
    pass


class BackupLocked(Exception):
    """The backup is younger than the retention lock: it cannot be deleted yet."""


class LockUnreadable(TargetUnavailable):
    """The retention lock written in the target cannot be read: nothing is deleted."""


class TargetOwned(TargetUnavailable):
    """This machine's folder in the target belongs to another machine: nothing is written."""


def default_instance_name(hostname: str | None = None) -> str:
    """This machine's folder in the targets: its short host name, in lower case."""
    name = (hostname if hostname is not None else socket.gethostname()).split(".")[0].lower()
    return re.sub(r"[^a-z0-9_-]+", "-", name).strip("-") or "antigrafa"


class ManifestUnreadable(Exception):
    """A complete backup whose manifest cannot be read: nothing to list, verify or
    restore, but it can still be deleted by its name."""


def backup_manifest(backup_dir: Path) -> dict:
    """The manifest of a complete backup; ManifestUnreadable saying why it cannot be read."""
    try:
        manifest = read_manifest(backup_dir)
    except (OSError, ValueError) as exc:  # ValueError: not JSON, not UTF-8
        raise ManifestUnreadable(f"manifest unreadable: {exc}") from None
    if not isinstance(manifest, dict):
        raise ManifestUnreadable("manifest unreadable: not a JSON object")
    return manifest


def backup_time(name: str) -> datetime:
    """When a backup was taken, from the name of its directory (UTC)."""
    return datetime.strptime(name, TS_FORMAT).replace(tzinfo=timezone.utc)


def lock_end(when: datetime, days: int) -> datetime | None:
    """Until when the retention lock of ``days`` keeps a backup taken ``when`` (None: no lock)."""
    return when + timedelta(days=days) if days else None


def backup_uuid(name: str, manifest: dict) -> str:
    """The UUID of backup ``name``: the one of its manifest, or for an older backup one
    derived from its name (``source/kind/guest id/time``), so that it never changes."""
    own = as_uuid(manifest.get("uuid"))
    if own:
        return own
    return str(uuid.uuid5(LEGACY_UUID_NAMESPACE, "/".join(backup_parts(name))))


def as_uuid(text) -> str | None:
    """``text`` as a UUID in its usual form, or None when it is not one."""
    if not isinstance(text, str):
        return None
    try:
        return str(uuid.UUID(text.strip()))
    except ValueError:
        return None


def backup_parts(name: str) -> tuple[str, str, str, str]:
    """``source/kind/guest id/time`` (as ``list`` shows it, either separator): its 4 parts,
    each checked to be one safe path component."""
    parts = PurePosixPath(name.replace("\\", "/")).parts
    if len(parts) != 4 or parts[1] not in KINDS:
        raise ValueError(f"not a backup: {name} (source/vm|ct/guest id/time, as shown by 'list')")
    source, kind, guest_id, when = parts
    check_name(source, "source name")
    check_name(guest_id, "guest id")
    try:
        backup_time(when)
    except ValueError:
        raise ValueError(f"not a backup: {name} ({when!r} is not a backup time)") from None
    return source, kind, guest_id, when


@dataclass
class TargetConfig:
    name: str
    path: str
    kind: str = "local"  # "local" or "nfs"
    # "file": fsync every chunk (safe, slow); "filesystem": syncfs at the end of the
    # backup, before the manifest (default); "none": leave it to the kernel.
    sync: str = "filesystem"
    # No backup deleted before it is this old, whatever asks; written in the target by the
    # next run that writes, then never lowered (see ``Repository.lock_days``). 0: no lock
    retention_lock_days: int = 0
    # Size of the chunks of the backups written here: "512KiB", "4MiB"...; None: the one of
    # [tuning]. A guest can have its own (see ``Platform.chunk_size``)
    chunk_size: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in ("local", "nfs"):
            raise ValueError(f"target {self.name}: unknown kind {self.kind!r}")
        if self.sync not in ("file", "filesystem", "none"):
            raise ValueError(f"target {self.name}: unknown sync mode {self.sync!r}")
        days = self.retention_lock_days
        if isinstance(days, bool) or not isinstance(days, int) or days < 0:
            raise ValueError(f"retention_lock_days must be a whole number of days, 0 or more, not {days!r}")
        if self.chunk_size is not None:
            parse_chunk_size(self.chunk_size)

    @property
    def chunk_bytes(self) -> int | None:
        return None if self.chunk_size is None else parse_chunk_size(self.chunk_size)


def write_json_file(path: Path, data: dict) -> None:
    """Replace ``path`` at once: a reader never sees half a file."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _unescape_mount(field: str) -> str:
    return field.replace("\\040", " ").replace("\\011", "\t").replace("\\134", "\\")


def mount_fstype(path: str, mounts_file: str = "/proc/mounts") -> str | None:
    """Filesystem type of the mount containing ``path`` (longest matching mount point)."""
    real = os.path.realpath(path)
    best, best_type = "", None
    with open(mounts_file) as f:
        for line in f:
            parts = line.split()
            if len(parts) < 3:
                continue
            mnt, fstype = _unescape_mount(parts[1]), parts[2]
            if (real == mnt or real.startswith(mnt.rstrip("/") + "/")) and len(mnt) >= len(best):
                best, best_type = mnt, fstype
    return best_type


def _libc() -> ctypes.CDLL | None:
    """The C library, or None where there is none to load (Windows)."""
    if os.name != "posix":
        return None
    try:
        # find_library() may return None (no ldconfig): CDLL(None) is then the
        # running process, which links the C library anyway.
        return ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
    except OSError:
        return None


def filesystem_sync_supported() -> bool:
    """True when the whole filesystem can be flushed at once (syncfs or sync)."""
    return hasattr(os, "sync")


def syncfs(path: Path) -> None:
    """Flush the filesystem containing ``path`` to stable storage (local or NFS)."""
    libc = _libc()
    if libc is None or not hasattr(libc, "syncfs"):
        if not filesystem_sync_supported():
            raise OSError(errno.ENOSYS, "no filesystem-wide sync on this platform", str(path))
        os.sync()
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        if libc.syncfs(fd) != 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), str(path))
    finally:
        os.close(fd)


class Repository:
    def __init__(self, cfg: TargetConfig, instance: str | None = None) -> None:
        self.cfg = cfg
        self.base = Path(cfg.path)  # the target's path, holding one folder per machine
        self.instance = check_name(instance or default_instance_name(), "instance name")
        # Without a filesystem-wide flush (Windows), "filesystem" falls back to an
        # fsync per chunk: slower, but chunks are still on disk before the manifest.
        self._flush_at_end = cfg.sync != "none" and filesystem_sync_supported()
        self._sync_each = cfg.sync == "file" or (cfg.sync == "filesystem" and not self._flush_at_end)
        self.machine_id: str | None = None  # the machine that claimed it (see ``claim``)
        self.legacy = False  # the older layout, not moved yet (see ``claim``)
        self._set_root(self.base / self.instance)
        self._uuids: set[str] | None = None  # every UUID of the target, read once (see new_uuid)
        self._uuids_lock = threading.Lock()

    def _set_root(self, root: Path) -> None:
        self.root = root
        self.store = ChunkStore(root, sync_each=self._sync_each)

    @property
    def _moving(self) -> Path:
        """Where the older layout is gathered before it becomes the machine's folder."""
        return self.base / f".{self.instance}.moving"

    def open(self) -> None:
        """Check that the destination is usable before writing anything.

        A missing local directory is created, but only its last level: when its parent
        is missing too (a drive not plugged in, a share not mounted), the target is
        unavailable rather than created somewhere else. An NFS target is never created.
        A target of the older layout is read where it is (see ``claim``).
        """
        base = self.base
        if not base.is_dir():
            if self.cfg.kind != "local" or not base.parent.is_dir():
                raise TargetUnavailable(f"{self.cfg.name}: {base} does not exist")
            try:
                base.mkdir()
            except FileExistsError:
                raise TargetUnavailable(f"{self.cfg.name}: {base} is not a directory") from None
            except OSError as exc:
                raise TargetUnavailable(f"{self.cfg.name}: {base} cannot be created: {exc}") from None
            log.info("target %s: %s created", self.cfg.name, base)
        if self.cfg.kind == "nfs":
            # Safety net: if the share is not mounted we would write to the local disk.
            fstype = mount_fstype(str(base))
            if not fstype or not fstype.startswith("nfs"):
                raise TargetUnavailable(
                    f"{self.cfg.name}: {base} is not on an NFS mount (type: {fstype})"
                )
        if (base / CHUNKS_DIR).is_dir():  # the older layout
            self.legacy = True
            self._set_root(base)
            log.debug("target %s: %s has the older layout (moved by the next backup)", self.cfg.name, base)
            return
        if self._moving.is_dir():  # a move into the machine's folder was interrupted
            self.legacy = True
            self._set_root(self._moving)
            return
        try:
            self.root.mkdir(exist_ok=True)
        except OSError as exc:
            raise TargetUnavailable(f"{self.cfg.name}: {self.root} cannot be created: {exc}") from None
        self.store.init()
        log.debug("target %s: %s (%s, sync=%s)", self.cfg.name, self.root, self.cfg.kind, self.cfg.sync)

    def claim(self, machine_id: str) -> None:
        """Before writing (backup, deletion, garbage collection; the caller holds the run
        lock): the machine's folder is this machine's. A target of the older layout is moved
        into it; a folder that another machine wrote first is refused (``TargetOwned``). The
        retention lock of the configuration is then written in it, when higher. Backups that
        run at once in this process claim one after the other."""
        with _CLAIMING:
            self._claim(machine_id)

    def _claim(self, machine_id: str) -> None:
        if self.legacy:
            self._move_legacy()
        marker = self.root / INSTANCE_FILE
        try:
            owner = json.loads(marker.read_text(encoding="utf-8"))
        except FileNotFoundError:
            owner = None
        except (OSError, ValueError) as exc:
            raise TargetOwned(f"{self.cfg.name}: {marker} cannot be read ({exc}): nothing written") from None
        if owner is None:
            write_json_file(marker, {"instance": self.instance, "machine_id": machine_id, "host": socket.gethostname(),
                                     "since": datetime.now(timezone.utc).isoformat()})
            log.info("target %s: folder %s belongs to this machine", self.cfg.name, self.root)
        elif not isinstance(owner, dict) or owner.get("machine_id") != machine_id:
            host = owner.get("host", "?") if isinstance(owner, dict) else "?"
            raise TargetOwned(
                f"{self.cfg.name}: {self.root} belongs to another Antigrafa machine ({host}): nothing written. "
                f"Give this one its own folder ([instance] name), or, if it replaces that machine, "
                f"delete {marker}")
        self.machine_id = machine_id
        self._raise_lock()

    def owner(self) -> str | None:
        """The machine id written in the machine's folder; None: not claimed yet. An error
        when it cannot be read."""
        try:
            data = json.loads((self.root / INSTANCE_FILE).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        return str(data.get("machine_id")) if isinstance(data, dict) else "?"

    # ------------------------------------------------------------------ retention lock

    def _read_lock(self) -> dict:
        """The retention lock written in the target ({} when there is none); LockUnreadable
        when it cannot be read: then nothing is deleted, rather than a lock lifted."""
        path = self.root / LOCK_FILE
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            raise LockUnreadable(f"{self.cfg.name}: the retention lock {path} cannot be read ({exc}): "
                                 "no backup is deleted until it reads") from None
        days = data.get("days") if isinstance(data, dict) else None
        if isinstance(days, bool) or not isinstance(days, int) or days < 0:
            raise LockUnreadable(f"{self.cfg.name}: the retention lock {path} holds no number of days: "
                                 "no backup is deleted until it does")
        return data

    def lock_days(self) -> int:
        """The retention lock, in days: no backup younger than that is deleted, whatever asks
        (``delete``, the retention, the web page; protected or not). The larger of
        ``retention_lock_days`` and the lock written in the target, so lowering or removing it
        from the configuration lifts nothing. 0: no lock."""
        return max(self.cfg.retention_lock_days, self._read_lock().get("days", 0))

    def _raise_lock(self) -> None:
        """Write ``retention_lock_days`` in the target when it is above the lock already
        there (claimed, under the run lock); a lower one changes nothing."""
        wanted = self.cfg.retention_lock_days
        try:
            data = self._read_lock()
        except LockUnreadable as exc:  # left as it is: rewriting it could lower it
            log.error("%s", exc)
            return
        stored = data.get("days", 0)
        if wanted < stored:
            log.warning("target %s: retention_lock_days = %d, but the target keeps its lock of %d days "
                        "(a retention lock is never lowered)", self.cfg.name, wanted, stored)
        if wanted <= stored:
            return
        history = data.get("history") if isinstance(data.get("history"), list) else []
        history.append({"days": wanted, "at": datetime.now(timezone.utc).isoformat(), "host": socket.gethostname()})
        write_json_file(self.root / LOCK_FILE, {"days": wanted, "history": history})
        log.warning("target %s: retention lock of %d days%s: no backup younger than that is deleted, and the "
                    "lock can never be lowered", self.cfg.name, wanted, f" (was {stored})" if stored else "")

    def _move_legacy(self) -> None:
        """The older layout into the machine's folder: ``.chunks`` first (two machines
        moving the same target at once: the one that takes it moves the rest), then the
        trash and the sources, gathered aside, then renamed at once."""
        base, moving, final = self.base, self._moving, self.base / self.instance
        moving.mkdir(exist_ok=True)
        try:
            os.rename(base / CHUNKS_DIR, moving / CHUNKS_DIR)
        except FileNotFoundError:
            if not (moving / CHUNKS_DIR).is_dir():  # another machine took it: start a folder of our own
                moving.rmdir()
                self.legacy = False
                self._set_root(final)
                self.root.mkdir(exist_ok=True)
                self.store.init()
                return
        sources = [p for p in base.iterdir() if p.is_dir() and not p.name.startswith(".")
                   and any((p / kind).is_dir() for kind in KINDS)]
        for item in [base / TRASH_DIR, *sources]:
            if item.exists():
                os.rename(item, moving / item.name)
        if final.exists():
            try:
                final.rmdir()  # an empty folder made by an earlier open
            except OSError:
                raise TargetUnavailable(f"{self.cfg.name}: cannot move the older layout into {final}: it exists "
                                        f"and is not empty (what was moved is in {moving})") from None
        os.rename(moving, final)
        self.legacy = False
        self._set_root(final)
        log.warning("target %s: moved into %s (one folder per Antigrafa machine)", self.cfg.name, final)

    def sync(self) -> None:
        if self._flush_at_end:
            syncfs(self.root)

    def create_snapshot_dir(self, source: str, kind: str, guest_id: str, when: datetime) -> Path:
        if kind not in KINDS:
            raise ValueError(f"unknown guest kind {kind!r}")
        # Each part becomes one directory: never "..", never a separator
        parts = (check_name(source, "source name"), kind, check_name(guest_id, "guest id"))
        path = self.root.joinpath(*parts, when.strftime(TS_FORMAT))
        path.mkdir(parents=True, exist_ok=False)
        return path

    def resolve(self, snapshot: str) -> Path:
        path = (self.root / snapshot).resolve()
        if self.root.resolve() not in path.parents:
            raise ValueError(f"invalid backup path: {snapshot}")
        return path

    def latest_backup(self, source: str, kind: str, guest_id: str) -> Path | None:
        """Directory of the most recent complete backup of a guest (None: never backed up)."""
        found = sorted((self.root / source / kind / guest_id).glob(f"*/{MANIFEST_NAME}"))
        return found[-1].parent if found else None

    def scan_backups(self) -> list[tuple[str, dict, str]]:
        """Complete backups (with a manifest), sorted by path: ``(path, manifest, "")``, or
        ``(path, {}, why)`` for one whose manifest cannot be read."""
        found = []
        for source in sorted(p for p in self.root.iterdir() if p.is_dir() and not p.name.startswith(".")):
            for kind in KINDS:
                base = source / kind
                if not base.is_dir():
                    continue
                for manifest in sorted(base.glob(f"*/*/{MANIFEST_NAME}")):
                    snap = manifest.parent
                    path = str(snap.relative_to(self.root))
                    try:
                        found.append((path, backup_manifest(snap), ""))
                    except ManifestUnreadable as exc:
                        found.append((path, {}, str(exc)))
        return found

    def list_snapshots(self) -> list[tuple[str, dict]]:
        """Complete backups whose manifest reads, sorted by path; the others are logged
        (one backup that cannot be read never hides the rest)."""
        found = []
        for path, manifest, why in self.scan_backups():
            if why:
                log.warning("%s: backup %s skipped: %s (antigrafa delete %s removes it)",
                            self.cfg.name, path, why, path.replace(os.sep, "/"))
            else:
                found.append((path, manifest))
        return found

    def _every_uuid(self) -> list[tuple[str, str]]:
        """``(name, UUID)`` of every complete backup; one whose manifest cannot be read has
        the UUID derived from its name, as ``list`` shows it."""
        return [(name, backup_uuid(name, m)) for name, m in
                ((p.replace(os.sep, "/"), m) for p, m, _ in self.scan_backups())]

    # ------------------------------------------------------------------ deleting

    def backup_dir(self, name: str) -> Path:
        """Directory of the complete backup ``name``; BackupNotFound when there is none."""
        path = self.root.joinpath(*backup_parts(name))
        if not (path / MANIFEST_NAME).is_file():
            raise BackupNotFound(f"{self.cfg.name}: no backup {name}")
        return path

    def find_backup(self, ref: str) -> str:
        """The name (``source/kind/guest id/time``) of the complete backup that ``ref`` names:
        its name, or its UUID (see ``list``); BackupNotFound when there is none."""
        wanted = as_uuid(ref)
        if wanted is None:
            try:
                name = "/".join(backup_parts(ref))
            except ValueError as exc:
                raise BackupNotFound(f"{self.cfg.name}: {exc}; or give its UUID") from None
            self.backup_dir(name)
            return name
        for name, value in self._every_uuid():
            if value == wanted:
                return name
        raise BackupNotFound(f"{self.cfg.name}: no backup with UUID {wanted}")

    # ------------------------------------------------------------------ UUIDs

    def _known_uuids(self) -> set[str]:
        """The UUIDs of every backup of the target (the caller holds ``_uuids_lock``)."""
        if self._uuids is None:
            self._uuids = {value for _, value in self._every_uuid()}
        return self._uuids

    def new_uuid(self) -> str:
        """A new random UUID that no backup of the target has, and that is now taken."""
        with self._uuids_lock:
            known = self._known_uuids()
            value = str(uuid.uuid4())
            while value in known:  # never seen, but checked: two backups never share one
                value = str(uuid.uuid4())
            known.add(value)
            return value

    def assign_missing_uuids(self) -> int:
        """Write a UUID into the manifest of every backup that has none (made before backups
        had one): the one it was already known by, derived from its name, unless another
        backup holds it in its manifest (then a new one). The number of backups changed; a
        manifest that cannot be written keeps its derived UUID and is logged."""
        backups = [(p.replace(os.sep, "/"), m) for p, m in self.list_snapshots()]
        stored: dict[str, list[str]] = {}
        for name, manifest in backups:
            own = as_uuid(manifest.get("uuid"))
            if own:
                stored.setdefault(own, []).append(name)
        changed = 0
        for name, manifest in backups:
            if as_uuid(manifest.get("uuid")):
                continue
            derived = backup_uuid(name, manifest)
            value = self.new_uuid() if derived in stored else derived
            try:
                write_manifest(self.root / name, {**manifest, "uuid": value})
            except OSError as exc:
                log.warning("%s: %s: cannot write its UUID: %s", self.cfg.name, name, exc)
                continue
            stored.setdefault(value, []).append(name)
            changed += 1
        for value, names in stored.items():
            if len(names) > 1:  # a backup copied by hand, for instance: kept as it is
                log.warning("%s: the same UUID %s for %d backups: %s", self.cfg.name, value, len(names),
                            ", ".join(names))
        if changed:
            log.info("%s: a UUID written for %d older backup(s)", self.cfg.name, changed)
        return changed

    @staticmethod
    def is_protected(backup_dir: Path) -> bool:
        return (backup_dir / PROTECTED_NAME).exists()

    def protect(self, name: str, protected: bool = True) -> bool:
        """Protect a backup from deletion, or remove its protection; False: nothing changed."""
        marker = self.backup_dir(name) / PROTECTED_NAME
        if marker.exists() == protected:
            return False
        if protected:
            marker.write_text("This backup is never deleted: antigrafa unprotect to allow it.\n", encoding="utf-8")
        else:
            marker.unlink()
        return True

    def delete_backup(self, name: str) -> None:
        """Delete one complete backup; never a chunk (garbage collection removes those).

        The directory is first moved into ``.trash`` at once: a deletion interrupted
        afterwards never leaves half a backup in the listings, and ``empty_trash``
        finishes it. The caller holds the run lock (no backup or restore at the same time).
        """
        path = self.backup_dir(name)
        if self.is_protected(path):
            raise BackupProtected(f"{self.cfg.name}: {name} is protected (antigrafa unprotect to delete it)")
        days = self.lock_days()
        end = lock_end(backup_time(path.name), days)
        if end is not None and datetime.now(timezone.utc) < end:
            raise BackupLocked(f"{self.cfg.name}: {name} is locked until {end:%Y-%m-%d %H:%M} UTC "
                               f"(retention lock of {days} days)")
        trash = self.root / TRASH_DIR
        trash.mkdir(exist_ok=True)
        moved = trash / f"{'_'.join(backup_parts(name))}.{os.getpid()}.{time.time_ns()}"
        os.rename(path, moved)
        self._remove(moved)

    def empty_trash(self) -> int:
        """Finish the deletions left in ``.trash``; the number of backups removed."""
        trash = self.root / TRASH_DIR
        if not trash.is_dir():
            return 0
        return sum(self._remove(entry) for entry in sorted(trash.iterdir()))

    @staticmethod
    def _remove(path: Path) -> bool:
        try:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        except OSError as exc:  # left in .trash: removed by the next deletion
            log.warning("cannot remove %s yet: %s", path, exc)
            return False
        return True
