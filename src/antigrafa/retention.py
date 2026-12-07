"""Retention: which backups of a guest a policy keeps.

A policy (``Retention``) is set on a backup job: ``keep_last``, ``keep_days``,
``keep_daily``, ``keep_weekly``, ``keep_monthly``, ``keep_yearly``. The calendar rules are
those of Proxmox Backup Server, applied in this order to the backups of one guest, newest
first:

- ``keep_last`` N: the N newest backups;
- ``keep_daily`` N: the newest backup of each day, for N days that have a backup, not
  counting a day already covered by a backup kept above; ``keep_weekly``,
  ``keep_monthly`` and ``keep_yearly`` the same per ISO week, month and year. Days,
  weeks... are those of the local time of the machine running Antigrafa;
- ``keep_days`` N: besides, every backup of the last N days.

Whatever the rules, the newest backup of the guest is kept (the base of its next backup,
and never a guest left without a backup); a protected backup is kept and not counted;
a backup whose manifest cannot be read is kept and not counted (``antigrafa delete``
removes it). Every rule at 0: every backup is kept. Several policies (two jobs back up
the guest to the same target): a backup is kept when one of them keeps it. Last, a backup
the rules would delete but the retention lock of the target still keeps is kept ("locked
until ..."); it counts for the rules like any other.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from typing import Protocol

RETENTION_RULES = ("last", "days", "daily", "weekly", "monthly", "yearly")

# The calendar rules, in the order they apply: the period a (local) time falls in
PERIODS: tuple[tuple[str, Callable[[datetime], object]], ...] = (
    ("daily", lambda t: t.date()),
    ("weekly", lambda t: t.isocalendar()[:2]),  # ISO year and week
    ("monthly", lambda t: (t.year, t.month)),
    ("yearly", lambda t: t.year),
)
_UNITS = {"daily": "day", "weekly": "week", "monthly": "month", "yearly": "year"}


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


@dataclass(frozen=True)
class Retention:
    last: int = 0
    days: int = 0
    daily: int = 0
    weekly: int = 0
    monthly: int = 0
    yearly: int = 0

    @property
    def active(self) -> bool:
        """False: no rule, every backup is kept."""
        return any(getattr(self, rule) for rule in RETENTION_RULES)

    def describe(self) -> str:
        """'the last 3, one a day for 7 days, one a week for 4 weeks'."""
        parts = [f"the last {self.last}"] if self.last else []
        parts += [f"one a {_UNITS[rule]} for {_plural(getattr(self, rule), _UNITS[rule])}"
                  for rule, _ in PERIODS if getattr(self, rule)]
        if self.days:
            parts.append(f"all those of the last {_plural(self.days, 'day')}")
        return ", ".join(parts) or "every backup"


class Dated(Protocol):
    """A backup as retention sees it (``antigrafa.cleanup.Backup``)."""

    path: str
    time: datetime  # aware
    protected: bool
    unreadable: str
    locked_until: datetime | None  # the retention lock keeps it until then


def _calendar(newest_first: Sequence[Dated], policy: Retention, tz: tzinfo | None) -> dict[str, str]:
    """keep_last, then each calendar rule: path -> rule that keeps it."""
    kept = {b.path: "last" for b in newest_first[: policy.last]}
    for rule, period in PERIODS:
        count = getattr(policy, rule)
        if not count:
            continue
        covered = {period(b.time.astimezone(tz)) for b in newest_first if b.path in kept}
        chosen: set = set()
        for b in newest_first:
            if b.path in kept:
                continue
            when = period(b.time.astimezone(tz))
            if when in covered or when in chosen:  # an older backup of a period already kept
                continue
            if len(chosen) >= count:
                break
            chosen.add(when)
            kept[b.path] = rule
    return kept


def keep_reasons(
    backups: Sequence[Dated], policies: Sequence[tuple[str, Retention]], now: datetime, tz: tzinfo | None = None
) -> dict[str, str]:
    """Why each kept backup of one guest is kept (path -> reason); the others go.

    ``policies``: (job name, its retention) of every job backing the guest up to this
    target. ``tz``: the time zone of the days, weeks... (None: the local one).
    """
    newest_first = sorted(backups, key=lambda b: b.time, reverse=True)
    reasons: dict[str, str] = {}
    for b in newest_first:
        if b.protected:
            reasons[b.path] = "protected"
        elif b.unreadable:
            reasons[b.path] = "manifest unreadable"
    readable = [b for b in newest_first if not b.unreadable]
    if readable:
        reasons.setdefault(readable[0].path, "latest")
    counted = [b for b in readable if not b.protected]
    for job, policy in policies:
        if not policy.active:  # this job keeps everything
            for b in counted:
                reasons.setdefault(b.path, f"job {job} keeps every backup")
            continue
        for path, rule in _calendar(counted, policy, tz).items():
            reasons.setdefault(path, f"{rule} ({job})")
        if policy.days:
            since = now - timedelta(days=policy.days)
            for b in counted:
                if b.time >= since:
                    until = b.time + timedelta(days=policy.days)
                    reasons.setdefault(b.path, f"last {_plural(policy.days, 'day')} ({job}), until "
                                               f"{until:%Y-%m-%d %H:%M} UTC")
    for b in newest_first:
        if b.locked_until is not None and now < b.locked_until:
            reasons.setdefault(b.path, f"locked until {b.locked_until:%Y-%m-%d %H:%M} UTC")
    return reasons
