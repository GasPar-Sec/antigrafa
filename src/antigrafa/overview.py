"""What the overview at the top of the web page shows: this machine and its disks.

Nothing here depends on Django. The space Antigrafa takes on a destination is the size
of its directory, and adding up every chunk keeps a hard disk busy for minutes. So it is
measured in the background, most of the time at rest, once a day and never while a backup
runs (``SizeCache``); the last measure is kept in a file, across restarts. The page says how
old it is, and its Reload button asks for a new one.
"""

from __future__ import annotations

import logging
import os
import platform
import shutil
import socket
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

from . import __version__
from .index import MANIFEST_NAME, read_manifest
from .runlock import read_json, write_json

log = logging.getLogger(__name__)

SIZE_MAX_AGE = 24 * 3600.0  # seconds a measure of a destination stays valid
SIZES_FILE = "target-sizes.json"  # in the scheduler's directory: the last measures
WORK = 0.05  # seconds of reading between two rests
REST = 4  # times longer at rest than reading: the disk stays free for the others


def machine_info() -> dict:
    """The machine Antigrafa runs on. Values a system does not give are None."""
    return {
        "hostname": socket.gethostname(),
        "os": _os_name(),
        "version": __version__,
        "python": platform.python_version(),
        "cpus": os.cpu_count(),
        "uptime": _uptime(),
        "load": os.getloadavg()[0] if hasattr(os, "getloadavg") else None,
        "memory": _memory(),
    }


def _os_name() -> str:
    try:
        return platform.freedesktop_os_release()["PRETTY_NAME"]
    except (OSError, KeyError, AttributeError):
        return f"{platform.system()} {platform.release()}".strip()


def _uptime(path: str = "/proc/uptime") -> float | None:
    try:
        with open(path) as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _memory(path: str = "/proc/meminfo") -> dict | None:
    """Total and available memory, in bytes (Linux)."""
    values = {}
    try:
        with open(path) as f:
            for line in f:
                name, _, rest = line.partition(":")
                if name in ("MemTotal", "MemAvailable"):
                    values[name] = int(rest.split()[0]) * 1024  # kB
    except (OSError, ValueError, IndexError):
        return None
    if len(values) != 2:
        return None
    return {"total": values["MemTotal"], "available": values["MemAvailable"]}


def root_path() -> str:
    """The system disk: / or, on Windows, the drive Windows is on."""
    if sys.platform == "win32":
        return os.environ.get("SystemDrive", "C:") + "\\"
    return "/"


def disk_usage(path: str) -> dict:
    """Total, used and free bytes of the filesystem holding ``path``, and its device id
    (two paths on the same filesystem have the same one)."""
    usage = shutil.disk_usage(path)
    return {"total": usage.total, "used": usage.used, "free": usage.free, "device": os.stat(path).st_dev}


class _Stopped(Exception):
    """The measure is no longer wanted."""


def directory_size(path: str | os.PathLike, rest: Callable[[], None] = lambda: None) -> tuple[int, int]:
    """Bytes the files under ``path`` take on disk, and the number of complete backups
    (manifests) among them. Files that vanish meanwhile (a backup running) are skipped.
    ``rest()``: called between two folders."""
    total = backups = 0
    pending = [Path(path)]
    while pending:
        rest()
        try:
            entries = os.scandir(pending.pop())
        except OSError:
            continue
        with entries:
            for entry in entries:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(Path(entry.path))
                    elif entry.is_file(follow_symlinks=False):
                        st = entry.stat(follow_symlinks=False)
                        # Space really used: blocks where the system gives them (sparse files)
                        blocks = getattr(st, "st_blocks", None)
                        total += blocks * 512 if blocks is not None else st.st_size
                        backups += entry.name == MANIFEST_NAME
                except OSError:
                    continue
    return total, backups


def backed_up_size(path: str | os.PathLike) -> int:
    """Bytes of every disk of every complete backup under ``path``, as if each one were stored
    whole: what they would take without deduplication nor compression. Only the manifests
    are read, never the chunks; one that cannot be read counts for nothing."""
    total = 0
    for folder, folders, files in os.walk(path):
        if MANIFEST_NAME in files:
            folders.clear()
            try:
                sizes = [disk["size"] for disk in read_manifest(Path(folder))["disks"]]
                total += sum(size for size in sizes if isinstance(size, int))
            except (OSError, ValueError, KeyError, TypeError) as exc:
                log.debug("%s: size unknown: %s", folder, exc)
        else:
            folders[:] = [name for name in folders if not name.startswith(".")]  # chunks, trash
    return total


class SizeCache:
    """Sizes of directories, measured in the background, each at most every ``max_age``."""

    def __init__(self, max_age: float = SIZE_MAX_AGE, measure=None, clock=time.monotonic) -> None:
        self.max_age = max_age
        self._measure = measure if measure is not None else self._measure_gently
        self._file: Path | None = None  # where the measures are kept (``keep_in``)
        self._stop = threading.Event()
        self._clock = clock
        self._lock = threading.Lock()
        # path -> bytes, backups, size of these backups stored whole (None: kept by a version
        # that did not measure it), when
        self._sizes: dict[str, tuple[int, int, int | None, float]] = {}
        self._running: dict[str, threading.Thread] = {}

    def keep_in(self, file: Path) -> None:
        """Read the measures kept in ``file``, the first time, and write the next ones there."""
        with self._lock:
            if self._file is not None:
                return
            self._file = Path(file)
            data = read_json(self._file)
            for path, kept in (data or {}).items():
                try:
                    age = max(0.0, time.time() - float(kept["at"]))
                    whole = int(kept["backed_up"]) if "backed_up" in kept else None
                    self._sizes.setdefault(path, (int(kept["bytes"]), int(kept["backups"]), whole, self._clock() - age))
                except (TypeError, KeyError, ValueError):
                    continue

    def stop(self) -> None:
        """End the measures in progress."""
        self._stop.set()

    def _measure_gently(self, path: str) -> tuple[int, int]:
        since = time.monotonic()

        def rest() -> None:
            nonlocal since
            worked = time.monotonic() - since
            if worked >= WORK:
                self._stop.wait(REST * worked)
                since = time.monotonic()
            if self._stop.is_set():
                raise _Stopped

        return directory_size(path, rest)

    def get(self, path: str, busy: bool = False, again: bool = False) -> dict:
        """The last measure of ``path`` (``bytes`` and ``backups`` None until the first one
        ends); starts a new one when there is none, it is too old, or ``again``, but not
        while the disk is ``busy`` with a backup. ``backed_up``, once known: the size of these
        backups if each one were stored whole."""
        with self._lock:
            known = self._sizes.get(path)
            stale = known is None or again or known[2] is None or self._clock() - known[3] > self.max_age
            if stale and not busy and path not in self._running:
                thread = threading.Thread(target=self._run, args=(path,), name="measure-target", daemon=True)
                self._running[path] = thread
                thread.start()
            measuring = path in self._running
        if known is None:
            return {"bytes": None, "backups": None, "age": None, "measuring": measuring}
        size, backups, whole, when = known
        found = {"bytes": size, "backups": backups, "age": self._clock() - when, "measuring": measuring}
        return {**found, "backed_up": whole} if whole else found

    def wait(self, timeout: float | None = None) -> None:
        """Until the measures in progress end (tests)."""
        with self._lock:
            threads = list(self._running.values())
        for thread in threads:
            thread.join(timeout)

    def _run(self, path: str) -> None:
        try:
            size, backups = self._measure(path)
            whole = backed_up_size(path)
        except _Stopped:
            with self._lock:
                self._running.pop(path, None)
            return
        except Exception as exc:  # never kills the page: the next call tries again
            log.warning("size of %s: %s", path, exc)
            with self._lock:
                self._running.pop(path, None)
            return
        with self._lock:
            self._sizes[path] = (size, backups, whole, self._clock())
            self._running.pop(path, None)
            self._write()

    def _write(self) -> None:
        if self._file is None:
            return
        now, wall = self._clock(), time.time()
        try:
            self._file.parent.mkdir(parents=True, exist_ok=True)
            write_json(self._file, {p: {"bytes": size, "backups": backups, "at": wall - (now - when),
                                        **({} if whole is None else {"backed_up": whole})}
                                    for p, (size, backups, whole, when) in self._sizes.items()})
        except OSError as exc:
            log.warning("the space used is not kept: %s", exc)
