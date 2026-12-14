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
   writes. A dry run only counts them. A chunk in quarantine goes once no backup uses it,
   or once a backup stored it again.

``delete_and_free`` frees the space of a deletion at once (``antigrafa delete --gc``, the
box of the web page): only the chunks of the backups deleted are candidates, read before
they go; every backup left is then read as above, and a candidate is removed only when
none of them uses it. It needs no full sweep of the chunk store.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .index import MANIFEST_NAME
from .platforms.base import KINDS
from .progress import Progress, human_bytes, human_duration
from .restore import disk_digests
from .targets import Repository, write_json_file

log = logging.getLogger(__name__)

_HEX = set("0123456789abcdef")
LAST_FILE = "gc-last.json"  # in the scheduler's directory: the last garbage collection of each target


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
    quarantined: int = 0  # chunks in quarantine removed: unused, or stored again since
    quarantined_bytes: int = 0
    temporary: int = 0  # temporary files of interrupted writes removed
    unfinished: list[str] = field(default_factory=list)  # backup directories without a manifest
    failed: int = 0  # chunks that could not be removed
    cancelled: bool = False
    error: str = ""  # stopped before the sweep, or the target failed
    folders: int = 0  # chunk folders to sweep
    read_seconds: float = 0.0  # phase 1: every backup read (mark)
    sweep_seconds: float = 0.0  # phase 2: the chunk folders swept
    started: bool = False  # the backups were read (False: the target failed first)
    swept: bool = False  # the sweep started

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


def _task(progress: Progress | None, total: int, name: str):
    return progress.task(total, name=name) if progress is not None else None


def mark(repo: Repository, skip: frozenset[str] | set[str] = frozenset(),
         progress: Progress | None = None) -> tuple[set[bytes], int]:
    """Every chunk the backups use, and how many backups; GcStopped when one cannot be read.
    ``skip``: backups (named with "/") left out, as if deleted. ``progress``: a task
    "<target>: backups read", one item per backup."""
    marked: set[bytes] = set()
    problems = []
    backups = [b for b in repo.scan_backups() if b[0].replace("\\", "/") not in skip]
    task = _task(progress, len(backups), f"{repo.cfg.name}: backups read")
    try:
        for path, manifest, why in backups:
            _mark_one(repo, path, manifest, why, marked, problems)
            if task is not None:
                task.advance(1)
    finally:
        if task is not None:
            task.close()
    if problems:
        raise GcStopped("; ".join(problems))
    return marked, len(backups)


def _mark_one(repo: Repository, path: str, manifest: dict, why: str, marked: set[bytes], problems: list[str]) -> None:
    name = path.replace("\\", "/")  # as backups are named everywhere
    if why:
        problems.append(f"{name}: {why}")
        return
    for disk in manifest.get("disks") or []:
        try:
            digests, _ = disk_digests(repo.store, repo.root / path, disk)
        except Exception as exc:
            problems.append(f"{name}: disk {disk.get('key', '?')}: {exc or type(exc).__name__}")
            continue
        marked.update(digests)


def collect(repo: Repository, dry_run: bool = False, cancel: threading.Event | None = None,
            progress: Progress | None = None) -> GcResult:
    """The garbage collection of ``repo`` (the caller holds the run lock and claimed the
    folder, except for a dry run). ``progress``: the backups read, then the chunk folders
    swept (one item each)."""
    result = GcResult(repo.cfg.name)
    unfinished = unfinished_backups(repo)
    result.unfinished = ["/".join(p.relative_to(repo.root).parts) for p in unfinished]
    folders = sorted(p for p in repo.store.chunk_dir.iterdir() if p.is_dir() and p != repo.store.bad_dir)
    result.folders = len(folders)
    sweep = f"{repo.cfg.name}: chunk folders swept"
    if progress is not None:  # announced: the overall percentage spans both phases
        progress.expect(sweep, len(folders))
    start, result.started = time.monotonic(), True
    try:
        marked, result.backups = mark(repo, progress=progress)
    except GcStopped as exc:
        result.read_seconds = time.monotonic() - start
        if progress is not None:
            progress.drop_expected(sweep)
        result.error = f"stopped, nothing removed: {exc} (antigrafa delete removes a backup that cannot be read)"
        log.error("%s: garbage collection %s", repo.cfg.name, result.error)
        return result
    result.read_seconds = time.monotonic() - start
    result.marked = len(marked)
    start, result.swept = time.monotonic(), True
    try:
        _clean_and_sweep(repo, folders, marked, result, unfinished, dry_run, cancel, progress, sweep)
    finally:
        result.sweep_seconds = time.monotonic() - start
    return result


def _clean_and_sweep(repo: Repository, folders: list[Path], marked: set[bytes], result: GcResult,
                     unfinished: list[Path], dry_run: bool, cancel: threading.Event | None,
                     progress: Progress | None, sweep: str) -> None:
    """Phase 2: the trash, the unfinished backups, then every chunk folder."""
    if not dry_run:
        left = repo.empty_trash()
        if left:
            log.info("%s: %d backup(s) of an interrupted deletion removed", repo.cfg.name, left)
        for directory, name in zip(unfinished, result.unfinished):
            shutil.rmtree(directory, ignore_errors=True)
            log.info("%s: unfinished backup %s removed (its run was stopped)", repo.cfg.name, name)
        remove_empty_folders(repo)
    if progress is not None:
        progress.drop_expected(sweep)
    task = _task(progress, len(folders), sweep)
    try:
        for folder in folders:
            if not _sweep(repo, folder, marked, result, dry_run, cancel):
                return
            if task is not None:
                task.advance(1)
        _sweep_quarantine(repo, marked, result, dry_run)
    finally:
        if task is not None:
            task.close()
    if not dry_run:
        _remove_empty_chunk_folders(repo)


def _sweep(repo: Repository, folder: Path, marked: set[bytes], result: GcResult, dry_run: bool,
           cancel: threading.Event | None) -> bool:
    """The chunks of one folder of the store; False when cancelled."""
    for chunk in sorted(folder.iterdir()):
        if cancel is not None and cancel.is_set():
            result.cancelled = True
            log.warning("%s: garbage collection cancelled", repo.cfg.name)
            return False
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
    return True


def _sweep_quarantine(repo: Repository, marked: set[bytes], result: GcResult, dry_run: bool) -> None:
    for digest, path in sorted(repo.store.quarantined().items()):
        if digest in marked and not repo.store.has(digest):
            continue  # still needed: the next backup asks its source for it
        try:
            size = path.stat().st_size
            if not dry_run:
                path.unlink()
        except FileNotFoundError:
            continue
        except OSError as exc:
            result.failed += 1
            log.error("%s: %s not removed: %s", repo.cfg.name, path.name, exc)
            continue
        result.quarantined += 1
        result.quarantined_bytes += size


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
    if result.quarantined:
        line += f"; {result.quarantined} chunk(s) in quarantine {verb} ({human_bytes(result.quarantined_bytes)})"
    if result.temporary:
        line += f"; {result.temporary} temporary file(s) {verb}"
    if result.failed:
        line += f"; {result.failed} chunk(s) could not be removed"
    if result.cancelled:
        line += " (cancelled before the end)"
    return line


def report_lines(result: GcResult, dry_run: bool = False) -> list[str]:
    """What it did, then how long each phase took (when it started)."""
    return [report_line(result, dry_run)] + ([duration_line(result)] if result.started else [])


def duration_line(result: GcResult) -> str:
    """How long each phase took: 'Took 1m 05s on nas: 120 backup(s) read in 50s, 4096 chunk
    folder(s) swept in 15s'."""
    read = f"{result.backups} backup(s) read in {human_duration(result.read_seconds)}"
    if not result.swept:
        return f"Took {human_duration(result.read_seconds)} on {result.target}: {read}, stopped before the sweep"
    total = human_duration(result.read_seconds + result.sweep_seconds)
    return (f"Took {total} on {result.target}: {read}, {result.folders} chunk folder(s) swept in "
            f"{human_duration(result.sweep_seconds)}" + (" (cancelled)" if result.cancelled else ""))


def summary(results: list[GcResult]) -> dict:
    """For the job's state."""
    errors = [f"{r.target}: {r.error}" for r in results if r.error]
    errors += [f"{r.target}: {r.failed} chunk(s) not removed" for r in results if r.failed]
    return {"removed": sum(r.removed for r in results), "removed_bytes": sum(r.removed_bytes for r in results),
            "kept": sum(r.kept for r in results), "read_seconds": round(sum(r.read_seconds for r in results), 1),
            "sweep_seconds": round(sum(r.sweep_seconds for r in results), 1), "error": "; ".join(errors)}


def collect_targets(cfg, targets: list[str], *, dry_run: bool = False, cancel: threading.Event | None = None,
                    progress: Progress | None = None) -> list[GcResult]:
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
            result = collect(repo, dry_run=dry_run, cancel=cancel, progress=progress)
        except (ConfigError, TargetUnavailable, OSError) as exc:
            result = GcResult(name, error=str(exc) or type(exc).__name__)
            log.error("garbage collection on %s: %s", name, result.error)
        results.append(result)
        for line in report_lines(result, dry_run):
            log.info("%s", line)
        if not dry_run and result.started:
            record_last(cfg.scheduler.directory, result)
    return results


def last_collections(directory: Path) -> dict[str, dict]:
    """The last garbage collection of each target, by target name ({} when none ran)."""
    try:
        data = json.loads((Path(directory) / LAST_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        log.warning("%s cannot be read: %s", Path(directory) / LAST_FILE, exc)
        return {}
    return {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def record_last(directory: Path, result: GcResult) -> None:
    """Keep what the garbage collection of ``result.target`` did, for the web page (the
    caller holds the run lock); a file that cannot be written is only logged."""
    every = last_collections(directory)
    every[result.target] = {
        "finished": datetime.now(timezone.utc).isoformat(), "removed": result.removed,
        "removed_bytes": result.removed_bytes, "backups": result.backups, "cancelled": result.cancelled,
        "error": result.error, "read_seconds": round(result.read_seconds, 1),
        "sweep_seconds": round(result.sweep_seconds, 1)}
    try:
        Path(directory).mkdir(parents=True, exist_ok=True)
        write_json_file(Path(directory) / LAST_FILE, every)
    except OSError as exc:
        log.warning("the result of the garbage collection of %s not kept: %s", result.target, exc)


@dataclass
class FreeResult:
    """The space of a deletion freed (``delete_and_free``)."""

    target: str
    candidates: int = 0  # chunks of the backups deleted
    removed: int = 0  # (or that would be, dry run)
    removed_bytes: int = 0
    failed: int = 0  # could not be removed
    unknown: list[str] = field(default_factory=list)  # backups deleted whose chunks could not be read
    error: str = ""  # nothing removed: why

    @property
    def still_used(self) -> int:
        return self.candidates - self.removed - self.failed


def backup_chunks(repo: Repository, backup) -> set[bytes]:
    """Every chunk one backup (a ``cleanup.Backup``) uses; raises when it cannot be read."""
    if backup.unreadable:
        raise GcStopped(backup.unreadable)
    found: set[bytes] = set()
    for disk in backup.manifest.get("disks") or []:
        digests, _ = disk_digests(repo.store, repo.root / backup.path, disk)
        found.update(digests)
    return found


def delete_and_free(repo: Repository, chosen: list, *, by: str, user: str = "", dry_run: bool = False,
                    cancel: threading.Event | None = None, progress: Progress | None = None):
    """Delete ``chosen`` (``cleanup.Backup``), then remove the chunks only they used: the
    caller holds the run lock and claimed the folder. ``dry_run``: nothing deleted, what
    would be freed counted (no lock needed). Returns (``cleanup.DeleteResult`` or None for
    a dry run, ``FreeResult``). A deletion cancelled frees nothing: a garbage collection will.
    ``progress``: the backups left read, then the chunks of the deleted ones checked."""
    from .cleanup import delete_backups

    freed = FreeResult(repo.cfg.name)
    chunks: dict[str, set[bytes]] = {}
    for backup in chosen:
        try:
            chunks[backup.path] = backup_chunks(repo, backup)
        except Exception as exc:  # its chunks are left to a garbage collection
            freed.unknown.append(backup.path)
            log.warning("%s: chunks of %s unknown, left to a garbage collection: %s", repo.cfg.name, backup.path,
                        exc or type(exc).__name__)
    deleted = None
    if dry_run:
        gone = [b.path for b in chosen]
    else:
        deleted = delete_backups(repo, chosen, by=by, user=user, cancel=cancel)
        gone = [b.path for b in deleted.deleted]
        if cancel is not None and cancel.is_set():
            freed.error = "cancelled: the space is freed by the next garbage collection"
            return deleted, freed
    candidates = set().union(*(chunks[path] for path in gone if path in chunks))
    freed.unknown = [path for path in freed.unknown if path in gone]
    freed.candidates = len(candidates)
    if not candidates:
        return deleted, freed
    check = f"{repo.cfg.name}: chunks of the deleted backups"
    if progress is not None:
        progress.expect(check, len(candidates))
    try:
        marked, _ = mark(repo, skip=set(gone) if dry_run else frozenset(), progress=progress)
    except GcStopped as exc:
        if progress is not None:
            progress.drop_expected(check)
        freed.error = (f"no chunk removed, a backup left cannot be read: {exc} "
                       "(antigrafa delete removes a backup that cannot be read)")
        log.error("%s: %s", repo.cfg.name, freed.error)
        return deleted, freed
    if progress is not None:
        progress.drop_expected(check)
    task = _task(progress, len(candidates), check)
    try:
        for digest in sorted(candidates):
            if digest not in marked:
                _free(repo, digest, freed, dry_run)
            if task is not None:
                task.advance(1)
    finally:
        if task is not None:
            task.close()
    log.info("%s", free_line(freed, dry_run))
    return deleted, freed


def _free(repo: Repository, digest: bytes, freed: FreeResult, dry_run: bool) -> None:
    path = repo.store.path_for(digest)
    try:
        size = path.stat().st_size
        if not dry_run:
            path.unlink()
    except FileNotFoundError:  # already gone
        return
    except OSError as exc:
        freed.failed += 1
        log.error("%s: chunk %s not removed: %s", repo.cfg.name, digest.hex(), exc)
        return
    freed.removed += 1
    freed.removed_bytes += size


def free_line(freed: FreeResult, dry_run: bool = False) -> str:
    if freed.error:
        return f"Space on {freed.target} not freed: {freed.error}"
    verb = "would be removed" if dry_run else "removed"
    line = (f"Space freed on {freed.target}: {freed.removed} chunk(s) {verb} ({human_bytes(freed.removed_bytes)}), "
            f"{freed.still_used} still used by other backups")
    if freed.failed:
        line += f"; {freed.failed} chunk(s) could not be removed"
    if freed.unknown:
        line += f"; the chunks of {len(freed.unknown)} unreadable backup(s) are left to a garbage collection"
    return line
