"""Restoring a backup into its platform: the guest recreated from the repository.

The engine reads the backup (manifest, indexes, chunks read ahead in parallel and
checked); the platform recreates the guest and writes its disks back (see
``Platform.restore_guest``).
"""

from __future__ import annotations

import dataclasses
import logging
import threading
from collections.abc import Iterator
from pathlib import Path

from .catalog import HARDLINK, Entry
from .chunkstore import ChunkStore, digest_of
from .index import read_dynamic_index, read_index
from .logscope import Pool
from .pipeline import READ_AHEAD, in_order
from .platforms.base import Platform, PlatformError, RestoreDisk, RestoreRequest
from .progress import Progress
from .runlock import guest_slot
from .tarstream import tar_stream
from .targets import Repository, backup_manifest
from .treestore import load_catalog

log = logging.getLogger(__name__)


class BackupDisk(RestoreDisk):
    """One disk of a backup in the repository."""

    def __init__(self, store: ChunkStore, entry: dict, size: int, chunk_size: int, digests: list[bytes],
                 jobs: int = 4) -> None:
        self.store = store
        self.key = str(entry["key"])
        self.format = str(entry.get("format", "raw"))
        self.size = size
        self.chunk_size = chunk_size
        self.digests = digests
        self.jobs = max(1, jobs)

    def chunks(self) -> Iterator[bytes | None]:
        zero = digest_of(bytes(self.chunk_size))

        def load(digest: bytes) -> bytes | None:
            return None if digest == zero else self.store.read(digest)

        with Pool(self.jobs, thread_name_prefix="restore") as pool:
            yield from in_order(pool, load, self.digests, self.jobs * READ_AHEAD)


class FilesDisk(RestoreDisk):
    """A container backed up file by file (``"format": "files"``), given back as the tar
    archive its restore sends to ``tar -x``: the platform restores it like a "tar" disk."""

    format = "tar"
    chunk_size = 0  # never a chunk of zeros: every piece of the archive is given

    def __init__(self, store: ChunkStore, entry: dict, catalog: list[tuple[int, bytes]], path: bytes = b"") -> None:
        self.store = store
        self.key = str(entry["key"])
        self.size = int(entry.get("size") or 0)  # data of its files: about the archive's size, for progress
        self.catalog = catalog
        self.path = path

    def entries(self) -> Iterator[Entry]:
        """The catalog's entries; with ``path``, that path and what it holds only.

        A hard link whose first path is left out becomes that file (content included):
        the archive has nothing for it to point to.
        """
        if not self.path:
            yield from load_catalog(self.catalog, self.store.read)
            return
        top = self.path.rstrip(b"/")

        def wanted(path: bytes) -> bool:
            return path == top or path.startswith(top + b"/")

        outside = {e.target for e in load_catalog(self.catalog, self.store.read)
                   if wanted(e.path) and e.kind == HARDLINK and not wanted(e.target)}
        firsts: dict[bytes, Entry] = {}
        for e in load_catalog(self.catalog, self.store.read):
            if e.path in outside:
                firsts[e.path] = e
            if not wanted(e.path):
                continue
            if e.kind == HARDLINK and e.target in firsts:
                first = firsts[e.target]
                e = dataclasses.replace(first, path=e.path, mode=e.mode, uid=e.uid, gid=e.gid,
                                        mtime_ns=e.mtime_ns, xattrs=e.xattrs, target=b"")
            yield e

    def chunks(self) -> Iterator[bytes]:
        return tar_stream(self.entries(), self.store.read)


def disk_digests(store: ChunkStore, backup_dir: Path, entry: dict) -> tuple[list[bytes], list[tuple[bytes, int]]]:
    """Every chunk a disk of a backup needs, and for a "files" disk, (digest, end) of each
    piece of a file: the chunk must hold that many bytes."""
    if entry.get("format") != "files":
        return read_index(backup_dir / entry["index"])[2], []
    _, catalog = read_dynamic_index(backup_dir / entry["index"])
    digests = [digest for _, digest in catalog]
    ends = []
    for e in load_catalog(catalog, store.read):
        for x in e.extents:
            digests.append(x.digest)
            ends.append((x.digest, x.chunk_offset + x.length))
    return digests, ends


def backup_disks(repo: Repository, backup_dir: Path, manifest: dict, jobs: int = 4) -> list[RestoreDisk]:
    """Every disk of the backup, its index read (fails before anything is restored)."""
    disks: list[RestoreDisk] = []
    for entry in manifest.get("disks") or []:
        if entry.get("format") == "files":
            _, catalog = read_dynamic_index(backup_dir / entry["index"])
            disks.append(FilesDisk(repo.store, entry, catalog))
            continue
        size, chunk_size, digests = read_index(backup_dir / entry["index"])
        disks.append(BackupDisk(repo.store, entry, size, chunk_size, digests, jobs))
    if not disks:
        raise PlatformError("this backup has no disk")
    return disks


def restore_guest(
    platform: Platform,
    repo: Repository,
    backup: str,
    request: RestoreRequest,
    progress: Progress | None = None,
    cancel: threading.Event | None = None,
    jobs: int = 4,
    locks: Path | None = None,
    poll: float = 1.0,
) -> str:
    """Restore the backup ``backup`` (its name in the repository, or its UUID) as ``request`` says.

    ``locks``: the folder of the locks shared by every run of the machine (``locks_dir``).
    The restore then waits for a backup of the guest it replaces to end (checked every
    ``poll`` seconds), and a backup of that guest waits for the restore. None: no wait.
    """
    progress = progress if progress is not None else Progress(enabled=False)
    cancel = cancel if cancel is not None else threading.Event()
    backup = repo.find_backup(backup)
    backup_dir = repo.backup_dir(backup)
    manifest = backup_manifest(backup_dir)
    if manifest.get("source") not in (None, platform.name):
        raise PlatformError(f"{backup} comes from source {manifest.get('source')}, not {platform.name}")
    disks = backup_disks(repo, backup_dir, manifest, jobs)
    kind = str((manifest.get("guest") or {}).get("kind", ""))
    label = f"{kind.upper() or '?'} {request.guest_id}"
    slot = guest_slot(locks, platform.name, kind, request.guest_id) if locks is not None else None
    if slot is not None and not slot.try_acquire():
        log.info("%s: a backup of this guest is running: the restore waits for it to end", label)
        progress.set_status("waiting for a backup of this guest")
        if not slot.acquire(cancel, poll):
            raise PlatformError("cancelled")  # nothing restored yet
        progress.set_status("")
    try:
        log.info("restoring %s as %s", backup, label)
        return platform.restore_guest(manifest, disks, request, progress, cancel)
    finally:
        if slot is not None:
            slot.release()
