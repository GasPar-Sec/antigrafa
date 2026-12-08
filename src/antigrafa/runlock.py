"""Runs across processes (the scheduler, the web interface, the command line): how many at
once, and what waits for what.

Run slots in the scheduler's directory (``run.lock``, ``run-1.lock``...: OS locks,
released by the system if the process dies), each with a ``.json`` that says what runs,
for the other side's messages:

- a backup or a restore takes one of the first ``max_parallel_jobs`` slots: that many run
  at once, whoever starts them; the next waits for a free slot (the scheduler, ``antigrafa
  backup``, the restores) or is refused (the web interface);
- a deletion, a prune or a garbage collection takes every slot at once, or none: it waits
  until nothing else runs, and meanwhile never keeps a backup from starting. So a garbage
  collection never removes a chunk that a run is writing or reading.

``FileSlot``: the same kind of lock for a limit shared by every run of the machine, such
as the guests read at once on one node (``max_parallel_per_host``), or one backup of a
guest at a time.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import threading
import time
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
    what = {"gc": "garbage collection", "delete": "deletion", "prune": "retention"}.get(what, what)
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
EXCLUSIVE = frozenset({"deletion", "delete", "prune", "gc", "garbage collection"})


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


class RunLock:
    """A backup or a restore takes one of the ``slots`` first run slots (``max_parallel_jobs``):
    several run at once, never more than that, whichever process starts them. A deletion,
    a prune or a garbage collection (``exclusive``) takes every slot at once, or none: it
    runs once nothing else does, and meanwhile never keeps a backup from starting."""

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

    def acquire(self, info: dict, stop: threading.Event, poll: float = 5.0, on_wait=None) -> bool:
        """Wait for the lock; False if ``stop`` is set first. ``on_wait(holder)`` is called
        once, when it has to wait."""
        waited = False
        while not stop.is_set():
            if self.try_acquire(info):
                return True
            if not waited and on_wait is not None:
                on_wait(self.holder())
            waited = True
            stop.wait(poll)
        return False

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
