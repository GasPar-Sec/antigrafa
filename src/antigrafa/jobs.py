"""Orchestration: several VMs and containers in parallel, one shared destination.

Works with any platform (see ``antigrafa.platforms``). For each guest:
  1. read its configuration and pick a reader per disk (fails before any snapshot);
  2. platform snapshot: instantaneous, the guest resumes right away;
  3. read every disk from the snapshot -> chunks -> destination (adaptive pace);
  4. delete the snapshot, whatever happens;
  5. syncfs, then the manifest: a backup only exists once it is complete.
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import shutil
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Protocol, TypeVar

from . import __version__
from .adaptive import MiB, SourceThrottle, WriteTuning, destinations
from .catalog import FILE, CatalogCorrupted
from .chunkstore import ChunkCorrupted, digest_of
from .config import Tuning
from .filescan import ScanStats, TreeMerge, encode_reference
from .filescan import read_records as read_scan
from .logscope import Pool
from .index import (
    IndexCorrupted,
    read_dynamic_index,
    read_index,
    read_manifest,
    write_dynamic_index,
    write_index,
    write_manifest,
)
from .delta import NOT_STORED, read_records
from .pipeline import ChunkWriter, StreamStats, backup_records, raw_records
from .treestore import load_catalog, store_catalog
from .platforms.base import DiskSource, Guest, Platform
from .progress import Progress, human_bytes
from .runlock import FileSlot, guest_slot
from .reconnect import Meter, ReadCancelled, ReconnectingReader, ReconnectingScan, StreamWatch
from .snapnames import SNAP_PREFIX, TIME_FORMAT, own_prefix, parse
from .targets import Repository, backup_time

log = logging.getLogger(__name__)

T = TypeVar("T")

GUEST_POLL = 2.0  # seconds between two looks at a guest another backup is busy with


class _Slot(Protocol):
    def acquire(self, stop: threading.Event) -> bool: ...

    def release(self) -> None: ...


class _Semaphore:
    """A ``threading.Semaphore`` waited for as a ``FileSlot`` is: until it is free or ``stop``."""

    def __init__(self, semaphore: threading.Semaphore) -> None:
        self._semaphore = semaphore

    def acquire(self, stop: threading.Event, poll: float = 0.2) -> bool:
        while not stop.is_set():
            if self._semaphore.acquire(timeout=poll):
                return True
        return False

    def release(self) -> None:
        self._semaphore.release()

# Phases of a guest backup, in order (keys of GuestResult.timings)
PHASES = ("wait", "prepare", "snapshot", "transfer", "cleanup", "flush")

# A container read file by file whose tree is less than SHRINK_RATIO of the previous
# backup's (entries or bytes) gets a warning: a walk that missed most of the tree once gave
# a backup of 22 entries instead of 50 444, "OK". Only above these sizes, where a tree
# that halves is not just a small one changing.
SHRINK_RATIO = 0.5
SHRINK_MIN_ENTRIES = 1000
SHRINK_MIN_BYTES = 64 * 1024 * 1024


def _shrunk(key: str, previous: dict | None, entries: int, size: int) -> str:
    """Why a tree read file by file looks much smaller than in the previous backup ("": it
    does not). ``previous``: its manifest; a disk in tar format there has a size, no entries."""
    disks = previous.get("disks") if isinstance(previous, dict) else None
    old = next((d for d in disks or () if isinstance(d, dict) and d.get("key") == key), None)
    if old is None:
        return ""
    files = old.get("files")
    old_entries = files.get("entries") if isinstance(files, dict) else None
    old_size = old.get("size")
    why = []
    if isinstance(old_entries, int) and old_entries >= SHRINK_MIN_ENTRIES and entries < old_entries * SHRINK_RATIO:
        why.append(f"{entries} entries instead of {old_entries}")
    if isinstance(old_size, int) and old_size >= SHRINK_MIN_BYTES and size < old_size * SHRINK_RATIO:
        why.append(f"{human_bytes(size)} of files instead of {human_bytes(old_size)}")
    if not why:
        return ""
    return f"less than half of the previous backup ({', '.join(why)}): check that the whole tree was read"


class BackupError(Exception):
    pass


class BackupCancelled(BackupError):
    """Stopped on request: the snapshot is deleted and the partial backup removed."""

    def __init__(self) -> None:
        super().__init__("cancelled")


@dataclass
class DiskResult:
    key: str
    volume: str
    format: str
    size: int
    stats: StreamStats
    extra: dict = field(default_factory=dict)  # added to its manifest entry (see DiskSource)
    chunk_size: int = 0  # what it was cut into; "files": the files read this time (see ``filescan``)
    index: str = ""  # its index file; "": <key>.img.fidx or <key>.tar.fidx

    @property
    def index_name(self) -> str:
        return self.index or f"{self.key}.{'img' if self.format == 'raw' else 'tar'}.fidx"


@dataclass
class GuestResult:
    guest: Guest
    ok: bool
    error: str = ""
    snapshot: str = ""
    disks: list[DiskResult] = field(default_factory=list)
    duration: float = 0.0
    # Seconds spent in each phase reached (see PHASES), even when the backup failed
    timings: dict[str, float] = field(default_factory=dict)


@contextlib.contextmanager
def _timed(timings: dict[str, float], phase: str):
    """Adds the time spent in the block to ``timings[phase]``, even on error."""
    start = time.monotonic()
    try:
        yield
    finally:
        timings[phase] = timings.get(phase, 0.0) + time.monotonic() - start


def write_tuning(t: Tuning) -> WriteTuning:
    return WriteTuning(
        min_concurrency=t.writer_min_concurrency,
        max_concurrency=t.writer_max_concurrency,
        start_concurrency=t.writer_start_concurrency,
        target_latency=t.writer_target_latency_ms / 1000,
        start_level=t.compression_level,
        min_level=t.compression_min_level,
        max_level=t.compression_max_level,
    )


class BackupRunner:
    # Seconds between the tries to delete a snapshot (about 30 s in all)
    delete_retry_delays: tuple[float, ...] = (2, 4, 8, 16)

    def __init__(
        self,
        tuning: Tuning,
        platform: Platform,
        repo: Repository,
        progress: Progress | None = None,
        cancel: threading.Event | None = None,
        on_result: Callable[[GuestResult], None] | None = None,
        full_read: bool = False,
        locks: Path | None = None,
    ) -> None:
        self.tuning = tuning
        # Folder of the locks shared by every backup of this machine (other jobs, the web
        # page, the command line): the guests read at once on a node, one backup of a guest
        # at a time. None: this backup's own limits only
        self.locks = Path(locks) if locks is not None else None
        # Containers read file by file: every file read again, none taken as unchanged
        self.full_read = full_read
        # Set: the disks being read stop at the next chunk, guests not started never start
        self.cancel = cancel if cancel is not None else threading.Event()
        self.on_result = on_result  # called as each guest ends, from its thread
        self.platform = platform
        self.repo = repo
        self.progress = progress if progress is not None else Progress(enabled=False)
        self._guests_total = 0
        self._guests_done = 0
        self.chunk_size = repo.cfg.chunk_bytes or tuning.chunk_size_mib * MiB  # of the guests without their own
        # The destination's controller, shared with the other backups of the process that
        # write to it; this backup's own totals (``stats()``)
        self.controller = destinations.share(str(repo.root), write_tuning(tuning))
        self.watch = StreamWatch(
            min_rate=tuning.stream_min_mib_s * MiB,
            window=tuning.stream_window_s,
            max_reconnects=tuning.stream_max_reconnects,
        )
        self._writers = Pool(max_workers=tuning.writer_max_concurrency, thread_name_prefix="writer")
        self._lock = threading.Lock()
        self._throttles: dict[str, SourceThrottle] = {}
        self._host_slots: dict[str, threading.Semaphore] = {}

    def close(self) -> None:
        self._writers.shutdown(wait=True)

    def _chunk_size(self, g: Guest) -> int:
        """The guest's own chunk size, else the target's, else the one of [tuning]."""
        return self.platform.chunk_size(g) or self.chunk_size

    def _iowait(self, host: str) -> float:
        # A platform that cannot measure the load reports None: never throttled by load
        value = self.platform.host_iowait(host)
        return 0.0 if value is None else value

    def _throttle(self, host: str) -> SourceThrottle:
        with self._lock:
            if host not in self._throttles:
                t = self.tuning
                self._throttles[host] = SourceThrottle(
                    probe=lambda: self._iowait(host),
                    max_rate=t.source_max_mib_s * MiB if t.source_max_mib_s > 0 else None,
                    min_rate=t.source_min_mib_s * MiB,
                    high=t.host_iowait_high,
                    low=t.host_iowait_low,
                    name=host,
                )
            return self._throttles[host]

    def _host_slot(self, host: str) -> _Slot:
        """The right to read one more guest of ``host``: ``max_parallel_per_host`` for every
        backup of the machine together (only this one's without ``locks``)."""
        if self.locks is not None:
            return FileSlot(self.locks / "hosts", f"{self.platform.name}.{host}", self.tuning.max_parallel_per_host)
        with self._lock:
            if host not in self._host_slots:
                self._host_slots[host] = threading.Semaphore(self.tuning.max_parallel_per_host)
            return _Semaphore(self._host_slots[host])

    def _guest_lock(self, g: Guest) -> FileSlot | None:
        """Held while ``g`` is backed up: another job that backs it up at the same time waits,
        and so does a restore that replaces it."""
        if self.locks is None:
            return None
        return guest_slot(self.locks, self.platform.name, g.kind, g.id)

    def run(self, guests: list[Guest]) -> list[GuestResult]:
        """Back up ``guests``, ``max_parallel_guests`` at a time; the results in their order.
        A guest another backup is busy with goes to the end of the line: the others first,
        then it, once that backup has ended."""
        self._guests_total = len(guests)
        self._guests_done = 0
        self._announce(guests)
        self._update_status()
        results: list[GuestResult | None] = [None] * len(guests)
        line = deque(enumerate(guests))
        line_lock = threading.Lock()
        told: set[int] = set()

        def worker() -> None:
            while True:
                with line_lock:
                    if not line:
                        return
                    i, g = line.popleft()
                lock = self._guest_lock(g)
                if self.cancel.is_set() or lock is None or lock.try_acquire():
                    try:
                        results[i] = self._safe_backup(g)
                    finally:
                        if lock is not None:
                            lock.release()
                    continue
                if i not in told:
                    told.add(i)
                    log.info("%s: another backup of this guest is running: it waits for it to end", g.label)
                with line_lock:
                    line.append((i, g))
                self.cancel.wait(GUEST_POLL)

        workers = max(1, min(self.tuning.max_parallel_guests, len(guests)))
        with Pool(max_workers=workers, thread_name_prefix="guest") as pool:
            for future in [pool.submit(worker) for _ in range(workers)]:
                future.result()
        return [r for r in results if r is not None]

    def _announce(self, guests: list[Guest]) -> None:
        """Every disk of the run in the overall progress from the start (estimated sizes)."""
        for g in guests:
            try:
                sizes = self.platform.disk_sizes(g)
            except Exception as exc:  # progress only: never stops the backup
                log.debug("%s: disk sizes unknown: %s", g.label, exc)
                continue
            for key, size in sizes.items():
                self.progress.expect(f"{g.id}/{key}", size)

    def _check_cancel(self) -> None:
        if self.cancel.is_set():
            raise BackupCancelled()

    def _update_status(self) -> None:
        self.progress.set_status(f"{self._guests_done}/{self._guests_total} guests")

    def _safe_backup(self, g: Guest) -> GuestResult:
        start = time.monotonic()
        timings: dict[str, float] = {}
        try:
            result = self.backup_guest(g, timings)
        except (BackupCancelled, ReadCancelled) as exc:
            log.warning("%s: cancelled", g.label)
            result = GuestResult(guest=g, ok=False, error=str(exc), timings=timings)
        except Exception as exc:
            log.error("%s: failed: %s", g.label, exc)
            result = GuestResult(guest=g, ok=False, error=str(exc), timings=timings)
        result.duration = time.monotonic() - start
        self.progress.drop_expected(f"{g.id}/", prefix=True)  # disks never read (failure, cancel)
        with self._lock:
            self._guests_done += 1
            self._update_status()
        if self.on_result is not None:
            try:
                self.on_result(result)
            except Exception as exc:  # a display problem never fails the backup
                log.error("%s: result not reported: %s", g.label, exc)
        return result

    def backup_guest(self, g: Guest, timings: dict[str, float] | None = None) -> GuestResult:
        timings = {} if timings is None else timings
        slot = self._host_slot(g.host)
        with _timed(timings, "wait"):  # other guests of the same host first, from any backup
            if not slot.acquire(self.cancel):
                raise BackupCancelled()  # cancelled while waiting: nothing done yet
        try:
            self._check_cancel()
            with _timed(timings, "prepare"):
                now = self._after_last(g, datetime.now(timezone.utc))
                prefix = own_prefix(self.repo.machine_id)  # never the snapshots of another server
                snapname = prefix + now.strftime(TIME_FORMAT)
                previous_dir, previous = self._previous(g)
                plan = self.platform.plan_backup(g, snapname, self.tuning.low_priority, previous=previous)
                if not plan.disks:
                    raise BackupError("no disk to back up")
                for src in plan.disks:
                    log.debug("%s: %s: %s, read by %s (%s)", g.label, src.key, src.volume, type(src).__name__, src.format)
                self._warn_stale_snapshots(g)
                dest = self.repo.create_snapshot_dir(self.platform.name, g.kind, g.id, now)
            kept = False  # part of the snapshot stays as the base of the next backup
            try:
                self._check_cancel()
                log.info("%s: snapshot %s", g.label, snapname)
                with _timed(timings, "snapshot"):
                    self.platform.create_snapshot(g, snapname)
                try:
                    with _timed(timings, "transfer"):
                        results = [self._backup_disk(g, src, dest, previous_dir, previous, now) for src in plan.disks]
                except BaseException:
                    with _timed(timings, "cleanup"), contextlib.suppress(Exception):
                        self._delete_snapshot(g, snapname)  # logged; the read error is the one to report
                    raise
                with _timed(timings, "cleanup"):
                    kept = self._retried(g, snapname, lambda: self.platform.release_snapshot(g, snapname))
                with _timed(timings, "flush"):
                    t0 = time.monotonic()
                    self.repo.sync()
                    log.debug("%s: destination flushed in %.1f s", g.label, time.monotonic() - t0)
                    write_manifest(dest, self._manifest(g, now, snapname, plan.config, results))
            except BaseException:
                shutil.rmtree(dest, ignore_errors=True)  # chunks stay, the incomplete index goes
                if kept:  # a base for a backup that does not exist: the previous one stays
                    with contextlib.suppress(Exception):  # logged; the first error is the one to report
                        self._delete_snapshot(g, snapname)
                raise
        finally:
            slot.release()

        try:  # the new backup is complete: the base the previous one kept is useless
            self.platform.drop_previous_bases(g, snapname, prefix)
        except Exception as exc:
            log.warning("%s: previous base snapshot not deleted (remove it by hand): %s", g.label, exc)
        rel = str(dest.relative_to(self.repo.root))
        log.info("%s: backup complete -> %s", g.label, rel)
        return GuestResult(guest=g, ok=True, snapshot=rel, disks=results, timings=timings)

    def _backup_disk(
        self,
        g: Guest,
        src: DiskSource,
        dest: Path,
        previous_dir: Path | None = None,
        previous: dict | None = None,
        when: datetime | None = None,
    ) -> DiskResult:
        chunk_size = self._chunk_size(g)
        try:
            src.cancel = self.cancel
            src.prepare()
            if self.tuning.container_format == "files" and src.format == "tar" and src.can_scan_files():
                return self._backup_files(g, src, dest, previous_dir, previous, when or datetime.now(timezone.utc))
            size = src.size()
            log.info("%s: %s (%s) -> reading", g.label, src.key, src.volume)
            log.debug("%s: %s: chunks of %s", g.label, src.key, human_bytes(chunk_size))
            estimate = src.estimated_size() if size is None else None
            if size is not None:
                log.debug("%s: %s: size %d bytes", g.label, src.key, size)
            else:
                log.debug("%s: %s: size unknown (archive), estimate %s", g.label, src.key, estimate)
            self.progress.drop_expected(f"{g.id}/{src.key}")  # the task has the real size
            task = self.progress.task(
                size if size is not None else estimate,
                name=f"{g.id}/{src.key}",
                approximate=size is None,
            )
            reference = self._reference(g, src, previous_dir, previous)

            def advance(n: int) -> None:
                task.advance(n)
                self._check_cancel()  # raised through the read: stream closed, snapshot deleted

            with task:
                self._check_cancel()
                hashed = src.open_hashed_stream(reference, chunk_size) if reference else None
                read_mode = getattr(src, "read_mode", "")
                if read_mode:
                    log.info("%s: %s: %s", g.label, src.key, read_mode)
                if hashed is not None:
                    log.debug("%s: %s: hashed on the source, %d chunks of reference", g.label, src.key, len(reference))
                else:
                    log.debug("%s: %s: every chunk sent", g.label, src.key)
                stream = hashed or src.open_stream()

                def parse(stdout, start: int):
                    if hashed is not None:  # numbered from chunk ``start``: the reference too
                        return read_records(stdout, reference[start:])
                    return raw_records(stdout, chunk_size)

                reader = ReconnectingReader(
                    stream, parse, src.reopener(chunk_size), self.watch, f"{g.label}: {src.key}", chunk_size,
                    check=src.resume_check, cancel=self.cancel,
                )
                with reader:
                    store, throttle = self.repo.store, self._throttle(g.host)
                    digests, stats = backup_records(
                        reader.records(), store, self.controller, self._writers, throttle, advance
                    )
                stats.reconnects = reader.reconnects
        finally:
            try:
                src.cleanup()
            except Exception as exc:
                log.error("%s: %s: cleanup failed: %s", g.label, src.key, exc)

        if size is not None and stats.bytes_read != size:
            raise BackupError(f"{src.key}: read {stats.bytes_read} bytes instead of {size}")
        size = stats.bytes_read
        ext = "img" if src.format == "raw" else "tar"
        write_index(dest / f"{src.key}.{ext}.fidx", size, chunk_size, digests)
        rate = stats.bytes_read / MiB / stats.elapsed if stats.elapsed else 0.0
        skipped = f", {stats.skipped_chunks} unchanged chunks not read" if stats.skipped_chunks else ""
        if stats.reconnects:
            skipped += f", {stats.reconnects} new connection{'s' if stats.reconnects > 1 else ''}"
        log.info(
            "%s: %s: %.0f MiB in %.0f s (%.0f MiB/s), %d new chunks, %d reused, %.0f MiB sent%s",
            g.label, src.key, size / MiB, stats.elapsed, rate, stats.new_chunks, stats.reused_chunks,
            stats.sent_bytes / MiB, skipped,
        )
        return DiskResult(
            key=src.key, volume=src.volume, format=src.format, size=size, stats=stats,
            extra=getattr(src, "manifest_extra", dict)(), chunk_size=chunk_size,
        )

    def _backup_files(
        self, g: Guest, src: DiskSource, dest: Path, previous_dir: Path | None, previous: dict | None, now: datetime
    ) -> DiskResult:
        """A container read file by file: only the files that changed (see ``filescan``)."""
        store, chunk_size = self.repo.store, self._chunk_size(g)
        self.progress.drop_expected(f"{g.id}/{src.key}")
        task = self.progress.task(src.estimated_size(), name=f"{g.id}/{src.key}", approximate=True)
        catalog, last_full, why = self._previous_catalog(g, src, previous_dir, previous)
        reference = encode_reference([])
        if catalog is not None:
            try:  # read whole here: a damaged catalog means a full read, not a failure
                lost = store.to_send_again()
                again: list[bytes] = []  # files with a chunk in quarantine
                reference = encode_reference(load_catalog(catalog, store.read), lost, again.append)
                if again:
                    log.info("%s: %s: %d files with a chunk in quarantine: sent again", g.label, src.key, len(again))
            except (OSError, ValueError, CatalogCorrupted, ChunkCorrupted) as exc:
                catalog, why = None, f"previous catalog unreadable ({exc})"
        full = catalog is None or self.full_read or self._full_read_due(last_full, now)
        if catalog is None:
            mode = f"files, every file read: {why}"
        elif self.full_read:
            mode = "files, every file read: asked"
        elif full:
            mode = f"files, every file read: last full read {last_full or 'unknown'}"
        else:
            mode = "files, only the files that changed are read"
        log.info("%s: %s: %s", g.label, src.key, mode)
        before = self._previous_chunk_size(src, previous) if catalog is not None else None
        if before is not None and before != chunk_size:
            log.warning("%s: %s: chunks of %s, the previous backup has chunks of %s: the files read again are sent "
                        "again, and share nothing with the older backups", g.label, src.key,
                        human_bytes(chunk_size), human_bytes(before))

        stats, scan = StreamStats(), ScanStats()
        writer = ChunkWriter(store, self.controller, self._writers, stats)
        throttle = self._throttle(g.host)
        tree = TreeMerge(load_catalog(catalog, store.read) if catalog is not None else [], writer.put,
                         pack_size=chunk_size, stats=scan)
        size = 0
        start = time.monotonic()
        # A collapsed stream: the scan starts again after the last path received whole
        reader = ReconnectingScan(
            lambda after: src.open_scan(reference, chunk_size, full, after=after),
            self.watch, f"{g.label}: {src.key}", cancel=self.cancel,
        )

        def feed(stream: Meter):
            # An unchanged file arrived all the same: a scan of them is not a slow stream
            return tree.feed(read_scan(stream, stream.excuse), credit=stream.credit)

        def entries():
            nonlocal size
            read = 0
            merged = reader.items(feed, lambda: tree.last_path)
            for batch in (merged, tree.finish()):
                for entry in batch:
                    if scan.bytes_read > read:  # what the node read, for its load
                        throttle.consume(scan.bytes_read - read)
                        read = scan.bytes_read
                    if entry.kind == FILE:
                        size += entry.size
                        task.advance(entry.size)
                    self._check_cancel()
                    yield entry

        with task:
            self._check_cancel()
            try:
                chunks = store_catalog(entries(), writer.put)
                writer.finish()
            except BaseException:
                writer.abort()
                raise
        index = f"{src.key}.catalog.didx"
        write_dynamic_index(dest / index, chunks)
        stats.bytes_read, stats.sent_bytes = scan.bytes_read, scan.sent_bytes
        stats.chunks = stats.new_chunks + stats.reused_chunks
        stats.elapsed = time.monotonic() - start
        stats.reconnects = reader.reconnects
        again = ""
        if reader.reconnects:
            again = f", {reader.reconnects} new connection{'s' if reader.reconnects > 1 else ''}"
        log.info(
            "%s: %s: %d entries, %d files read, %d unchanged, %.0f MiB read in %.0f s, %.0f MiB sent, "
            "%d new chunks%s",
            g.label, src.key, scan.entries, scan.files_read, scan.files_reused, scan.bytes_read / MiB,
            stats.elapsed, scan.sent_bytes / MiB, stats.new_chunks, again,
        )
        warning = _shrunk(src.key, previous, scan.entries, size)
        if warning:
            log.warning("%s: %s: %s", g.label, src.key, warning)
            full = False  # not a full read to count on: the next one is not put off
        extra = {"files": dataclasses.asdict(scan), "full_read": now.isoformat() if full else last_full}
        if warning:
            extra["warning"] = warning
        return DiskResult(key=src.key, volume=src.volume, format="files", size=size, stats=stats, extra=extra,
                          index=index, chunk_size=chunk_size)

    def _full_read_due(self, last_full: str, now: datetime) -> bool:
        days = self.tuning.container_full_read_days
        if not days:
            return False
        try:
            last = datetime.fromisoformat(last_full)
        except (TypeError, ValueError):
            return True  # never known: read everything once
        if last.tzinfo is None:
            last = last.replace(tzinfo=timezone.utc)
        return (now - last).total_seconds() >= days * 86400

    def _previous_catalog(
        self, g: Guest, src: DiskSource, previous_dir: Path | None, previous: dict | None
    ) -> tuple[list[tuple[int, bytes]] | None, str, str]:
        """Chunks of the disk's catalog in the previous backup, its last full read, and why
        there is none (None)."""
        if previous_dir is None or previous is None:
            return None, "", "no previous backup"
        try:
            entry = next((d for d in previous["disks"] if d["key"] == src.key), None)
            if entry is None:
                return None, "", "no previous backup of this disk"
            if entry.get("format") != "files":
                return None, "", f"previous backup in {entry.get('format', 'raw')} format"
            _, chunks = read_dynamic_index(previous_dir / entry["index"])
        except (OSError, ValueError, KeyError, TypeError, IndexCorrupted) as exc:
            log.warning("%s: %s: previous backup unreadable (%s): every file read", g.label, src.key, exc)
            return None, "", f"previous backup unreadable ({exc})"
        return chunks, str(entry.get("full_read") or ""), ""

    @staticmethod
    def _previous_chunk_size(src: DiskSource, previous: dict | None) -> int | None:
        """The chunk size in the previous manifest (None: one written before it was recorded)."""
        disks = previous.get("disks") if isinstance(previous, dict) else None
        size = next((d.get("chunk_size") for d in disks or () if isinstance(d, dict) and d.get("key") == src.key), None)
        return size if isinstance(size, int) else None

    def _after_last(self, g: Guest, now: datetime) -> datetime:
        """``now``, or one second after the guest's last backup in this target when that one
        was taken in the same second (or later): a backup's name and its snapshot's are the
        time to the second, so two backups of a guest one right after the other (the second
        one waited for the first) would get the same names."""
        last = self.repo.latest_backup(self.platform.name, g.kind, g.id)
        try:
            taken = backup_time(last.name) if last is not None else None
        except ValueError:
            taken = None
        if taken is not None and now.replace(microsecond=0) <= taken:
            return taken + timedelta(seconds=1)
        return now

    def _previous(self, g: Guest) -> tuple[Path | None, dict | None]:
        """Directory and manifest of the guest's last complete backup (None: none readable)."""
        previous = self.repo.latest_backup(self.platform.name, g.kind, g.id)
        if previous is None:
            return None, None
        try:
            manifest = read_manifest(previous)
        except (OSError, ValueError) as exc:
            log.warning("%s: previous backup unreadable (%s): every chunk sent", g.label, exc)
            return None, None
        return previous, manifest if isinstance(manifest, dict) else None

    def _reference(
        self, g: Guest, src: DiskSource, previous_dir: Path | None = None, previous: dict | None = None
    ) -> list[bytes]:
        """Digests of the same disk in the previous complete backup ([]: none usable)."""
        if previous_dir is None:
            previous_dir, previous = self._previous(g)
        if previous_dir is None or previous is None:
            return []
        try:
            disks = previous["disks"]
            entry = next((d for d in disks if d["key"] == src.key and d["format"] == src.format), None)
            if entry is None:
                return []
            _, chunk_size, digests = read_index(previous_dir / entry["index"])
        except (OSError, ValueError, KeyError, TypeError, IndexCorrupted) as exc:
            log.warning("%s: %s: previous backup unreadable (%s): every chunk sent", g.label, src.key, exc)
            return []
        if chunk_size != self._chunk_size(g):
            log.warning("%s: %s: chunks of %s, the previous backup has chunks of %s: the whole disk is sent once, "
                        "and shares nothing with the older backups", g.label, src.key,
                        human_bytes(self._chunk_size(g)), human_bytes(chunk_size))
            return []
        return self._without_lost(g, src, digests)

    def _without_lost(self, g: Guest, src: DiskSource, digests: list[bytes]) -> list[bytes]:
        """``digests``, the chunks in quarantine marked ``NOT_STORED``: the source sends them
        again, even unchanged."""
        lost = self.repo.store.to_send_again().intersection(digests)
        if not lost:
            return digests
        zeros = bytes(self._chunk_size(g))  # often most of a disk: made here, not sent for every place it is at
        if digest_of(zeros) in lost:
            lost.discard(self.repo.store.insert(zeros))
        if lost:
            log.info("%s: %s: %d chunks in quarantine: asked again from the source", g.label, src.key, len(lost))
        return [NOT_STORED if d in lost else d for d in digests]

    def _delete_snapshot(self, g: Guest, snapname: str) -> None:
        self._retried(g, snapname, lambda: self.platform.delete_snapshot(g, snapname))

    def _retried(self, g: Guest, snapname: str, action: Callable[[], T]) -> T:
        """Delete (all or part of) the snapshot, tried again on failure.

        After a stopped read (cancel, error), the reader on the host can keep the
        snapshot open a few more seconds ("dataset is busy" on ZFS).
        """
        for delay in (*self.delete_retry_delays, None):
            try:
                return action()
            except Exception as exc:
                if delay is None:
                    # A forgotten snapshot grows with every VM write: report it loudly.
                    log.error("%s: FAILED to delete snapshot %s, remove it by hand: %s", g.label, snapname, exc)
                    raise
                log.warning("%s: snapshot %s not deleted yet, new try in %g s: %s", g.label, snapname, delay, exc)
                time.sleep(delay)

    def _warn_stale_snapshots(self, g: Guest) -> None:
        try:
            stale = self.platform.leftover_snapshots(g, SNAP_PREFIX)
        except Exception:
            return
        own = own_prefix(self.repo.machine_id)  # an older name may be this server's: told too
        stale = [n for n in stale if n.startswith(own) or not (parse(n) or ("",))[0]]
        if stale:
            log.warning("%s: Antigrafa snapshots left over from a previous run: %s", g.label, ", ".join(stale))

    def _manifest(self, g: Guest, when: datetime, snapname: str, config: dict, results: list[DiskResult]) -> dict:
        return {
            "format_version": 2,
            "uuid": self.repo.new_uuid(),  # names the backup, as its path does; no other backup has it
            "antigrafa_version": __version__,
            "source": self.platform.name,
            "platform": self.platform.type,
            "guest": {"id": g.id, "kind": g.kind, "name": g.name, "host": g.host},
            "time": when.isoformat(),
            "snapshot": snapname,
            "config": config,  # to recreate the guest on restore
            "disks": [
                {
                    "key": r.key,
                    "volume": r.volume,
                    "format": r.format,
                    "size": r.size,
                    "index": r.index_name,
                    "chunk_size": r.chunk_size,
                    "stats": r.stats.as_dict(),
                    **r.extra,
                }
                for r in results
            ],
        }
