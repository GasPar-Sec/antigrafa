"""The size of the chunks disks are cut into, as written in the configuration.

``[tuning] chunk_size_mib`` is the default, ``chunk_size = "1MiB"`` in a target or a
guest's section goes before it. A power of two, so that a chunk always starts on a block
boundary of the disk, whatever its storage.
"""

from __future__ import annotations

import re

KiB = 1024
MiB = 1024 * KiB
MIN_CHUNK_SIZE = 64 * KiB
MAX_CHUNK_SIZE = 64 * MiB

_SIZE = re.compile(r"([0-9]{1,9}) ?(KiB|MiB)", re.IGNORECASE)


def check_chunk_size(size: int, name: str, shown: object) -> int:
    """``size`` in bytes when chunks can have it; ValueError naming the option otherwise."""
    if not MIN_CHUNK_SIZE <= size <= MAX_CHUNK_SIZE or size & (size - 1):
        raise ValueError(f"{name} must be a power of two from 64 KiB to 64 MiB, not {shown!r}")
    return size


def parse_chunk_size(value: object, name: str = "chunk_size") -> int:
    """``"256KiB"`` or ``"4MiB"`` in bytes."""
    match = _SIZE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError(f'{name} must be a size like "512KiB" or "4MiB", not {value!r}')
    unit = KiB if match[2].lower() == "kib" else MiB
    return check_chunk_size(int(match[1]) * unit, name, value)
