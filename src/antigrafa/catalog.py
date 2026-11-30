"""Catalog of a file tree: one entry per path, its metadata, and where its content is.

The ``files`` format of a container disk: instead of one tar archive cut into chunks,
each file is cut on its own and the catalog lists, for each path, the chunks that hold
its content (``Extent``). A file that changes then touches only its own chunks, never
those of the files after it.

The catalog itself is stored as chunks. Entries come in tree order (each directory
before what it holds, names sorted by bytes) and the catalog is cut after an entry
chosen by its path, not by its position: an entry added or changed only changes the
chunk it is in, so the catalog deduplicates from one backup to the next.

Encoding: ``MAGIC``, then one record per entry, ``u32 length`` + body (``_HEAD``, then
path, symlink or hard link target, content digest, xattrs, extents). Little-endian.
"""

from __future__ import annotations

import struct
import zlib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field

MAGIC = b"AGCATLG1"

# Kinds of entries
FILE, DIR, SYMLINK, HARDLINK, BLOCK, CHAR, FIFO = "f", "d", "l", "h", "b", "c", "p"
KINDS = frozenset((FILE, DIR, SYMLINK, HARDLINK, BLOCK, CHAR, FIFO))

DIGEST_SIZE = 32

# Where the catalog is cut: after an entry whose path hash is a multiple of CUT_EVERY,
# once the chunk has CUT_MIN bytes; never more than CUT_MAX (unless one entry alone is
# larger). About 120 bytes per entry: a chunk every 4096 entries, about 0.5 MiB.
CUT_MIN = 64 * 1024
CUT_MAX = 4 * 1024 * 1024
CUT_EVERY = 4096

_U32 = struct.Struct("<I")
# kind, mode, uid, gid, mtime (ns), ctime (ns), inode, size, rdev major, rdev minor
_HEAD = struct.Struct("<cIIIqqQQII")
# offset in the file, length, chunk digest, offset in the chunk
_EXTENT = struct.Struct("<QI32sI")


class CatalogCorrupted(Exception):
    pass


@dataclass
class Extent:
    """``length`` bytes of the file at ``offset``, found at ``chunk_offset`` in chunk ``digest``."""

    offset: int
    length: int
    digest: bytes
    chunk_offset: int = 0


@dataclass
class Entry:
    """One path of the tree. ``ino`` and ``ctime_ns`` only tell a change; never restored."""

    path: bytes  # relative to the root, b"." for the root itself
    kind: str
    mode: int = 0  # permission bits, setuid, setgid and sticky included
    uid: int = 0
    gid: int = 0
    mtime_ns: int = 0
    ctime_ns: int = 0
    ino: int = 0
    size: int = 0  # files: logical size, holes included
    target: bytes = b""  # symlink: its target; hard link: the path that holds the content
    rdev: tuple[int, int] = (0, 0)  # devices: major, minor
    xattrs: dict[bytes, bytes] = field(default_factory=dict)  # raw, POSIX ACLs included
    hash: bytes = b""  # files: SHA-256 of the content (see filetree)
    extents: list[Extent] = field(default_factory=list)  # files: data, in file order

    @property
    def stored(self) -> int:
        """Bytes of content in chunks (less than ``size`` for a sparse file)."""
        return sum(x.length for x in self.extents)


def tree_key(path: bytes) -> tuple[bytes, ...]:
    """Sort key of the catalog: tree order, each directory before what it holds."""
    return () if path == b"." else tuple(path.split(b"/"))


def _blob(value: bytes) -> bytes:
    return _U32.pack(len(value)) + value


def encode_entry(entry: Entry) -> bytes:
    """One record: ``u32 length`` + body."""
    if entry.kind not in KINDS:
        raise ValueError(f"unknown kind {entry.kind!r}")
    parts = [
        _HEAD.pack(
            entry.kind.encode(), entry.mode, entry.uid, entry.gid, entry.mtime_ns, entry.ctime_ns,
            entry.ino, entry.size, *entry.rdev,
        ),
        _blob(entry.path), _blob(entry.target), _blob(entry.hash),
        _U32.pack(len(entry.xattrs)),
    ]
    for name in sorted(entry.xattrs):
        parts += [_blob(name), _blob(entry.xattrs[name])]
    parts.append(_U32.pack(len(entry.extents)))
    for x in entry.extents:
        if len(x.digest) != DIGEST_SIZE:
            raise ValueError(f"{entry.path!r}: extent without its chunk digest")
        parts.append(_EXTENT.pack(x.offset, x.length, x.digest, x.chunk_offset))
    body = b"".join(parts)
    return _U32.pack(len(body)) + body


class _Reader:
    def __init__(self, body: bytes) -> None:
        self.body, self.pos = body, 0

    def take(self, n: int) -> bytes:
        if self.pos + n > len(self.body):
            raise CatalogCorrupted("truncated entry")
        value = self.body[self.pos : self.pos + n]
        self.pos += n
        return value

    def unpack(self, st: struct.Struct) -> tuple:
        return st.unpack(self.take(st.size))

    def blob(self) -> bytes:
        (n,) = self.unpack(_U32)
        return self.take(n)


def decode_entry(body: bytes) -> Entry:
    """The body of one record (without its length)."""
    r = _Reader(body)
    kind, mode, uid, gid, mtime, ctime, ino, size, major, minor = r.unpack(_HEAD)
    try:
        kind = kind.decode()
    except UnicodeDecodeError:
        kind = "?"
    if kind not in KINDS:
        raise CatalogCorrupted(f"unknown kind {kind!r}")
    entry = Entry(r.blob(), kind, mode, uid, gid, mtime, ctime, ino, size, rdev=(major, minor))
    entry.target, entry.hash = r.blob(), r.blob()
    (count,) = r.unpack(_U32)
    for _ in range(count):
        name = r.blob()
        entry.xattrs[name] = r.blob()
    (count,) = r.unpack(_U32)
    for _ in range(count):
        entry.extents.append(Extent(*r.unpack(_EXTENT)))
    if r.pos != len(body):
        raise CatalogCorrupted(f"{entry.path!r}: {len(body) - r.pos} bytes left in the entry")
    return entry


def _cut_after(path: bytes) -> bool:
    return zlib.crc32(path) % CUT_EVERY == 0


def catalog_chunks(entries: Iterable[Entry]) -> Iterator[bytes]:
    """The encoded catalog, cut into chunks after entries chosen by their path."""
    buf = bytearray(MAGIC)
    for entry in entries:
        record = encode_entry(entry)
        if buf and len(buf) + len(record) > CUT_MAX:  # a record larger than that: a chunk of its own
            yield bytes(buf)
            buf.clear()
        buf += record
        if len(buf) >= CUT_MIN and _cut_after(entry.path):
            yield bytes(buf)
            buf.clear()
    if buf:
        yield bytes(buf)


def read_catalog(chunks: Iterable[bytes]) -> Iterator[Entry]:
    """Entries of a catalog given as its chunks, in order (records may span chunks)."""
    buf = bytearray()
    started = False
    for data in chunks:
        buf += data
        if not started:
            if len(buf) < len(MAGIC):
                continue
            if bytes(buf[: len(MAGIC)]) != MAGIC:
                raise CatalogCorrupted("not an Antigrafa catalog")
            del buf[: len(MAGIC)]
            started = True
        pos = 0
        while len(buf) - pos >= _U32.size:
            (n,) = _U32.unpack_from(buf, pos)
            if len(buf) - pos - _U32.size < n:
                break
            yield decode_entry(bytes(buf[pos + _U32.size : pos + _U32.size + n]))
            pos += _U32.size + n
        del buf[:pos]
    if not started:
        raise CatalogCorrupted("empty catalog")
    if buf:
        raise CatalogCorrupted(f"truncated catalog ({len(buf)} bytes after the last entry)")
