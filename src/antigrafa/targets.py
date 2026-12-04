"""Backup destinations: local disk or mounted NFS share.

Repository layout:

    <root>/.chunks/...                             shared chunks (deduplication)
    <root>/<source>/vm/<guest id>/<timestamp>/     one VM backup
    <root>/<source>/ct/<guest id>/<timestamp>/     one container backup
        manifest.json                              written last = backup is complete; its "uuid"
        <disk>.img.fidx | <disk>.tar.fidx          chunk index
        <disk>.catalog.didx                        or, a container file by file: its catalog
        protected                                  present: never deleted (see ``protect``)
    <root>/.trash/                                 backups being deleted (see ``delete_backup``)

``<source>`` is the name of the ``[source.<name>]`` section: guests of different
clusters or platforms never mix, even when their ids are the same.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import errno
import logging
import os
import shutil
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from .chunkstore import ChunkStore
from .index import MANIFEST_NAME, read_manifest, write_manifest
from .platforms.base import KINDS, check_name

TS_FORMAT = "%Y-%m-%dT%H-%M-%SZ"
TRASH_DIR = ".trash"
PROTECTED_NAME = "protected"
# The UUID of a backup made before backups had one: derived from its name, so always the same
LEGACY_UUID_NAMESPACE = uuid.UUID("6f1c3b0e-8a52-4d7e-9b1a-2c4f5e6d7a80")

log = logging.getLogger(__name__)


class TargetUnavailable(Exception):
    pass


class BackupNotFound(Exception):
    pass


class BackupProtected(Exception):
    pass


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

    def __post_init__(self) -> None:
        if self.kind not in ("local", "nfs"):
            raise ValueError(f"target {self.name}: unknown kind {self.kind!r}")
        if self.sync not in ("file", "filesystem", "none"):
            raise ValueError(f"target {self.name}: unknown sync mode {self.sync!r}")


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
    def __init__(self, cfg: TargetConfig) -> None:
        self.cfg = cfg
        self.root = Path(cfg.path)
        # Without a filesystem-wide flush (Windows), "filesystem" falls back to an
        # fsync per chunk: slower, but chunks are still on disk before the manifest.
        self._flush_at_end = cfg.sync != "none" and filesystem_sync_supported()
        sync_each = cfg.sync == "file" or (cfg.sync == "filesystem" and not self._flush_at_end)
        self.store = ChunkStore(self.root, sync_each=sync_each)
        self._uuids: set[str] | None = None  # every UUID of the target, read once (see new_uuid)
        self._uuids_lock = threading.Lock()

    def open(self) -> None:
        """Check that the destination is usable before writing anything.

        A missing local directory is created, but only its last level: when its parent
        is missing too (a drive not plugged in, a share not mounted), the target is
        unavailable rather than created somewhere else. An NFS target is never created.
        """
        if not self.root.is_dir():
            if self.cfg.kind != "local" or not self.root.parent.is_dir():
                raise TargetUnavailable(f"{self.cfg.name}: {self.root} does not exist")
            try:
                self.root.mkdir()
            except FileExistsError:
                raise TargetUnavailable(f"{self.cfg.name}: {self.root} is not a directory") from None
            except OSError as exc:
                raise TargetUnavailable(f"{self.cfg.name}: {self.root} cannot be created: {exc}") from None
            log.info("target %s: %s created", self.cfg.name, self.root)
        if self.cfg.kind == "nfs":
            # Safety net: if the share is not mounted we would write to the local disk.
            fstype = mount_fstype(str(self.root))
            if not fstype or not fstype.startswith("nfs"):
                raise TargetUnavailable(
                    f"{self.cfg.name}: {self.root} is not on an NFS mount (type: {fstype})"
                )
        self.store.init()
        log.debug("target %s: %s (%s, sync=%s)", self.cfg.name, self.root, self.cfg.kind, self.cfg.sync)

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
