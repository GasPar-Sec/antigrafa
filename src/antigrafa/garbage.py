"""Garbage collection: remove the chunks that no backup of this machine's folder uses.

Deleting a backup (``delete``, the retention) removes its directory, never a chunk: chunks
are shared by every backup of the folder. The garbage collection reads every backup left,
then removes the chunks none of them uses. It runs under the run lock: no backup,
restore or deletion of this machine runs meanwhile, and no other machine writes in this
folder (one folder per machine, see ``antigrafa.targets``), so there is no grace period.

1. The trash is emptied, the directories of backups that never finished (no manifest:
   a run killed) are removed, and the guest directories that no backup is left in.
2. Mark: the chunks of every disk of every backup (for a container backed up file by
   file, its catalog and the chunks the catalog points to). Anything that cannot be read
   (a manifest, an index, a catalog) stops the collection before the first removal:
   the chunks it uses are unknown.
3. Sweep: every chunk not marked is removed, and the temporary files of interrupted
   writes. A dry run only counts them.
"""

from __future__ import annotations

import logging
import os
import shutil
import threading
from dataclasses import dataclass, field
from pathlib import Path

from .index import MANIFEST_NAME
from .platforms.base import KINDS
from .progress import human_bytes
from .restore import disk_digests
from .targets import Repository

log = logging.getLogger(__name__)

_HEX = set("0123456789abcdef")


class GcStopped(Exception):
    """A backup cannot be read: the chunks it uses are unknown, nothing was removed."""


@dataclass
class GcResult:
    target: str
    backups: int = 0  # read and marked
    marked: int = 0  # distinct chunks they use
    chunks: int = 0  # chunks in the store before
    removed: int = 0  # chunks removed (or that would be, dry run)
    removed_bytes: int = 0
    temporary: int = 0  # temporary files of interrupted writes removed
    unfinished: list[str] = field(default_factory=list)  # backup directories without a manifest
    failed: int = 0  # chunks that could not be removed
    cancelled: bool = False
    error: str = ""  # stopped before the sweep, or the target failed

    @property
    def kept(self) -> int:
        return self.chunks - self.removed


def unfinished_backups(repo: Repository) -> list[Path]:
    """Directories of backups that never got their manifest: a run killed (the caller
    holds the run lock: none is running)."""
    found = []
    for source in sorted(p for p in repo.root.iterdir() if p.is_dir() and not p.name.startswith(".")):
        for kind in KINDS:
            for backup in sorted((source / kind).glob("*/*")):
                if backup.is_dir() and not (backup / MANIFEST_NAME).exists():
                    found.append(backup)
    return found


def _rmdir(directory: Path) -> bool:
    try:
        directory.rmdir()
    except OSError:  # not empty
        return False
    return True


def remove_empty_folders(repo: Repository) -> None:
    """The guest directories that no backup is left in (every backup deleted), then the
    kind and source directories left empty."""
    for source in sorted(p for p in repo.root.iterdir() if p.is_dir() and not p.name.startswith(".")):
        kinds = [source / kind for kind in KINDS if (source / kind).is_dir()]
        for kind in kinds:
            for guest in sorted(p for p in kind.iterdir() if p.is_dir()):
                _rmdir(guest)
            _rmdir(kind)
        if kinds:  # a source of ours (not a folder of another machine, in the older layout)
            _rmdir(source)


def mark(repo: Repository) -> tuple[set[bytes], int]:
    """Every chunk the backups use, and how many backups; GcStopped when one cannot be read."""
    marked: set[bytes] = set()
    problems = []
    backups = repo.scan_backups()
    for path, manifest, why in backups:
        name = path.replace("\\", "/")  # as backups are named everywhere
        if why:
            problems.append(f"{name}: {why}")
            continue
        for disk in manifest.get("disks") or []:
            try:
                digests, _ = disk_digests(repo.store, repo.root / path, disk)
            except Exception as exc:
                problems.append(f"{name}: disk {disk.get('key', '?')}: {exc or type(exc).__name__}")
                continue
            marked.update(digests)
    if problems:
        raise GcStopped("; ".join(problems))
    return marked, len(backups)


def collect(repo: Repository, dry_run: bool = False, cancel: threading.Event | None = None) -> GcResult:
    """The garbage collection of ``repo`` (the caller holds the run lock and claimed the
    folder, except for a dry run)."""
    result = GcResult(repo.cfg.name)
    unfinished = unfinished_backups(repo)
    result.unfinished = ["/".join(p.relative_to(repo.root).parts) for p in unfinished]
    try:
        marked, result.backups = mark(repo)
    except GcStopped as exc:
        result.error = f"stopped, nothing removed: {exc} (antigrafa delete removes a backup that cannot be read)"
        log.error("%s: garbage collection %s", repo.cfg.name, result.error)
        return result
    result.marked = len(marked)
    if not dry_run:
        left = repo.empty_trash()
        if left:
            log.info("%s: %d backup(s) of an interrupted deletion removed", repo.cfg.name, left)
        for directory, name in zip(unfinished, result.unfinished):
            shutil.rmtree(directory, ignore_errors=True)
            log.info("%s: unfinished backup %s removed (its run was stopped)", repo.cfg.name, name)
        remove_empty_folders(repo)
    for folder in sorted(p for p in repo.store.chunk_dir.iterdir() if p.is_dir()):
        for chunk in sorted(folder.iterdir()):
            if cancel is not None and cancel.is_set():
                result.cancelled = True
                log.warning("%s: garbage collection cancelled", repo.cfg.name)
                return result
            name = chunk.name
            if name.startswith(".") and name.endswith(".tmp"):  # a write interrupted
                if not dry_run:
                    chunk.unlink(missing_ok=True)
                result.temporary += 1
                continue
            if len(name) != 64 or not set(name) <= _HEX:  # not a chunk: never touched
                continue
            result.chunks += 1
            if bytes.fromhex(name) in marked:
                continue
            try:
                size = chunk.stat().st_size
                if not dry_run:
                    chunk.unlink()
            except FileNotFoundError:
                continue
            except OSError as exc:
                result.failed += 1
                log.error("%s: chunk %s not removed: %s", repo.cfg.name, name, exc)
                continue
            result.removed += 1
            result.removed_bytes += size
    if not dry_run:
        _remove_empty_chunk_folders(repo)
    return result


def _remove_empty_chunk_folders(repo: Repository) -> None:
    for folder in repo.store.chunk_dir.iterdir():
        if folder.is_dir():
            try:
                os.rmdir(folder)
            except OSError:  # not empty
                pass


def report_line(result: GcResult, dry_run: bool = False) -> str:
    if result.error and not result.chunks:
        return f"Garbage collection on {result.target}: {result.error}"
    verb = "would be removed" if dry_run else "removed"
    line = (f"Garbage collection on {result.target}: {result.removed} chunk(s) {verb} "
            f"({human_bytes(result.removed_bytes)}), {result.kept} kept for {result.backups} backup(s)")
    if result.unfinished:
        line += f"; {len(result.unfinished)} unfinished backup(s) {verb}"
    if result.temporary:
        line += f"; {result.temporary} temporary file(s) {verb}"
    if result.failed:
        line += f"; {result.failed} chunk(s) could not be removed"
    if result.cancelled:
        line += " (cancelled before the end)"
    return line


def summary(results: list[GcResult]) -> dict:
    """For the job's state."""
    errors = [f"{r.target}: {r.error}" for r in results if r.error]
    errors += [f"{r.target}: {r.failed} chunk(s) not removed" for r in results if r.failed]
    return {"removed": sum(r.removed for r in results), "removed_bytes": sum(r.removed_bytes for r in results),
            "kept": sum(r.kept for r in results), "error": "; ".join(errors)}


def collect_targets(cfg, targets: list[str], *, dry_run: bool = False,
                    cancel: threading.Event | None = None) -> list[GcResult]:
    """The garbage collection of each target (the caller holds the run lock, except for a
    dry run); a target that fails does not stop the others."""
    from .config import ConfigError
    from .operations import open_repository
    from .targets import TargetUnavailable

    results = []
    for name in targets:
        if cancel is not None and cancel.is_set():
            results.append(GcResult(name, cancelled=True, error="cancelled"))
            continue
        try:
            repo = open_repository(cfg, name, claim=not dry_run)
            result = collect(repo, dry_run=dry_run, cancel=cancel)
        except (ConfigError, TargetUnavailable, OSError) as exc:
            result = GcResult(name, error=str(exc) or type(exc).__name__)
            log.error("garbage collection on %s: %s", name, result.error)
        results.append(result)
        log.info("%s", report_line(result, dry_run))
    return results
