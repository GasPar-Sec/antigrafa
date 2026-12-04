"""Chunk indexes (fixed-size and dynamic) and backup manifest."""

from __future__ import annotations

import json
import os
import struct
from pathlib import Path
from typing import Iterable

FIDX_MAGIC = b"AGFIDX01"
_FIDX_HEAD = struct.Struct("<8sQI")  # magic, total size, chunk size
DIGEST_SIZE = 32


class IndexCorrupted(Exception):
    pass


def _atomic_write(path: Path, data: bytes) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def write_index(path: Path, size: int, chunk_size: int, digests: Iterable[bytes]) -> None:
    body = b"".join(digests)
    if len(body) % DIGEST_SIZE:
        raise ValueError("invalid digest size")
    _atomic_write(Path(path), _FIDX_HEAD.pack(FIDX_MAGIC, size, chunk_size) + body)


def read_index(path: Path) -> tuple[int, int, list[bytes]]:
    raw = Path(path).read_bytes()
    if len(raw) < _FIDX_HEAD.size:
        raise IndexCorrupted(f"{path}: truncated index")
    magic, size, chunk_size = _FIDX_HEAD.unpack_from(raw)
    if magic != FIDX_MAGIC:
        raise IndexCorrupted(f"{path}: not an Antigrafa index")
    body = raw[_FIDX_HEAD.size :]
    if len(body) % DIGEST_SIZE:
        raise IndexCorrupted(f"{path}: invalid length")
    digests = [body[i : i + DIGEST_SIZE] for i in range(0, len(body), DIGEST_SIZE)]
    return size, chunk_size, digests


# Dynamic index: chunks of any size (a catalog). Each chunk: the offset where it ends
# in the stream, and its digest; the ends always grow, the last one is the size.
DIDX_MAGIC = b"AGDIDX01"
_DIDX_HEAD = struct.Struct("<8sQ")  # magic, total size
_DIDX_ENTRY = struct.Struct("<Q32s")  # end offset, digest


def write_dynamic_index(path: Path, chunks: Iterable[tuple[int, bytes]]) -> None:
    """``chunks``: (length, digest) of each chunk, in order."""
    end, body = 0, []
    for length, digest in chunks:
        if len(digest) != DIGEST_SIZE or length <= 0:
            raise ValueError("invalid chunk")
        end += length
        body.append(_DIDX_ENTRY.pack(end, digest))
    _atomic_write(Path(path), _DIDX_HEAD.pack(DIDX_MAGIC, end) + b"".join(body))


def read_dynamic_index(path: Path) -> tuple[int, list[tuple[int, bytes]]]:
    """Total size, and (length, digest) of each chunk."""
    raw = Path(path).read_bytes()
    if len(raw) < _DIDX_HEAD.size:
        raise IndexCorrupted(f"{path}: truncated index")
    magic, size = _DIDX_HEAD.unpack_from(raw)
    if magic != DIDX_MAGIC:
        raise IndexCorrupted(f"{path}: not an Antigrafa dynamic index")
    body = raw[_DIDX_HEAD.size :]
    if len(body) % _DIDX_ENTRY.size:
        raise IndexCorrupted(f"{path}: invalid length")
    chunks, start = [], 0
    for end, digest in _DIDX_ENTRY.iter_unpack(body):
        if end <= start:
            raise IndexCorrupted(f"{path}: chunk ends go back ({end} after {start})")
        chunks.append((end - start, digest))
        start = end
    if start != size:
        raise IndexCorrupted(f"{path}: chunks end at {start}, size is {size}")
    return size, chunks


MANIFEST_NAME = "manifest.json"


def write_manifest(directory: Path, manifest: dict) -> None:
    """The manifest is written last: its presence means the backup is complete."""
    data = json.dumps(manifest, indent=2, ensure_ascii=False).encode()
    _atomic_write(Path(directory) / MANIFEST_NAME, data)


def read_manifest(directory: Path) -> dict:
    # Written in UTF-8 (write_manifest): never read in the system's encoding (cp1252 on Windows)
    return json.loads((Path(directory) / MANIFEST_NAME).read_text(encoding="utf-8"))
