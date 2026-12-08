"""Which run a log line belongs to, when several runs share one process (the scheduler, the
web interface): each run's log shows its own lines only.

A run sets ``current`` (its id) in its thread; the threads it starts carry it along when
they are made with ``Pool`` or ``thread`` (a plain ``threading.Thread`` or
``ThreadPoolExecutor`` starts with an empty context). A log handler reads ``current`` in
``emit``, which runs in the thread that logs.
"""

from __future__ import annotations

import contextlib
import contextvars
import threading
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Callable

# The id of the run the current thread works for; "" outside any run
current: contextvars.ContextVar[str] = contextvars.ContextVar("antigrafa_run", default="")


@contextlib.contextmanager
def within(uid: str) -> Iterator[None]:
    """Log for run ``uid`` from a thread that does not work for it (a request to cancel it)."""
    token = current.set(uid)
    try:
        yield
    finally:
        current.reset(token)


def carry(fn: Callable) -> Callable:
    """``fn``, run in a copy of the caller's context (``current`` included)."""
    context = contextvars.copy_context()
    return lambda *args, **kwargs: context.run(fn, *args, **kwargs)


def thread(target: Callable, *, args: tuple = (), name: str | None = None, daemon: bool | None = None) -> threading.Thread:
    """A thread that works for the same run as the one that makes it."""
    return threading.Thread(target=carry(target), args=args, name=name, daemon=daemon)


class Pool(ThreadPoolExecutor):
    """A thread pool whose tasks work for the run that submits them."""

    def submit(self, fn, /, *args, **kwargs) -> Future:
        return super().submit(contextvars.copy_context().run, fn, *args, **kwargs)
