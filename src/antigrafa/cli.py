"""Command-line interface."""

from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import operations
from .catalog import CatalogCorrupted
from .chunkstore import ChunkCorrupted
from .config import Config, ConfigError, default_config_path, load_config
from .index import IndexCorrupted, read_dynamic_index, read_index
from .pipeline import READ_AHEAD, in_order, restore_stream
from .operations import new_data_line, open_platform, open_repository, report_lines, select_guests
from .platforms.base import AccessDenied, PlatformError
from .progress import Progress, ProgressLogHandler, human_bytes
from .restore import FilesDisk, disk_digests
from .ssh import RemoteCommandError
from .tarstream import TarError
from .cleanup import RunBusy
from .runlock import RunCancelled
from .targets import (BackupNotFound, LockUnreadable, ManifestUnreadable, Repository, TargetUnavailable,
                      backup_manifest, backup_time, backup_uuid, lock_end)

log = logging.getLogger("antigrafa")


# -q: -1, default: 0, -v: 1, -vv: 2
LOG_LEVELS = {-1: logging.WARNING, 0: logging.INFO, 1: logging.DEBUG}
LOG_FORMAT = "%(asctime)s %(levelname)-7s %(message)s"
# -vv: milliseconds, thread (one per guest backed up in parallel) and module
LOG_FORMAT_DETAILED = "%(asctime)s.%(msecs)03d %(levelname)-7s [%(threadName)s] %(name)s: %(message)s"


def cmd_guests(cfg: Config, args) -> int:
    platform = open_platform(cfg, args.source)
    guests = platform.guests()
    if not guests:
        platform.check_access([])  # nothing visible: no guest, or no right?
    for g in guests:
        print(f"{g.id:>6}  {g.kind:<3} {g.host:<12} {g.status:<8} {g.name}")
    return 0


@contextmanager
def _run_lock(cfg: Config, info: dict) -> Iterator[None]:
    """The run lock, waiting for its turn: a backup or a restore for one of the
    ``max_parallel_jobs`` run slots; a deletion, a prune or a garbage collection until no
    backup or restore runs anywhere (the scheduler, the web page, another command), so that
    it never removes a chunk a run is writing or reading. Ctrl+C gives up."""
    import threading

    from .runlock import EXCLUSIVE, describe, for_run

    what = info["what"]
    lock = for_run(cfg.scheduler.directory, what, cfg.tuning.max_parallel_jobs)

    def waiting(holder) -> None:
        if holder and holder.get("id"):  # a run before it in the queue
            log.info("waiting in the queue, after %s (Ctrl+C to give up)", describe(holder))
        elif what in EXCLUSIVE:
            log.info("waiting until no backup or restore runs (now: %s; Ctrl+C to give up)", describe(holder))
        else:
            log.info("waiting for %s to end", describe(holder))

    try:
        lock.acquire({"by": "cli", **info}, threading.Event(), on_wait=waiting)
    except OSError as exc:
        raise ConfigError(f"cannot take the run lock in {cfg.scheduler.directory}: {exc}") from None
    try:
        yield
    finally:
        lock.release()


def cmd_backup(cfg: Config, args) -> int:
    from .jobs import BackupRunner
    from .runlock import locks_dir

    platform = open_platform(cfg, args.source)
    guests = select_guests(platform.guests(), args.guest, args.all, args.exclude)
    # Every right checked before the first snapshot: missing one stops everything
    platform.check_access(guests)

    progress = args.progress_bar
    with _run_lock(cfg, {"what": "backup"}):
        repo = open_repository(cfg, args.target, claim=True)
        runner = BackupRunner(cfg.tuning, platform, repo, progress=progress, full_read=args.full_read,
                              locks=locks_dir(cfg.scheduler.directory))
        started = datetime.now().astimezone()
        start = time.monotonic()
        try:
            results = runner.run(guests)
        finally:
            runner.close()
            progress.finish()
        elapsed = time.monotonic() - start

    _backup_report(results, started, elapsed)
    new_data = new_data_line(runner.controller.stats())
    if new_data:
        print(new_data)
    return 0 if all(r.ok for r in results) else 1


PHASE_LABELS = operations.PHASE_LABELS
_secs = operations.secs


def _backup_report(results, started: datetime, elapsed: float) -> None:
    print("\n".join(report_lines(results, started, elapsed)))


def _locked_until(name: str, days: int) -> str:
    """'locked until 2027-06-03 02:00 UTC' while the retention lock keeps backup ``name``."""
    end = lock_end(backup_time(Path(name).name), days)
    return f"locked until {end:%Y-%m-%d %H:%M} UTC" if end and datetime.now(timezone.utc) < end else ""


def _lock_days(repo) -> int:
    """The retention lock of ``repo``, to show it; one that cannot be read is logged (only
    deleting needs it, and refuses)."""
    try:
        return repo.lock_days()
    except LockUnreadable as exc:
        log.error("%s", exc)
        return 0


def cmd_list(cfg: Config, args) -> int:
    repo = open_repository(cfg, args.target)
    days = _lock_days(repo)
    for path, m, unreadable in repo.scan_backups():
        protected = "  protected" if repo.is_protected(repo.root / path) else ""
        locked = _locked_until(path, days)
        protected += f"  {locked}" if locked else ""
        uuid = backup_uuid(path, m)
        if unreadable:  # listed all the same: deleted by its name
            print(f"{path:<48} {uuid}  {unreadable}{protected}")
            continue
        disks = m.get("disks") or []
        total = sum(d.get("size", 0) for d in disks)
        name = (m.get("guest") or {}).get("name", "")
        print(f"{path:<48} {uuid}  {name:<20} {len(disks)} disk(s)  {human_bytes(total)}{protected}")
    return 0


def _confirm(question: str) -> bool:
    if not sys.stdin.isatty():
        raise ConfigError("no terminal to confirm on: add --yes")
    return input(f"{question} [y/N] ").strip().lower() in ("y", "yes", "o", "oui")


def cmd_delete(cfg: Config, args) -> int:
    from . import cleanup, garbage

    repo = open_repository(cfg, args.target)
    before = cleanup.parse_before(args.before) if args.before else None
    if before is not None and not args.guest:
        raise ConfigError("--before only applies with --guest")
    selection = cleanup.select_backups(cleanup.list_backups(repo), args.backups, args.guest or (),
                                       args.source, before)
    for b in selection.protected:
        print(f"kept (protected)  {b.path}  {b.label}")
    for b in selection.locked:
        print(f"kept (locked until {cleanup.locked_text(b)})  {b.path}  {b.label}")
    if not selection.chosen:
        print("no backup to delete")
        return 0
    for b in selection.chosen:
        print(f"{b.path:<48} {b.label:<24} {human_bytes(b.size)}")
    for warning in selection.warnings:
        log.warning("%s", warning)
    count = len(selection.chosen)
    if args.dry_run:
        if args.gc:
            progress = _items(args.progress_bar, "free")
            _, freed = garbage.delete_and_free(repo, selection.chosen, by="the command line", dry_run=True,
                                               progress=progress)
            progress.finish()
            print(garbage.free_line(freed, dry_run=True))
        print(f"dry run: {count} backup(s) would be deleted, nothing changed")
        return 0
    if not args.yes and not _confirm(f"Delete these {count} backup(s) from {repo.cfg.name}?"):
        print("nothing deleted")
        return 1
    with _run_lock(cfg, {"what": "deletion"}):
        repo.claim(operations.machine_id(cfg))  # the paths stay the same if the folder moves
        if args.gc:
            progress = _items(args.progress_bar, "free")
            result, freed = garbage.delete_and_free(repo, selection.chosen, by="the command line",
                                                    progress=progress)
            progress.finish()
        else:
            result, freed = cleanup.delete_backups(repo, selection.chosen, by="the command line"), None
    print(f"{len(result.deleted)} backup(s) deleted"
          + (f", {len(result.failed)} failed" if result.failed else "")
          + ("" if freed else "; antigrafa gc frees the space of the chunks no backup uses any more"))
    if freed:
        print(garbage.free_line(freed))
    return 1 if result.failed or (freed and (freed.error or freed.failed)) else 0


def cmd_prune(cfg: Config, args) -> int:
    from . import prune

    scope = prune.jobs_in_scope(cfg, args.job)
    targets = prune.targets_of(cfg, scope, args.target)
    if not scope:
        print("no enabled backup job has a retention (keep_last, keep_daily...): nothing to do")
        return 0
    if not targets:
        print(f"no backup job with a retention backs up to {args.target}: nothing to do")
        return 0
    preview = prune.prune(cfg, scope, targets, by="the command line", dry_run=True)
    for outcome in preview:
        _print_prune_plan(outcome)
    print()
    for line in prune.report_lines(preview, dry_run=True):
        print(line)
    count = sum(len(o.remove) for o in preview)
    failed = any(o.error for o in preview)
    if args.dry_run or not count:
        if args.dry_run:
            print("dry run: nothing changed")
        return 1 if failed else 0
    if not args.yes and not _confirm(f"Delete these {count} backup(s)?"):
        print("nothing deleted")
        return 1
    # Planned again under the lock: what changed since the preview is taken into account
    with _run_lock(cfg, {"what": "prune"}):
        outcomes = prune.prune(cfg, scope, targets, by="the command line")
    for line in prune.report_lines(outcomes):
        print(line)
    print("antigrafa gc frees the space of the chunks no backup uses any more")
    return 1 if prune.summary(outcomes)["error"] else 0


def _print_prune_plan(outcome) -> None:
    for g in outcome.guests:
        print()
        print(f"{outcome.target}: {g.label} (jobs {', '.join(g.jobs)}): "
              f"{len(g.remove)} to delete, {len(g.keep)} kept")
        rows = [(b, why) for b, why in g.keep] + [(b, "") for b in g.remove]
        for b, why in sorted(rows, key=lambda row: row[0].time, reverse=True):
            print(f"  {'keep  ' if why else 'DELETE'}  {b.path:<48} {why}")


def _items(progress: Progress, label: str) -> Progress:
    """The progress bar counting items (backups read, chunk folders...), not bytes."""
    progress.unit = "items"
    progress.label = label
    return progress


def cmd_gc(cfg: Config, args) -> int:
    from . import garbage

    targets = [cfg.target(args.target).name] if args.target else sorted(cfg.targets)
    progress = _items(args.progress_bar, "gc")
    if args.dry_run:
        results = garbage.collect_targets(cfg, targets, dry_run=True, progress=progress)
    else:
        with _run_lock(cfg, {"what": "garbage collection"}):
            results = garbage.collect_targets(cfg, targets, progress=progress)
    progress.finish()
    for result in results:
        lines = garbage.report_lines(result, dry_run=args.dry_run)
        print(lines[0])
        for name in result.unfinished:
            print(f"  unfinished backup {'to remove' if args.dry_run else 'removed'}: {name}")
        for line in lines[1:]:
            print(line)
    if args.dry_run:
        print("dry run: nothing changed")
    return 1 if garbage.summary(results)["error"] else 0


def cmd_snapshots(cfg: Config, args) -> int:
    from . import snapshots

    if args.all and (args.guest or args.leftovers):
        raise ConfigError("--all is every snapshot of this server: not with --guest or --leftovers")
    scope = snapshots.Scope(args.leftovers, tuple(args.guest or ()), every=args.all) if args.delete else None
    # A guest id may exist in several sources: --guest needs --source then
    names = [args.source] if args.source or args.guest or not cfg.sources else sorted(cfg.sources)
    incomplete = False
    plans = []
    for name in names:
        platform = open_platform(cfg, name)
        if len(names) > 1:
            print(f"Source {name}:")
        entries, problems = snapshots.survey(cfg, platform, args.guest)
        for problem in problems:
            incomplete = True
            log.warning("%s", problem)
        _print_snapshots(entries, problems, args)
        if scope is not None:
            chosen, kept = snapshots.choose(entries, scope)
            for line in kept:
                log.warning("not deleted: %s", line)
            plans.append((platform, chosen))
    if scope is None:
        return 1 if incomplete else 0

    total = sum(len(chosen) for _, chosen in plans)
    if not total and not args.all:
        print("nothing to delete")
        return 1 if incomplete else 0
    _print_deletion(plans, total)
    if args.dry_run:
        print("dry run: nothing changed")
        return 1 if incomplete else 0
    if total and not args.yes and not _confirm(f"Delete these {total} snapshot(s)?"):
        print("nothing deleted")
        return 1
    with _run_lock(cfg, {"what": "snapshot deletion"}):
        done = [(platform.name, snapshots.remove(cfg, platform, scope, chosen)) for platform, chosen in plans]
    deleted_all = _report_deletion(done)
    if args.all:
        return 0 if _report_retired(done) else 1
    return 0 if deleted_all and not incomplete else 1


def _print_snapshots(entries, problems, args) -> None:
    from . import snapshots

    shown, what = entries, ""
    if args.all:
        shown, what = [e for e in entries if e.ours], " of this server"
    elif args.leftovers:
        shown, what = [e for e in entries if e.ours and e.state != snapshots.BASE], " left over"
    for e in shown:
        _print_snapshot(e)
    if not shown:
        print(f"no Antigrafa snapshot{what} on the nodes" + (" looked at" if problems else ""))


def _print_deletion(plans, total: int) -> None:
    from . import snapshots

    print()
    print(f"To delete: {total} snapshot(s)")
    for _, chosen in plans:
        for e in chosen:
            print(f"  {e.snapshot.host}: {e.snapshot.path}")
    bases = sum(e.state == snapshots.BASE for _, chosen in plans for e in chosen)
    if bases:
        print(f"{bases} of them: base of a next backup, which will read the whole disk once")


def _report_deletion(done) -> bool:
    """True when nothing failed."""
    failed, changed = sum(len(r.failed) for _, r in done), sum(r.changed for _, r in done)
    print(f"{sum(len(r.deleted) for _, r in done)} snapshot(s) deleted" + (f", {failed} failed" if failed else "")
          + (f", {changed} changed meanwhile and left alone" if changed else ""))
    return not failed


def _report_retired(done) -> bool:
    """``--all``: True when nothing of this server is left on any source."""
    from . import snapshots

    for name, removal in done:
        for line in snapshots.retired_lines(name, removal):
            print(line)
    complete = all(removal.complete for _, removal in done)
    if complete:
        print("Stop the jobs of this server before you retire it: its next backup would make new snapshots.")
    return complete


def _print_snapshot(e) -> None:
    s = e.snapshot
    guest = s.guest.label if s.guest else f"guest {s.guest_id}"
    used = human_bytes(s.used) if s.used is not None else "-"
    print(f"{guest:<28} {s.host:<10} {s.storage:<8} {e.age():>6} {used:>10}  {s.path}")
    print(f"    {e.why}" + (f"; guest locked ({s.lock})" if s.lock else ""))


def cmd_protect(cfg: Config, args) -> int:
    repo = open_repository(cfg, args.target)
    days = _lock_days(repo)
    for name in args.backups:
        try:
            name = repo.find_backup(name)
            changed = repo.protect(name, args.protected)
        except (BackupNotFound, ValueError) as exc:
            raise ConfigError(str(exc)) from None
        state = "protected" if args.protected else "no longer protected"
        locked = "" if args.protected else _locked_until(name, days)
        print((f"{name}: {state}" if changed else f"{name}: already {state}")
              + (f", but {locked} by the retention lock" if locked else ""))
    return 0


def cmd_verify(cfg: Config, args) -> int:
    repo = open_repository(cfg, args.target)
    snaps = [repo.find_backup(args.snapshot)] if args.snapshot else [p for p, _, _ in repo.scan_backups()]
    # Indexes first (small): the number of distinct chunks gives the progress total
    # A "files" disk: its catalog's chunks, then those it points to, read here (they are
    # checked again below); a catalog that cannot be read is an error of that backup
    plan = []
    for snap in snaps:
        snap_dir = repo.resolve(snap)
        digests: list[bytes] = []
        ends: list[tuple[bytes, int]] = []
        try:
            m = backup_manifest(snap_dir)
        except ManifestUnreadable as exc:  # an error of this backup, the others still checked
            log.error("%s: %s", snap, exc)
            plan.append((snap, digests, ends, str(exc)))
            continue
        problem = ""
        for d in m.get("disks") or []:
            try:
                disk, disk_ends = disk_digests(repo.store, snap_dir, d)
            except Exception as exc:
                what = "catalog" if d.get("format") == "files" else "index"
                problem = f"{d.get('key')}: {what} unreadable: {exc or type(exc).__name__}"
                log.error("%s: %s", snap, problem)
                digests += _catalog_chunks(snap_dir, d)  # which of them is damaged
                continue
            digests += disk
            ends += disk_ends
        plan.append((snap, digests, ends, problem))
    progress = args.progress_bar
    progress.unit = "chunks"
    # Sorted: chunks of the same directory are read together
    unique = sorted({digest for _, digests, _, _ in plan for digest in digests})

    def check(digest: bytes) -> tuple[str, int]:
        try:
            return "", len(repo.store.read(digest))
        except Exception as exc:
            return str(exc) or type(exc).__name__, 0

    errors: dict[bytes, str] = {}
    lengths: dict[bytes, int] = {}
    jobs = max(1, args.jobs)
    with progress.task(len(unique)) as task, ThreadPoolExecutor(jobs, thread_name_prefix="verify") as pool:
        for digest, (error, length) in zip(unique, in_order(pool, check, unique, jobs * READ_AHEAD)):
            if error:
                errors[digest] = error
            lengths[digest] = length
            task.advance(1)
    bad = 0
    for snap, digests, ends, problem in plan:
        damaged = [d for d in digests if d in errors]
        for digest in dict.fromkeys(damaged):
            log.error("%s: chunk %s: %s", snap, digest.hex(), errors[digest])
        short = {d for d, end in ends if d not in errors and end > lengths[d]}
        for digest in short:
            log.error("%s: chunk %s: shorter than a file piece it holds", snap, digest.hex())
        found = [f"{len(damaged)} bad chunks"] if damaged else []
        found += [f"{len(short)} chunks too short"] if short else []
        found += [problem] if problem else []
        with progress.paused():
            print(f"{'ERROR' if found else 'OK   '} {snap}" + (f" ({', '.join(found)})" if found else ""))
        bad += len(found)
    progress.finish()
    if errors:
        _quarantine(cfg, repo, sorted(errors))
    return 1 if bad else 0


def _catalog_chunks(snap_dir: Path, disk: dict) -> list[bytes]:
    """The chunks of the catalog itself ([]: not a "files" disk, or its index is unreadable)."""
    if disk.get("format") != "files":
        return []
    try:
        return [digest for _, digest in read_dynamic_index(snap_dir / disk["index"])[1]]
    except (OSError, ValueError, KeyError, IndexCorrupted):
        return []


def _quarantine(cfg: Config, repo: Repository, digests: list[bytes]) -> None:
    """The bad chunks out of the way: the next backup that has their data stores them again."""
    try:
        owner = repo.owner()
        if owner is not None and owner != operations.machine_id(cfg):
            log.warning("%s belongs to another Antigrafa machine: its damaged chunks are left in place", repo.root)
            return
        moved = sum(repo.store.quarantine(digest) for digest in digests)
    except (OSError, ValueError, ConfigError) as exc:
        log.error("the damaged chunks cannot be put in quarantine: %s", exc)
        return
    if moved:
        print(f"{moved} bad chunk(s) in quarantine ({repo.store.bad_dir}): the next backup of each guest "
              "stores again those it still has, then run verify again")
    if moved < len(digests):
        log.warning("%d chunk(s) left in place: good when read again, or not readable", len(digests) - moved)


class RestoreFailed(Exception):
    pass


def cmd_restore(cfg: Config, args) -> int:
    with _run_lock(cfg, {"what": "restore"}):
        try:
            return _restore_disk(cfg, args)
        except (OSError, ChunkCorrupted, IndexCorrupted, CatalogCorrupted, TarError) as exc:
            raise RestoreFailed(_restore_error(exc, args.output)) from exc


def _restore_error(exc: Exception, output: str) -> str:
    """One line on what stopped the restore, without a traceback."""
    if isinstance(exc, ChunkCorrupted):
        return f"a chunk of the backup is damaged ({exc}); antigrafa verify lists the backups it touches"
    if not isinstance(exc, OSError):
        return f"backup unreadable: {exc}"
    if isinstance(exc, FileExistsError):
        return f"{output}: already exists, never overwritten"
    name = exc.filename
    if name is None or os.fspath(name) == os.fspath(output):
        return f"{output}: {exc.strerror or exc}"
    if isinstance(exc, FileNotFoundError) and ".chunks" in Path(name).parts:
        return f"chunk {Path(name).name} missing from the target; antigrafa verify lists the backups it touches"
    return f"{name}: {exc.strerror or exc}"


@contextmanager
def _new_file(path: str) -> Iterator:
    """The output file, created (an existing file is never overwritten), and removed
    when the restore fails: a partial file is never left for a restored one."""
    out = open(path, "xb")
    try:
        with out:
            yield out
    except BaseException:
        try:
            os.unlink(path)
        except OSError as exc:
            log.warning("%s: partial file not removed: %s", path, exc.strerror or exc)
        else:
            log.info("%s: partial file removed", path)
        raise


def _restore_disk(cfg: Config, args) -> int:
    repo = open_repository(cfg, args.target)
    snap_dir = repo.backup_dir(repo.find_backup(args.snapshot))
    m = backup_manifest(snap_dir)
    disk = next((d for d in m["disks"] if d["key"] == args.disk), None)
    if disk is None:
        raise ConfigError(f"no disk {args.disk}; available: {', '.join(d['key'] for d in m['disks'])}")
    if disk.get("format") == "files":
        return _restore_files(repo, snap_dir, disk, args)
    if args.path:
        raise ConfigError(f"--path: {args.disk} is a {disk.get('format', 'raw')} disk, not backed up file by file")
    size, chunk_size, digests = read_index(snap_dir / disk["index"])
    progress = args.progress_bar
    task = progress.task(size, name=args.disk)
    with _new_file(args.output) as out, task:
        restore_stream(repo.store, digests, out, size, on_chunk=task.advance, workers=args.jobs, chunk_size=chunk_size)
    progress.finish()
    print(f"{args.output}: {human_bytes(size)} restored ({disk['format']})")
    return 0


def _restore_files(repo, snap_dir, disk: dict, args) -> int:
    """A disk backed up file by file, as a tar archive (all of it, or one path in it)."""
    import os

    _, catalog = read_dynamic_index(snap_dir / disk["index"])
    path = os.fsencode(args.path.strip("/")) if args.path else b""
    files = FilesDisk(repo.store, disk, catalog, path)
    if path and not any(True for _ in files.entries()):
        raise ConfigError(f"{args.path}: not in {args.disk}")
    progress = args.progress_bar
    written = 0
    with _new_file(args.output) as out, progress.task(None if path else files.size, name=args.disk,
                                                       approximate=True) as task:
        for piece in files.chunks():
            out.write(piece)
            written += len(piece)
            task.advance(len(piece))
    progress.finish()
    what = f"{args.path} from {args.disk}" if path else args.disk
    print(f"{args.output}: {what} restored as a tar archive ({human_bytes(written)}); extract it with "
          "tar --numeric-owner --xattrs --xattrs-include='*' --acls -xpf")
    return 0


def _ask_guest_id(default: str, ask=input) -> str:
    """The id to restore as: asked on a terminal, the original one by default."""
    if not sys.stdin.isatty():
        return default
    answer = ask(f"Restore as guest id [{default}]: ").strip()
    return answer or default


def cmd_restore_guest(cfg: Config, args) -> int:
    from .platforms.base import RestoreRequest
    from .restore import restore_guest
    from .runlock import locks_dir

    repo = open_repository(cfg, args.target)
    backup = repo.find_backup(args.backup)
    manifest = backup_manifest(repo.backup_dir(backup))
    original = str((manifest.get("guest") or {}).get("id", ""))
    guest_id = args.id or _ask_guest_id(original)
    platform = open_platform(cfg, args.source or manifest.get("source"))
    request = RestoreRequest(guest_id=guest_id, host=args.host or "", storage=args.storage or "",
                             overwrite=args.overwrite, disk_only=args.disk_only, stop=args.stop or "",
                             start=args.start)
    progress = args.progress_bar
    try:
        with _run_lock(cfg, {"what": "restore"}):
            done = restore_guest(platform, repo, backup, request, progress, jobs=args.jobs,
                                 locks=locks_dir(cfg.scheduler.directory))
    finally:
        progress.finish()
    print(done)
    return 0


WEB_MISSING ="the web interface needs its extra dependencies: pip install 'antigrafa[web]'"


def _web(module: str):
    """A module of the web interface, or a clear error when Django & co. are missing."""
    import importlib

    try:
        return importlib.import_module(f"antigrafa.web.{module}")
    except ImportError as exc:
        if exc.name and exc.name.split(".")[0] in ("django", "cheroot", "cryptography"):
            raise ConfigError(WEB_MISSING) from None
        raise


def cmd_web_serve(cfg: Config, args) -> int:
    return _web("server").serve(cfg, args.config)


def _read_password(args) -> str:
    if args.password_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    import getpass

    password = getpass.getpass(f"Password for {args.name}: ")
    if getpass.getpass("Again: ") != password:
        raise ConfigError("the two passwords differ")
    return password


def cmd_web_adduser(cfg: Config, args) -> int:
    server = _web("server")
    created = server.add_user(cfg, args.config, args.name, _read_password(args))
    print(f"user {args.name} {'created' if created else 'updated (new password)'}")
    return 0


def cmd_web_deluser(cfg: Config, args) -> int:
    if not _web("server").remove_user(cfg, args.config, args.name):
        raise ConfigError(f"no user {args.name}")
    print(f"user {args.name} removed")
    return 0


def cmd_scheduler(cfg: Config, args) -> int:
    import signal
    import threading

    from .scheduler import Scheduler

    scheduler = Scheduler(args.config)
    previous = None
    if threading.current_thread() is threading.main_thread() and hasattr(signal, "SIGTERM"):
        # systemd stops services with SIGTERM: stop like Ctrl+C, the running backup cleaned up
        previous = signal.signal(signal.SIGTERM, _interrupt)
    try:
        return scheduler.serve()
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)


def _interrupt(signum, frame) -> None:
    raise KeyboardInterrupt


def _when(text: str | None) -> str:
    if not text:
        return "-"
    return datetime.fromisoformat(text).astimezone().strftime("%Y-%m-%d %H:%M")


def cmd_job_list(cfg: Config, args) -> int:
    if cfg.jobs:
        _print_jobs(cfg)
    else:
        print("no job configured ([job.<name>] sections)")
    return 0


def _print_jobs(cfg: Config) -> None:
    from .scheduler import job_summaries, scheduler_status

    status = scheduler_status(cfg.scheduler.directory)
    if status["alive"]:
        print(f"scheduler: running since {_when(status['started'])} (pid {status['pid']})"
              + (f", running {', '.join(status['running'])}" if status["running"] else "")
              + (f", queue: {', '.join(status['queue'])}" if status["queue"] else ""))
    else:
        print("scheduler: not running (antigrafa scheduler): jobs only run with it")
    for job in job_summaries(cfg):
        last = job["last"]
        if last:
            if last.get("kind") == "prune":
                outcome = (f"{last['state']} {_when(last['started'])}, {last.get('deleted', 0)} deleted, "
                           f"{last.get('kept', 0)} kept")
            elif last.get("kind") == "gc":
                outcome = (f"{last['state']} {_when(last['started'])}, {last.get('removed', 0)} chunk(s) removed "
                           f"({human_bytes(last.get('removed_bytes', 0))})")
            else:
                outcome = f"{last['state']} {_when(last['started'])}, {last['guests_ok']}/{last['guests_total']} OK"
            if last.get("error"):
                outcome += f": {last['error']}"
        else:
            outcome = "never ran"
        print()
        print(f"{job['name']}{'' if job['enabled'] else ' (disabled)'}")
        print(f"  what:  {job['what']}")
        if job["retention"]:
            pruned_by = (f"; applied by {', '.join(job['pruned_by'])}" if job["pruned_by"]
                         else "; no prune job applies it (antigrafa prune does)")
            print(f"  keep:  {job['retention']}{pruned_by}")
        print(f"  when:  {job['schedule']}")
        print(f"  next:  {_when(job['next']) if job['enabled'] else '-'}")
        print(f"  last:  {outcome}")


def cmd_job_run(cfg: Config, args) -> int:
    import threading

    from .liverun import LiveRun
    from .runlock import describe, for_run
    from .scheduler import execute_job

    job = cfg.jobs.get(args.name)
    if job is None:
        raise ConfigError(f"unknown job {args.name} ({', '.join(sorted(cfg.jobs)) or 'none configured'})")
    lock = for_run(cfg.scheduler.directory, job.type, cfg.tuning.max_parallel_jobs)
    stop = threading.Event()
    try:
        lock.acquire({"by": "cli", "job": job.name, "what": job.type}, stop,
                     on_wait=lambda holder: log.info("waiting for %s to end", describe(holder)))
    except OSError as exc:
        raise ConfigError(f"cannot take the run lock in {cfg.scheduler.directory}: {exc}") from None
    progress = args.progress_bar
    try:
        # Followed on the web page too, which may cancel it
        with LiveRun(cfg.scheduler.directory, job.name, by="cli", progress=progress) as live:
            result, _ = execute_job(cfg, job, by="cli", progress=progress, cancel=live.cancel, live=live)
    finally:
        progress.finish()
        lock.release()
    return 0 if result["state"] == "ok" else 1


def _open_log_file(cfg: Config) -> logging.Handler | None:
    """The [log] file on the root logger; None when disabled or not writable."""
    from .logfile import ArchivingFileHandler

    if not cfg.log.enabled:
        return None
    try:
        handler = ArchivingFileHandler(
            cfg.log.path, cfg.log.max_bytes, cfg.log.max_archives, cfg.log.compression, cfg.log.compression_level
        )
        handler.check()  # fails here, not on the first record
    except OSError as exc:
        # A user without the rights of the service account: the terminal still has it all
        log.warning("no log file (%s): %s", cfg.log.path, exc)
        return None
    logging.getLogger().addHandler(handler)
    log.debug("log file: %s", cfg.log.path)
    if handler.warning:  # rar or 7z missing: on the terminal and in the file
        log.warning("log file: %s", handler.warning)
    return handler


BACKUP_HELP = "its name (e.g. cluster1/vm/100/2026-11-17T22-30-00Z) or its UUID, as 'list' shows them"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="antigrafa", description="Backups for virtual machines and containers")
    p.add_argument("-c", "--config", default=default_config_path(), help="default: %(default)s")
    talk = p.add_mutually_exclusive_group()
    talk.add_argument(
        "-v", "--verbose", action="count", default=0, help="more details: -v debug, -vv also threads and milliseconds"
    )
    talk.add_argument("-q", "--quiet", action="store_true", help="only warnings and errors")
    p.add_argument(
        "--progress",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="progress line on the terminal (default: shown when the output is a terminal, never with -q)",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("guests", help="list the VMs and containers of a source")
    g.add_argument("--source", help="name of a [source.<name>] section")
    g.set_defaults(func=cmd_guests)

    b = sub.add_parser("backup", help="back up guests")
    b.add_argument("--source", help="name of a [source.<name>] section")
    b.add_argument("--all", action="store_true", help="every guest of the source")
    b.add_argument("--guest", nargs="+", metavar="ID", help="guest ids, as shown by 'guests'")
    b.add_argument("--exclude", nargs="+", metavar="ID")
    b.add_argument("--target")
    b.add_argument("--full-read", action="store_true",
                   help='containers backed up file by file (container_format = "files"): read every file again')
    b.set_defaults(func=cmd_backup)

    sn = sub.add_parser("snapshots", help="Antigrafa snapshots kept or left over on the sources: "
                                          "list or delete them")
    sn.add_argument("--source", help="name of a [source.<name>] section")
    sn.add_argument("--guest", nargs="+", metavar="ID", help="only those of these guests")
    sn.add_argument("--leftovers", action="store_true", help="only those no backup uses")
    sn.add_argument("--all", action="store_true",
                    help="every snapshot of this server, on every source: with --delete, before it is retired")
    sn.add_argument("--delete", action="store_true",
                    help="delete them, never those of another Antigrafa server: with --leftovers, only those no "
                         "backup uses; with --guest alone or --all, also the bases of the next backups")
    sn.add_argument("--dry-run", action="store_true", help="with --delete: only show what would be deleted")
    sn.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    sn.set_defaults(func=cmd_snapshots)

    ls = sub.add_parser("list", help="list backups")
    ls.add_argument("--target")
    ls.set_defaults(func=cmd_list)

    d = sub.add_parser("delete", help="delete backups (their chunks stay until a garbage collection, or --gc)")
    d.add_argument("backups", nargs="*", metavar="BACKUP", help=BACKUP_HELP)
    d.add_argument("--target")
    d.add_argument("--guest", nargs="+", metavar="ID", help="every backup of these guests (see --source, --before)")
    d.add_argument("--source", help="with --guest: only the backups from this source")
    d.add_argument("--before", metavar="DATE",
                   help="with --guest: only the backups taken before this date (YYYY-MM-DD or YYYY-MM-DDTHH:MM, "
                        "local time)")
    d.add_argument("--dry-run", action="store_true", help="only show what would be deleted")
    d.add_argument("--gc", action="store_true",
                   help="then free their space: remove the chunks no other backup uses (reads every backup left)")
    d.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    d.set_defaults(func=cmd_delete)

    gc = sub.add_parser("gc", help="remove the chunks no backup uses (frees the space of deleted backups)")
    gc.add_argument("--target", help="only this target (default: every target)")
    gc.add_argument("--dry-run", action="store_true", help="only count what would be removed")
    gc.set_defaults(func=cmd_gc)

    pn = sub.add_parser("prune", help="apply the retention of the backup jobs (keep_last, keep_daily...) now")
    pn.add_argument("--job", help="only the guests of this backup job (or the targets of this prune job)")
    pn.add_argument("--target", help="only this target")
    pn.add_argument("--dry-run", action="store_true", help="only show what would be deleted and kept")
    pn.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    pn.set_defaults(func=cmd_prune)

    for name, protected, text in (("protect", True, "never delete these backups"),
                                  ("unprotect", False, "allow these backups to be deleted again")):
        pr = sub.add_parser(name, help=text)
        pr.add_argument("backups", nargs="+", metavar="BACKUP", help=BACKUP_HELP)
        pr.add_argument("--target")
        pr.set_defaults(func=cmd_protect, protected=protected)

    jobs_help = "chunks read, decompressed and checked at the same time (default: %(default)s)"
    v = sub.add_parser("verify", help="re-read chunks and check their digests; "
                       "the damaged ones go to quarantine")
    v.add_argument("--target")
    v.add_argument("--jobs", type=int, default=4, help=jobs_help)
    v.add_argument("snapshot", nargs="?", metavar="BACKUP", help=f"{BACKUP_HELP} (default: every backup)")
    v.set_defaults(func=cmd_verify)

    r = sub.add_parser("restore", help="restore one disk to a file (raw image or tar)")
    r.add_argument("--path", help="a disk backed up file by file: only this file or directory, in a tar archive")
    r.add_argument("--target")
    r.add_argument("--jobs", type=int, default=4, help=jobs_help)
    r.add_argument("snapshot", metavar="BACKUP", help=BACKUP_HELP)
    r.add_argument("disk", help="e.g. scsi0, rootfs")
    r.add_argument("output")
    r.set_defaults(func=cmd_restore)

    rg = sub.add_parser("restore-guest", help="recreate a guest from its backup on its platform (Proxmox VE)")
    rg.add_argument("backup", help=BACKUP_HELP)
    rg.add_argument("--target")
    rg.add_argument("--source", help="default: the source the backup came from")
    rg.add_argument("--id", help="guest id to restore as (asked on a terminal; default: the original one)")
    rg.add_argument("--host", help="node to restore on (default: the one the guest was on)")
    rg.add_argument("--storage", help="storage for every disk (default: each disk's original storage)")
    existing = rg.add_mutually_exclusive_group()
    existing.add_argument("--overwrite", action="store_true",
                          help="replace the guest with that id, disks included (its previous disks are deleted)")
    existing.add_argument("--disk-only", action="store_true",
                          help="only add the backed-up disks to the guest with that id, as unused disks")
    rg.add_argument("--start", action="store_true", help="start the guest once restored")
    stop = rg.add_mutually_exclusive_group()
    stop.add_argument("--stop", action="store_const", const="stop", dest="stop",
                      help="with --overwrite: shut the running guest down before the restore starts "
                           "(fails after 5 minutes); by default it runs until its disks are copied")
    stop.add_argument("--force-stop", action="store_const", const="force-stop", dest="stop",
                      help="with --overwrite: shut it down before the restore starts, then stop it hard "
                           "if it is still running after 5 minutes (fails after 2 more)")
    rg.add_argument("--jobs", type=int, default=4, help=jobs_help)
    rg.set_defaults(func=cmd_restore_guest)

    sc = sub.add_parser("scheduler", help="run the jobs ([job.<name>] sections) at their times, until stopped")
    sc.set_defaults(func=cmd_scheduler)
    j = sub.add_parser("job", help="recurring backups and prunes: list the jobs, or run one now")
    jsub = j.add_subparsers(dest="job_cmd", required=True)
    jl = jsub.add_parser("list", help="the jobs, their next run and their last result")
    jl.set_defaults(func=cmd_job_list)
    jr = jsub.add_parser("run", help="run a job now (waits for a backup or restore in progress)")
    jr.add_argument("name")
    jr.set_defaults(func=cmd_job_run)

    w = sub.add_parser("web", help="web interface (HTTPS): start and follow backups")
    wsub = w.add_subparsers(dest="web_cmd", required=True)
    ws = wsub.add_parser("serve", help="start the web interface (see the [web] section)")
    ws.set_defaults(func=cmd_web_serve)
    wa = wsub.add_parser("adduser", help="create a user of the web interface, or change its password")
    wa.add_argument("name")
    wa.add_argument("--password-stdin", action="store_true", help="read the password from the standard input")
    wa.set_defaults(func=cmd_web_adduser)
    wd = wsub.add_parser("deluser", help="remove a user of the web interface")
    wd.add_argument("name")
    wd.set_defaults(func=cmd_web_deluser)
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "stop", None) and not args.overwrite:
        parser.error(f"--{args.stop} only applies with --overwrite")
    if getattr(args, "start", False) and getattr(args, "disk_only", False):
        parser.error("--start does not apply with --disk-only (the guest is not changed)")
    verbosity = -1 if args.quiet else min(args.verbose, 2)
    # Shown on a terminal unless --no-progress; -q hides it unless --progress
    enabled = args.progress if args.progress is not None else (None if verbosity >= 0 else False)
    args.progress_bar = Progress(label=args.cmd, enabled=enabled)
    console = ProgressLogHandler(args.progress_bar)
    console.setLevel(LOG_LEVELS[min(verbosity, 1)])
    logging.basicConfig(
        format=LOG_FORMAT_DETAILED if verbosity >= 2 else LOG_FORMAT,
        datefmt="%H:%M:%S",
        handlers=[console],
    )
    # -q only quiets the terminal: the log file always gets INFO (DEBUG with -v)
    logging.getLogger().setLevel(logging.DEBUG if verbosity >= 1 else logging.INFO)
    file_handler = None
    try:
        cfg = load_config(args.config)
        file_handler = _open_log_file(cfg)
        return args.func(cfg, args)
    except ConfigError as exc:
        log.error("%s", exc)
        return 2
    except AccessDenied as exc:
        log.error("%s", exc)
        return 3
    except (TargetUnavailable, PlatformError, RemoteCommandError, FileExistsError, FileNotFoundError,
            RunBusy, RunCancelled, BackupNotFound, ManifestUnreadable, RestoreFailed) as exc:
        log.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        log.error("interrupted")
        return 130
    finally:
        if file_handler is not None:
            logging.getLogger().removeHandler(file_handler)
            file_handler.close()  # waits for an archive being compressed


if __name__ == "__main__":
    sys.exit(main())
