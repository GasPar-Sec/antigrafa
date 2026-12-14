"""Files backup of a container, on the node: only the files that changed are read and sent.

Antigrafa sends a script to the node: ``filetree`` (the walk) followed by ``scan``. On its
standard input, the previous catalog cut down to what tells a change (``encode_reference``).
The script walks the snapshot in tree order, the reference alongside it (same order), and
for each path:

- same kind, inode, size, mtime and ctime as in the reference: ``U``, the path alone. The
  file is not opened. The ctime of a snapshot does not move, and it changes when someone
  puts an old mtime back (``touch -d``);
- anything else that is not a file (directory, link, device, fifo): ``M``, the entry;
- a small file (packed): read; same content hash as in the reference, ``M`` (its data is
  where the previous backup put it), otherwise ``F`` and its data;
- a large file: ``F``, then each piece (``filetree``: never across a multiple of the chunk
  size), as ``S`` when its digest is already in the store (any chunk of the previous
  catalog: a renamed file sends no data), otherwise as ``D`` with its data.

Paths that are gone are not sent. ``TreeMerge`` takes the records and the previous catalog
(in the same tree order) and gives the entries of the new catalog, storing the new data as
``treestore.build_entries`` does: large files in chunks of their own, small ones in packs.

A read cut short starts again on a new connection after the last path received whole
(``after``, see ``reconnect.ReconnectingScan``): ``TreeMerge`` keeps its state between
connections, and an entry is only taken once its last record arrived.

Wire format (integers big-endian; ``blob`` = length (4) + bytes)::

    to the script:   count (8), ``count`` digests (32), then per entry:
                     blob path, kind (1), inode (8), size (8), mtime ns (8), ctime ns (8),
                     blob target (hard links only), blob hash; then 0xFFFFFFFF
    from the script: MAGIC, then records, then b"E" + number of U/M/F records (8)
        b"U" + blob path
        b"M" + entry                       (files: their hash; data as before)
        b"F" + entry, then pieces, then b"H" + hash (32)
            b"S" + offset (8) + length (4) + digest (32)
            b"D" + offset (8) + length (4) + digest (32) + data
        b"X" + blob path + blob message    (read error: the scan stops)
        b"P" + milliseconds (8)            (before any record or piece, every second or so: the
                                            node works, with or without anything to send)
    entry = kind (1), mode, uid, gid (4 each), mtime, ctime (8, signed), inode, size (8),
            rdev major, minor (4 each), blob path, blob target, blob hash, xattr count (4),
            then blob name + blob value for each
"""

from __future__ import annotations

import base64
import shlex
import struct
import zlib
from collections import deque
from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from . import filetree
from .catalog import FILE, HARDLINK, KINDS, Entry, Extent, tree_key
from .chunkstore import digest_of
from .treestore import PACK_SIZE, Packer, Put

MAGIC = b"ANTIGRAFA-FILES-1\n"
DIGEST_SIZE = 32
_END = 0xFFFFFFFF
_U32 = struct.Struct(">I")
_U64 = struct.Struct(">Q")
_REF_HEAD = struct.Struct(">cQQqq")
_ENTRY_HEAD = struct.Struct(">cIIIqqQQII")
_PIECE = struct.Struct(">QI32s")

# Appended to the source of ``filetree``: the whole is the script the node runs with its
# own python3 (standard library only). argv: chunk size, small file size, root, the path
# to start after (hex, "-" for none), "full" to read every file or "meta".
_SCAN = r'''

# --------------------------------------------------------------------------- scan

import sys
import time

BEAT = 1.0  # seconds between two b"P"
SCAN_MAGIC = b"ANTIGRAFA-FILES-1\n"
_END = 0xFFFFFFFF
_U32 = struct.Struct(">I")
_U64 = struct.Struct(">Q")
_REF_HEAD = struct.Struct(">cQQqq")
_ENTRY_HEAD = struct.Struct(">cIIIqqQQII")
_PIECE = struct.Struct(">QI32s")


def _tree_key(path):
    return () if path == b"." else tuple(path.split(b"/"))


class _Input:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def take(self, n):
        if self.pos + n > len(self.data):
            raise ValueError("reference cut short")
        value = self.data[self.pos:self.pos + n]
        self.pos += n
        return value

    def u32(self):
        return _U32.unpack(self.take(4))[0]

    def blob(self):
        return self.take(self.u32())


def read_reference(data):
    """The digests already stored, and the reference entries (key, fields) in tree order."""
    inp = _Input(data)
    count = _U64.unpack(inp.take(8))[0]
    digests = set(inp.take(32) for _ in range(count))

    def entries():
        while True:
            n = inp.u32()
            if n == _END:
                return
            path = inp.take(n)
            kind, ino, size, mtime, ctime = _REF_HEAD.unpack(inp.take(_REF_HEAD.size))
            target, digest = inp.blob(), inp.blob()
            yield _tree_key(path), (kind.decode(), ino, size, mtime, ctime, target, digest)

    return digests, entries()


class _Cursor:
    """The reference entry of a path; paths are asked in tree order."""

    def __init__(self, entries):
        self.entries = entries
        self.head = next(entries, None)

    def find(self, key):
        while self.head is not None and self.head[0] < key:
            self.head = next(self.entries, None)
        if self.head is not None and self.head[0] == key:
            return self.head[1]
        return None


def _same(n, ref):
    kind, ino, size, mtime, ctime, target, _ = ref
    return (kind == n.kind and ino == n.ino and size == n.size and mtime == n.mtime_ns
            and ctime == n.ctime_ns and (kind != "h" or target == n.target))


def _blob(value):
    return _U32.pack(len(value)) + value


def _entry(n, digest=b""):
    parts = [
        _ENTRY_HEAD.pack(n.kind.encode(), n.mode, n.uid, n.gid, n.mtime_ns, n.ctime_ns,
                         n.ino, n.size, n.rdev[0], n.rdev[1]),
        _blob(n.path), _blob(n.target), _blob(digest), _U32.pack(len(n.xattrs)),
    ]
    for name in sorted(n.xattrs):
        parts += [_blob(name), _blob(n.xattrs[name])]
    return b"".join(parts)


def _data(out, offset, data):
    out.write(b"D" + _PIECE.pack(offset, len(data), hashlib.sha256(data).digest()))
    out.write(data)


class _Out:
    """The output: tells now and then that the node works, and how long it did. The time
    spent writing is left out: a slow network is what makes a write wait."""

    def __init__(self, raw):
        self.raw, self.writing, self.since = raw, 0.0, time.monotonic()

    def write(self, data):
        start = time.monotonic()
        self.raw.write(data)
        self.writing += time.monotonic() - start

    def flush(self):
        start = time.monotonic()
        self.raw.flush()
        self.writing += time.monotonic() - start

    def beat(self):
        now = time.monotonic()
        if now - self.since < BEAT:
            return
        worked = max(0.0, now - self.since - self.writing)
        self.since, self.writing = now, 0.0
        self.write(b"P" + _U64.pack(int(worked * 1000)))
        self.flush()  # what was found unchanged leaves too, not only once the buffer is full


def scan(root, chunk_size, small, reference, out, after=b"", full=False):
    """Write the records of the tree under ``root``; 0, or 3 after a read error."""
    digests, entries = read_reference(reference)
    cursor = _Cursor(entries)
    after_key = _tree_key(after) if after else None
    out = _Out(out)
    out.write(SCAN_MAGIC)
    count, path = 0, b""
    try:
        for n in walk(root, chunk_size, small):
            out.beat()
            path = n.path
            key = _tree_key(n.path)
            if after_key is not None and key <= after_key:
                continue  # received on a connection before
            ref = cursor.find(key)
            count += 1
            if not full and ref is not None and _same(n, ref):
                out.write(b"U" + _blob(n.path))
            elif n.kind != "f":
                out.write(b"M" + _entry(n))
            elif n.small:
                pieces = list(n.pieces())
                if ref is not None and ref[0] == "f" and ref[6] == n.hash:
                    out.write(b"M" + _entry(n, n.hash))
                    continue
                out.write(b"F" + _entry(n))
                for offset, data in pieces:
                    _data(out, offset, data)
                out.write(b"H" + n.hash)
            else:
                out.write(b"F" + _entry(n))
                for offset, data in n.pieces():
                    out.beat()
                    digest = hashlib.sha256(data).digest()
                    if digest in digests:
                        out.write(b"S" + _PIECE.pack(offset, len(data), digest))
                    else:
                        _data(out, offset, data)
                out.write(b"H" + n.hash)
    except OSError as exc:
        out.write(b"X" + _blob(path) + _blob(str(exc).encode("utf-8", "replace")))
        out.flush()
        return 3
    out.write(b"E" + _U64.pack(count))
    out.flush()
    return 0


if __name__ == "__main__":
    _chunk, _small, _root, _after, _mode = sys.argv[1:6]
    sys.exit(scan(os.fsencode(_root), int(_chunk), int(_small), sys.stdin.buffer.read(),
                  sys.stdout.buffer, b"" if _after == "-" else bytes.fromhex(_after), _mode == "full"))
'''

NODE_SCRIPT = Path(filetree.__file__).read_text(encoding="utf-8") + _SCAN

# What python3 -c runs: a loader without any quote, and the script compressed in base64 as
# its first argument: besides the quotes around the loader, the command holds only
# letters, digits, spaces and "+/=();,._".
# Given as text (13 KB of quotes, backslashes and newlines), the script reached the node
# damaged through Git's ssh on Windows ("unexpected EOF while looking for matching `'")
# while Windows' own OpenSSH passed it unchanged. The loader takes its argument out of
# sys.argv and runs the script as the main module: sys.argv is then what it always was.
NODE_LOADER = "import sys,base64,zlib;exec(zlib.decompress(base64.b64decode(sys.argv.pop(1))))"
NODE_PAYLOAD = base64.b64encode(zlib.compress(NODE_SCRIPT.encode("utf-8"), 9)).decode("ascii")


class ScanError(Exception):
    """The answer of the node is not a valid scan, or the node could not read a file."""


def scan_command(
    root: str, chunk_size: int, small: int = filetree.SMALL, after: bytes = b"", full: bool = False, prefix: str = ""
) -> str:
    """Shell command for the node: the scan of ``root``, after the path ``after`` if given.

    ``prefix`` (``nice``, ``ionice``...) applies to the script. ``full``: every file is
    read, none taken as unchanged (the periodic full read).
    """
    args = [str(int(chunk_size)), str(int(small)), shlex.quote(root), after.hex() or "-", "full" if full else "meta"]
    return f"{prefix}python3 -c {shlex.quote(NODE_LOADER)} {NODE_PAYLOAD} {' '.join(args)}"


def _blob(value: bytes) -> bytes:
    return _U32.pack(len(value)) + value


def encode_reference(entries: Iterable[Entry], lost: Collection[bytes] = frozenset(),
                     left_out: Callable[[bytes], None] | None = None) -> bytes:
    """What the script reads on its standard input: the previous catalog, cut down.

    ``lost``: chunks the store no longer has. A file that needs one is left out, as if it
    were new: the node reads it and sends what is missing. ``left_out(path)``: told each one."""
    digests: dict[bytes, None] = {}
    body = []
    for e in entries:
        whole = True
        for x in e.extents:
            if x.digest in lost:
                whole = False
            else:
                digests[x.digest] = None
        if not whole:
            if left_out is not None:
                left_out(e.path)
            continue
        body.append(_blob(e.path))
        body.append(_REF_HEAD.pack(e.kind.encode(), e.ino, e.size, e.mtime_ns, e.ctime_ns))
        body.append(_blob(e.target if e.kind == HARDLINK else b""))
        body.append(_blob(e.hash))
    return _U64.pack(len(digests)) + b"".join(digests) + b"".join(body) + _U32.pack(_END)


# --------------------------------------------------------------------------- records


@dataclass
class Piece:
    """A piece of a file: ``data`` None when the chunk ``digest`` is already stored (``S``)."""

    offset: int
    length: int
    digest: bytes
    data: bytes | None = None


class _Stream:
    def __init__(self, raw: BinaryIO, worked: Callable[[float], None] | None = None) -> None:
        self.raw = raw
        self.worked = worked

    def take(self, size: int) -> bytes:
        parts, remaining = [], size
        while remaining:
            buf = self.raw.read(remaining)
            if not buf:
                raise ScanError("the scan stream ended early")
            parts.append(buf)
            remaining -= len(buf)
        return b"".join(parts)

    def unpack(self, st: struct.Struct) -> tuple:
        return st.unpack(self.take(st.size))

    def blob(self) -> bytes:
        (n,) = self.unpack(_U32)
        return self.take(n)

    def code(self) -> bytes:
        """The next record's, after the ``P`` records before it."""
        while True:
            code = self.take(1)
            if code != b"P":
                return code
            (worked,) = self.unpack(_U64)
            if self.worked is not None:
                self.worked(worked / 1000)


def _read_entry(s: _Stream) -> Entry:
    kind, mode, uid, gid, mtime, ctime, ino, size, major, minor = s.unpack(_ENTRY_HEAD)
    kind = kind.decode("latin-1")
    if kind not in KINDS:
        raise ScanError(f"unknown entry kind {kind!r}")
    entry = Entry(s.blob(), kind, mode, uid, gid, mtime, ctime, ino, size, rdev=(major, minor))
    entry.target, entry.hash = s.blob(), s.blob()
    (count,) = s.unpack(_U32)
    for _ in range(count):
        name = s.blob()
        entry.xattrs[name] = s.blob()
    return entry


def _read_pieces(s: _Stream, entry: Entry) -> Iterator[Piece]:
    """The pieces of a file up to its ``H`` record, which sets ``entry.hash``."""
    while True:
        code = s.code()
        if code == b"H":
            entry.hash = s.take(DIGEST_SIZE)
            return
        if code == b"X":
            _failed(s)
        if code not in (b"S", b"D"):
            raise ScanError(f"{entry.path!r}: invalid record {code!r} in a file")
        offset, length, digest = s.unpack(_PIECE)
        if code == b"S":
            yield Piece(offset, length, digest)
            continue
        data = s.take(length)
        if digest_of(data) != digest:
            raise ScanError(f"{entry.path!r}: digest mismatch at {offset}, corrupted in transit")
        yield Piece(offset, length, digest, data)


def _failed(s: _Stream) -> None:
    path, message = s.blob(), s.blob()
    raise ScanError(f"{path!r}: {message.decode('utf-8', 'replace')}")


def read_records(stream: BinaryIO, worked: Callable[[float], None] | None = None) -> Iterator[tuple]:
    """("U", path), ("M", entry) or ("F", entry, pieces) for each path, in tree order.

    The pieces of an ``F`` must be read before the next record; ``entry.hash`` is set once
    they all are. Raises ``ScanError`` when the node could not read a file (``X``).
    ``worked(seconds)``: told how long the node worked (``reconnect.Meter.excuse``).
    """
    s = _Stream(stream, worked)
    try:
        magic = s.take(len(MAGIC))
    except ScanError:
        magic = b""
    if magic != MAGIC:
        raise ScanError("unexpected answer from the node (is python3 installed?)")
    count = 0
    while True:
        code = s.code()
        if code == b"E":
            (sent,) = s.unpack(_U64)
            if sent != count:
                raise ScanError(f"the node sent {sent} entries, {count} arrived")
            return
        count += 1
        if code == b"U":
            yield ("U", s.blob())
        elif code == b"M":
            yield ("M", _read_entry(s))
        elif code == b"F":
            entry = _read_entry(s)
            yield ("F", entry, _read_pieces(s, entry))
        elif code == b"X":
            _failed(s)
        else:
            raise ScanError(f"invalid record {code!r}")


# --------------------------------------------------------------------------- merge


@dataclass
class ScanStats:
    entries: int = 0
    files_read: int = 0  # files the node opened
    files_reused: int = 0  # entries taken unchanged from the previous catalog
    bytes_read: int = 0  # file data the node read (holes not counted)
    sent_bytes: int = 0  # file data that crossed the network
    unchanged_bytes: int = 0  # size of the files whose data the node did not send (U, M)
    chunks: int = 0  # new content chunks given to ``put`` (packs included)
    packs: int = 0


class _Previous:
    """The previous catalog, looked up in tree order without consuming the entry found."""

    def __init__(self, entries: Iterable[Entry]) -> None:
        self.entries = iter(entries)
        self.head = next(self.entries, None)

    def find(self, path: bytes) -> Entry | None:
        key = tree_key(path)
        while self.head is not None and tree_key(self.head.path) < key:
            self.head = next(self.entries, None)
        if self.head is not None and self.head.path == path:
            return self.head
        return None


class TreeMerge:
    """The entries of the new catalog, from the records of one or more connections.

    ``feed`` takes the records of one connection; when it fails, ``last_path`` is where the
    next connection starts (``scan_command(after=...)``). ``finish`` gives what waited for
    its pack. ``small`` must be the size given to the script.
    """

    def __init__(
        self,
        previous: Iterable[Entry],
        put: Put,
        small: int = filetree.SMALL,
        pack_size: int = PACK_SIZE,
        stats: ScanStats | None = None,
    ) -> None:
        self.previous = _Previous(previous)
        self.put, self.small = put, small
        self.stats = stats if stats is not None else ScanStats()
        self.packer = Packer(put, pack_size, self.stats)
        self.queue: deque[Entry] = deque()
        self.last_path = b""

    def feed(self, records: Iterable[tuple], credit: Callable[[int], None] | None = None) -> Iterator[Entry]:
        """``credit(n)``: told the size of the files whose data the node did not need to
        send, as each one is taken (``reconnect.Meter.credit``)."""
        for record in records:
            unchanged = self.stats.unchanged_bytes
            entry = self._entry(record)
            if credit is not None and self.stats.unchanged_bytes > unchanged:
                credit(self.stats.unchanged_bytes - unchanged)
            self.last_path = entry.path
            self.stats.entries += 1
            self.queue.append(entry)
            while self.queue and not any(not x.digest for x in self.queue[0].extents):
                yield self.queue.popleft()

    def finish(self) -> Iterator[Entry]:
        self.packer.seal()
        while self.queue:
            yield self.queue.popleft()

    def _entry(self, record: tuple) -> Entry:
        code = record[0]
        if code == "U":
            entry = self.previous.find(record[1])
            if entry is None:
                raise ScanError(f"{record[1]!r}: unchanged for the node, but not in the previous catalog")
            self.stats.files_reused += 1
            if entry.kind == FILE:
                self.stats.unchanged_bytes += entry.size
            return entry
        entry = record[1]
        if code == "M":
            if entry.kind == FILE:
                before = self.previous.find(entry.path)
                if before is None or before.kind != FILE or before.hash != entry.hash:
                    raise ScanError(f"{entry.path!r}: same content for the node, not in the previous catalog")
                entry.extents = list(before.extents)
                self.stats.files_read += 1
                self.stats.bytes_read += entry.stored
                self.stats.unchanged_bytes += entry.size
            return entry
        self._file(entry, record[2])
        self.stats.files_read += 1  # once whole: a file cut short is read again, counted once
        return entry

    def _file(self, entry: Entry, pieces: Iterable[Piece]) -> None:
        if entry.size < self.small:
            # Whole before it goes into a pack: a connection cut in the middle leaves nothing
            self._pack(entry, list(pieces))
        else:
            for piece in pieces:
                self._count(piece)
                if piece.data is not None:
                    self.put(piece.digest, piece.data)
                    self.stats.chunks += 1
                entry.extents.append(Extent(piece.offset, piece.length, piece.digest))

    def _pack(self, entry: Entry, pieces: list[Piece]) -> None:
        if not self.packer.fits(entry.size):
            self.packer.seal()
        for piece in pieces:
            self._count(piece)
            if piece.data is None:  # never sent for a small file; taken as is if it ever is
                entry.extents.append(Extent(piece.offset, piece.length, piece.digest))
                continue
            if not self.packer.fits(piece.length):
                self.packer.seal()
            entry.extents.append(self.packer.add(piece.offset, piece.data))

    def _count(self, piece: Piece) -> None:
        self.stats.bytes_read += piece.length
        if piece.data is not None:
            self.stats.sent_bytes += piece.length


def merge(
    stream: BinaryIO,
    previous: Iterable[Entry],
    put: Put,
    small: int = filetree.SMALL,
    pack_size: int = PACK_SIZE,
    stats: ScanStats | None = None,
) -> Iterator[Entry]:
    """The new catalog's entries from one scan stream (no new connection)."""
    tree = TreeMerge(previous, put, small, pack_size, stats)
    yield from tree.feed(read_records(stream))
    yield from tree.finish()

