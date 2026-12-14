"""Runs across processes (the scheduler, the web interface, the command line): how many at
once, and in which order.

Run slots in the scheduler's directory (``run.lock``, ``run-1.lock``...: OS locks,
released by the system if the process dies), each with a ``.json`` that says what runs,
for the other side's messages:

- a backup or a restore takes one of the first ``max_parallel_jobs`` slots: that many run
  at once, whoever starts them;
- a deletion, a prune or a garbage collection takes every slot at once, or none: it runs
  once nothing else does. So a garbage collection never removes a chunk that a run is
  writing or reading.

A run that cannot start at once waits in one queue shared by every process
(``RunQueue``, ``queue.json``): only the first one tries, so a deletion, a prune or a gc
that waits keeps the backups queued after it from starting, and runs as soon as the
backups in progress end. The web page shows the queue, moves runs up or down and
cancels them before they start.

``FileSlot``: the same kind of lock for a limit shared by every run of the machine, such
as the guests read at once on one node (``max_parallel_per_host``), or one backup of a
guest at a time."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

LOCK_FILE = "run.lock"
INFO_FILE = "run.json"
# Run slots: max_parallel_jobs is at most this; an exclusive run locks them all
MAX_SLOTS = 32


def _try_lock(fd: int) -> bool:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)


def write_json(path: Path, data: dict) -> None:
    """Replace ``path`` at once: a reader never sees half a file."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    for attempt in range(5):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:  # Windows: a reader has it open for a moment
            if attempt == 4:
                tmp.unlink(missing_ok=True)
                raise
            time.sleep(0.05)


def _read_text(path: Path) -> str | None:
    for _ in range(4):
        try:
            return path.read_text(encoding="utf-8")
        except PermissionError:  # Windows: being replaced by its writer at this very moment
            time.sleep(0.02)
        except OSError:
            return None
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def read_json(path: Path) -> dict | None:
    text = _read_text(path)
    if text is None:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def describe(info: dict | None) -> str:
    """'scheduled job nightly', 'backup #3 of the web interface'..."""
    if not info:
        return "another backup or restore"
    if info.get("job"):
        where = "the scheduler" if info.get("by") == "scheduler" else "the web interface" \
            if info.get("by") == "web" else "the command line"
        return f"job {info['job']} (started by {where})"
    what = info.get("what") or "run"
    what = {"gc": "garbage collection", "delete": "deletion", "prune": "retention",
            "snapshots": "snapshot deletion"}.get(what, what)
    run = f" #{info['run']}" if info.get("run") else ""
    return f"{what}{run} of the web interface" if info.get("by") == "web" else what


def _open_locked(path: Path) -> int | None:
    """``path`` opened and locked, or None when someone else holds it."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    if _try_lock(fd):
        return fd
    os.close(fd)
    return None


def _close_locked(fd: int) -> None:
    try:
        _unlock(fd)
    finally:
        os.close(fd)


def _is_locked(path: Path) -> bool:
    """Someone (here or in another process) holds ``path``."""
    try:
        fd = os.open(path, os.O_RDWR)
    except OSError:
        return False
    try:
        if _try_lock(fd):
            _unlock(fd)
            return False
        return True
    finally:
        os.close(fd)


# Runs that take every slot: they wait until nothing else runs
EXCLUSIVE = frozenset({"deletion", "delete", "prune", "gc", "garbage collection",
                       "snapshots", "snapshot deletion"})


def for_run(directory: Path, what: str, slots: int) -> RunLock:
    """The lock a run of kind ``what`` takes ("backup", "restore", "prune"...), with
    ``max_parallel_jobs`` = ``slots``."""
    return RunLock(directory, slots, exclusive=what in EXCLUSIVE)


def locks_dir(directory: Path) -> Path:
    """The folder of the ``FileSlot`` locks, in the scheduler's directory."""
    return Path(directory) / "locks"


def slot_paths(directory: Path, count: int) -> list[tuple[Path, Path]]:
    """(lock file, info file) of the first ``count`` run slots: ``run.lock``/``run.json``,
    then ``run-1.lock``/``run-1.json``..."""
    return [(directory / (LOCK_FILE if i == 0 else f"run-{i}.lock"),
             directory / (INFO_FILE if i == 0 else f"run-{i}.json")) for i in range(count)]


class Turns:
    """Wakes the runs of this process that wait in the queue of a directory: a slot freed
    here, a run that leaves the queue, a change of order or ``wake_all``. The runs of other
    processes see it at their next look (every ``QUEUE_POLL`` seconds at most)."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._wakes = 0  # wakes so far: a wake between a look and the wait is not lost

    def wakes(self) -> int:
        with self._cond:
            return self._wakes

    def notify(self) -> None:
        with self._cond:
            self._wakes += 1
            self._cond.notify_all()

    def wait(self, seen: int, timeout: float) -> bool:
        """Wait for a wake after ``seen`` (``wakes()`` before the last look), at most
        ``timeout`` seconds; True when woken."""
        with self._cond:
            return self._cond.wait_for(lambda: self._wakes != seen, timeout)


_TURNS: dict[str, Turns] = {}
_TURNS_LOCK = threading.Lock()


def turns_for(directory: Path) -> Turns:
    """The queue of the run slots of ``directory``, in this process."""
    key = os.path.normcase(os.path.abspath(directory))
    with _TURNS_LOCK:
        return _TURNS.setdefault(key, Turns())


def wake_all() -> None:
    """Wake every waiting run of this process: one of them was cancelled, or the process stops."""
    with _TURNS_LOCK:
        turns = list(_TURNS.values())
    for queue in turns:
        queue.notify()


QUEUE_FILE = "queue.json"  # the runs waiting for their turn, first to start first
QUEUE_LOCK = "queue.lock"  # held while the queue is read and changed
QUEUE_DIR = "queue"  # one locked file per waiting run: gone with its process
QUEUE_POLL = 1.0  # seconds between two looks of a waiting run at the queue (other processes)
_QUEUE_THREADS = threading.Lock()  # the queue changed by one thread of this process at a time


class RunCancelled(Exception):
    """Removed from the queue before its turn (the web page): it never started."""

    def __init__(self, by: str = "") -> None:
        super().__init__(f"cancelled from the web page before it started{f' (by {by})' if by else ''}")
        self.by = by


@dataclass
class Ticket:
    """A place in the queue, held by the run that waits (its file stays locked until it leaves)."""

    id: str
    fd: int | None


@dataclass
class Place:
    position: int  # 0: first, its turn to try
    entry: dict
    ahead: list[dict]  # the runs before it, first first

    @property
    def cancelled(self) -> bool:
        return bool(self.entry.get("cancelled"))


class RunQueue:
    """The runs that wait for a run slot, whichever process started them (the scheduler,
    the web page, the command line), in one shared order: only the first may start, so a
    deletion, a prune or a gc that waits keeps the backups queued after it from starting.
    The web page changes the order (``move``) and removes runs (``cancel``)."""

    def __init__(self, directory: Path) -> None:
        self.directory = Path(directory)

    # -------------------------------------------------------------- the file

    def _locked(self):
        return _QueueLock(self.directory)

    def _read(self) -> list[dict]:
        """The entries of the queue whose run still waits (the caller holds the queue lock);
        those of a dead process are dropped, and the file rewritten without them."""
        data = read_json(self.directory / QUEUE_FILE) or {}
        entries = [e for e in data.get("runs", []) if isinstance(e, dict) and isinstance(e.get("id"), str)]
        alive = [e for e in entries if _is_locked(self._marker(e["id"]))]
        if len(alive) != len(entries):
            for e in entries:
                if e not in alive:
                    _remove(self._marker(e["id"]))
            self._write(alive)
        return alive

    def _write(self, entries: list[dict]) -> None:
        write_json(self.directory / QUEUE_FILE, {"runs": entries})

    def _marker(self, entry_id: str) -> Path:
        return self.directory / QUEUE_DIR / f"{entry_id}.lock"

    # -------------------------------------------------------------- the waiting run

    def join(self, info: dict, exclusive: bool) -> Ticket:
        """A place at the end of the queue. Raises OSError if the directory cannot be written."""
        (self.directory / QUEUE_DIR).mkdir(parents=True, exist_ok=True)
        entry_id = uuid.uuid4().hex
        fd = _open_locked(self._marker(entry_id))
        if fd is None:  # pragma: no cover - a new random name
            raise OSError(f"{self._marker(entry_id)} is held")
        entry = {"pid": os.getpid(), "since": datetime.now().astimezone().isoformat(), **info,
                 "id": entry_id, "exclusive": exclusive}
        try:
            with self._locked():
                self._write(self._read() + [entry])
        except BaseException:
            _close_locked(fd)
            _remove(self._marker(entry_id))
            raise
        return Ticket(entry_id, fd)

    def place(self, ticket: Ticket) -> Place:
        """Where ``ticket`` stands. Lost (the file replaced by hand): back at the end."""
        with self._locked():
            entries = self._read()
            for i, e in enumerate(entries):
                if e["id"] == ticket.id:
                    return Place(i, e, entries[:i])
            entry = {"pid": os.getpid(), "since": datetime.now().astimezone().isoformat(), "id": ticket.id}
            self._write(entries + [entry])
            return Place(len(entries), entry, entries)

    def leave(self, ticket: Ticket) -> None:
        """Out of the queue: started, stopped or cancelled. The runs after it move up."""
        try:
            with self._locked():
                self._write([e for e in self._read() if e["id"] != ticket.id])
        except OSError:  # its marker, released below, makes the others drop it
            pass
        fd, ticket.fd = ticket.fd, None
        if fd is not None:
            _close_locked(fd)
            _remove(self._marker(ticket.id))
        turns_for(self.directory).notify()

    # -------------------------------------------------------------- the web page

    def entries(self) -> list[dict]:
        """The waiting runs, first to start first (``[]`` when the queue cannot be read)."""
        if not (self.directory / QUEUE_FILE).exists():
            return []
        with self._locked():
            return self._read()

    def move(self, entry_id: str, offset: int) -> bool:
        """Move a waiting run ``offset`` places (-1: up, one place earlier); False when it is
        no longer in the queue or already at that end."""
        with self._locked():
            entries = self._read()
            ids = [e["id"] for e in entries]
            if entry_id not in ids:
                return False
            i = ids.index(entry_id)
            j = max(0, min(len(entries) - 1, i + offset))
            if i == j:
                return False
            entries.insert(j, entries.pop(i))
            self._write(entries)
        turns_for(self.directory).notify()
        return True

    def cancel(self, entry_id: str, by: str = "") -> dict | None:
        """Mark a waiting run cancelled: its process stops waiting at its next look and the
        run never starts. The entry, or None when it no longer waits."""
        with self._locked():
            entries = self._read()
            for e in entries:
                if e["id"] == entry_id:
                    e["cancelled"] = True
                    e["cancelled_by"] = by
                    self._write(entries)
                    break
            else:
                return None
        turns_for(self.directory).notify()
        return e


def _remove(path: Path) -> None:
    """Remove a marker of the queue; one another process opens at that moment (Windows)
    stays, and goes at a later look."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


class _QueueLock:
    """The queue file to this thread alone: a lock across threads, then across processes."""

    def __init__(self, directory: Path, timeout: float = 30.0) -> None:
        self.directory = directory
        self.timeout = timeout
        self._fd: int | None = None

    def __enter__(self) -> _QueueLock:
        if not _QUEUE_THREADS.acquire(timeout=self.timeout):
            raise OSError(f"the queue in {self.directory} stays busy")
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            deadline = time.monotonic() + self.timeout
            while (fd := _open_locked(self.directory / QUEUE_LOCK)) is None:
                if time.monotonic() > deadline:
                    raise OSError(f"{self.directory / QUEUE_LOCK} stays held")
                time.sleep(0.01)
            self._fd = fd
        except BaseException:
            _QUEUE_THREADS.release()
            raise
        return self

    def __exit__(self, *exc) -> None:
        fd, self._fd = self._fd, None
        try:
            if fd is not None:
                _close_locked(fd)
        finally:
            _QUEUE_THREADS.release()


class RunLock:
    """A backup or a restore takes one of the ``slots`` first run slots (``max_parallel_jobs``):
    several run at once, never more than that, whichever process starts them. A deletion,
    a prune or a garbage collection (``exclusive``) takes every slot at once, or none: it
    runs once nothing else does. A run that waits does it in the queue (``RunQueue``): it
    tries only when it is first, so nothing overtakes it."""

    def __init__(self, directory: Path, slots: int = 1, exclusive: bool = False) -> None:
        self.directory = Path(directory)
        self.slots = max(1, min(int(slots), MAX_SLOTS))
        self.exclusive = exclusive
        self._fds: list[int] = []
        self._info_path: Path | None = None
        self._info: dict | None = None

    @property
    def held(self) -> bool:
        return bool(self._fds)

    def try_acquire(self, info: dict) -> bool:
        """Take the lock if it is free; ``info`` says what runs. Raises OSError if the
        directory cannot be created or written."""
        if self._fds:
            raise RuntimeError("run lock already held")
        self.directory.mkdir(parents=True, exist_ok=True)
        paths = slot_paths(self.directory, MAX_SLOTS if self.exclusive else self.slots)
        got: list[int] = []
        info_path = None
        try:
            for lock_path, json_path in paths:
                fd = _open_locked(lock_path)
                if fd is not None:
                    got.append(fd)
                    if not self.exclusive:
                        info_path = json_path
                        break
                elif self.exclusive:
                    break
        except BaseException:
            for fd in got:
                _close_locked(fd)
            raise
        if not got or (self.exclusive and len(got) < len(paths)):
            for fd in got:
                _close_locked(fd)
            return False
        self._fds = got
        self._info_path = info_path or paths[0][1]
        self._info = {"pid": os.getpid(), "since": datetime.now().astimezone().isoformat(), **info}
        if self.exclusive:
            self._info["exclusive"] = True
        try:
            write_json(self._info_path, self._info)
        except BaseException:
            self.release()
            raise
        return True

    def enqueue(self, info: dict) -> Ticket:
        """A place at the end of the queue, before ``try_turn``. Raises OSError if the
        directory cannot be written."""
        self.directory.mkdir(parents=True, exist_ok=True)
        return RunQueue(self.directory).join(info, self.exclusive)

    def try_turn(self, ticket: Ticket, info: dict) -> Place | None:
        """Take the lock if ``ticket`` is first in the queue and the slots are free: None,
        and the ticket left the queue. Else where it stands (still in the queue). Raises
        RunCancelled when the web page removed it."""
        queue = RunQueue(self.directory)
        place = queue.place(ticket)
        if place.cancelled:
            queue.leave(ticket)
            raise RunCancelled(place.entry.get("cancelled_by", ""))
        if place.position == 0 and self.try_acquire(info):
            queue.leave(ticket)
            return None
        return place

    def try_first(self, info: dict) -> bool:
        """Take the lock now if no run waits in the queue and the slots are free (never
        before a run that waits). Raises OSError if the directory cannot be written."""
        ticket = self.enqueue(info)
        try:
            return self.try_turn(ticket, info) is None
        finally:
            if ticket.fd is not None:
                RunQueue(self.directory).leave(ticket)

    def acquire(self, info: dict, stop: threading.Event, poll: float = 5.0, on_wait=None,
                ticket: Ticket | None = None) -> bool:
        """Wait for the lock in the queue (``ticket``: the place taken with ``enqueue``, else
        one at the end); False if ``stop`` is set first; RunCancelled if the web page removed
        it. ``on_wait(holder)`` is called once, when it has to wait: the run it waits behind,
        or what runs. Looks again when a slot is freed or the queue changes in this process,
        else every ``QUEUE_POLL`` seconds (``poll`` if shorter)."""
        if ticket is None:
            ticket = self.enqueue(info)
        turns = turns_for(self.directory)
        try:
            waited = False
            while not stop.is_set():
                seen = turns.wakes()
                place = self.try_turn(ticket, info)
                if place is None:
                    return True
                if not waited and on_wait is not None:
                    on_wait(place.ahead[-1] if place.ahead else self.holder())
                waited = True
                deadline = time.monotonic() + min(poll, QUEUE_POLL)
                while not stop.is_set():  # stop: within a quarter of a second
                    left = deadline - time.monotonic()
                    if left <= 0 or turns.wait(seen, min(left, 0.25)):
                        break
            return False
        finally:
            if ticket.fd is not None:
                RunQueue(self.directory).leave(ticket)

    def release(self) -> None:
        fds, self._fds, self._info = self._fds, [], None
        info_path, self._info_path = self._info_path, None
        if not fds:
            return
        try:
            if info_path is not None:
                info_path.unlink(missing_ok=True)
        except OSError:  # pragma: no cover - the lock is released anyway
            pass
        for fd in fds:
            _close_locked(fd)
        turns_for(self.directory).notify()  # the next one waiting here: its turn may have come

    def holders(self) -> list[dict]:
        """What runs (here or in other processes), oldest slot first; [] when nothing does."""
        if self._info is not None and self.exclusive:
            return [dict(self._info)]
        found = []
        for lock_path, json_path in slot_paths(self.directory, MAX_SLOTS):
            if self._info is not None and json_path == self._info_path:
                found.append(dict(self._info))
            elif (json_path.exists() or lock_path == self.directory / LOCK_FILE) and _is_locked(lock_path):
                found.append(read_json(json_path) or {})
        return found

    def holder(self) -> dict | None:
        """What runs (the first of them); None when nothing does."""
        found = self.holders()
        return found[0] if found else None


def _file_name(name: str) -> str:
    """``name`` usable as a file name on every system, never the same for two names."""
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
    if safe == name and not name.startswith("."):
        return name
    return f"{safe.lstrip('.')}-{hashlib.sha256(name.encode()).hexdigest()[:8]}"


class FileSlot:
    """One of ``count`` lock files ``<directory>/<name>.<i>.lock``: a semaphore shared by
    the threads and the processes of this machine (a node's guests read at once, one
    backup of a guest at a time). Released by the system if the process dies."""

    def __init__(self, directory: Path, name: str, count: int = 1) -> None:
        self.directory = Path(directory)
        self.name = _file_name(name)
        self.count = max(1, int(count))
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def try_acquire(self) -> bool:
        if self._fd is not None:
            raise RuntimeError(f"{self.name} already held")
        self.directory.mkdir(parents=True, exist_ok=True)
        for i in range(self.count):
            fd = _open_locked(self.directory / f"{self.name}.{i}.lock")
            if fd is not None:
                self._fd = fd
                return True
        return False

    def acquire(self, stop: threading.Event, poll: float = 1.0) -> bool:
        """Wait for a free slot; False if ``stop`` is set first."""
        while not stop.is_set():
            if self.try_acquire():
                return True
            stop.wait(poll)
        return False

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            _close_locked(fd)

    def __enter__(self) -> FileSlot:
        return self

    def __exit__(self, *exc) -> None:
        self.release()


def guest_slot(locks: Path, platform: str, kind: str, guest_id: str) -> FileSlot:
    """Held while a guest is backed up or restored over: a backup of it and a restore
    that replaces it never run at the same time, in any process of the machine."""
    return FileSlot(Path(locks) / "guests", f"{platform}.{kind}.{guest_id}")
