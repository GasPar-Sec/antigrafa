"""Backup destinations: local disk or mounted NFS share.

Repository layout:

    <root>/.chunks/...                             shared chunks (deduplication)
    <root>/<source>/vm/<guest id>/<timestamp>/     one VM backup
    <root>/<source>/ct/<guest id>/<timestamp>/     one container backup
        manifest.json                              written last = backup is complete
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
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from .chunkstore import ChunkStore
from .index import MANIFEST_NAME, read_manifest
from .platforms.base import KINDS, check_name

TS_FORMAT = "%Y-%m-%dT%H-%M-%SZ"
TRASH_DIR = ".trash"
PROTECTED_NAME = "protected"

log = logging.getLogger(__name__)


class TargetUnavailable(Exception):
    pass


class BackupNotFound(Exception):
    pass


class BackupProtected(Exception):
    pass


def backup_time(name: str) -> datetime:
    """When a backup was taken, from the name of its directory (UTC)."""
    return datetime.strptime(name, TS_FORMAT).replace(tzinfo=timezone.utc)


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

    def list_snapshots(self) -> list[tuple[str, dict]]:
        """Complete backups (with a manifest), sorted by path."""
        found = []
        for source in sorted(p for p in self.root.iterdir() if p.is_dir() and not p.name.startswith(".")):
            for kind in KINDS:
                base = source / kind
                if not base.is_dir():
                    continue
                for manifest in sorted(base.glob(f"*/*/{MANIFEST_NAME}")):
                    snap = manifest.parent
                    found.append((str(snap.relative_to(self.root)), read_manifest(snap)))
        return found

    # ------------------------------------------------------------------ deleting

    def backup_dir(self, name: str) -> Path:
        """Directory of the complete backup ``name``; BackupNotFound when there is none."""
        path = self.root.joinpath(*backup_parts(name))
        if not (path / MANIFEST_NAME).is_file():
            raise BackupNotFound(f"{self.cfg.name}: no backup {name}")
        return path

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
