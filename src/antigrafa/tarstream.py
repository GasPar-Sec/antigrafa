"""A tar archive made from a catalog, for ``tar -x`` on the node (the restore of a container).

The archive is what ``tar --xattrs --acls --numeric-owner`` would have made of the tree:

- pax headers: modification time to the nanosecond, numeric owners, long and non-UTF-8
  names (``hdrcharset=BINARY``);
- extended attributes as ``SCHILY.xattr.<name>``; POSIX ACLs, kept raw in the catalog
  (``system.posix_acl_access`` / ``_default``), as text in ``SCHILY.acl.access`` /
  ``SCHILY.acl.default``, which is what ``tar --acls`` reads;
- hard links to the first path of their inode, symlinks, devices, fifos;
- sparse files in the GNU sparse 1.0 format: ``tar -x`` makes the holes again instead
  of writing zeros.

``read_chunk(digest)`` gives the data of a chunk; the last few are kept, since the
small files of a pack come one after the other.
"""

from __future__ import annotations

import struct
import tarfile
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator

from .catalog import BLOCK, CHAR, DIR, FIFO, FILE, HARDLINK, SYMLINK, Entry

BLOCK_SIZE = tarfile.BLOCKSIZE  # 512
CACHED_CHUNKS = 4

ACL_ACCESS = b"system.posix_acl_access"
ACL_DEFAULT = b"system.posix_acl_default"

_TYPES = {
    FILE: tarfile.REGTYPE,
    DIR: tarfile.DIRTYPE,
    SYMLINK: tarfile.SYMTYPE,
    HARDLINK: tarfile.LNKTYPE,
    BLOCK: tarfile.BLKTYPE,
    CHAR: tarfile.CHRTYPE,
    FIFO: tarfile.FIFOTYPE,
}

# Linux ACL xattr: u32 version (2), then (u16 tag, u16 permissions, u32 id) per entry
_ACL_VERSION = 2
_ACL_HEAD = struct.Struct("<I")
_ACL_ENTRY = struct.Struct("<HHI")
_ACL_TAGS = {0x01: ("user", False), 0x02: ("user", True), 0x04: ("group", False),
             0x08: ("group", True), 0x10: ("mask", False), 0x20: ("other", False)}


class TarError(Exception):
    pass


def acl_text(blob: bytes) -> str:
    """A ``system.posix_acl_*`` value as ``tar --acls --numeric-owner`` writes it."""
    if len(blob) < _ACL_HEAD.size or (len(blob) - _ACL_HEAD.size) % _ACL_ENTRY.size:
        raise TarError(f"invalid ACL ({len(blob)} bytes)")
    (version,) = _ACL_HEAD.unpack_from(blob)
    if version != _ACL_VERSION:
        raise TarError(f"ACL version {version}, expected {_ACL_VERSION}")
    lines = []
    for tag, perm, uid in _ACL_ENTRY.iter_unpack(blob[_ACL_HEAD.size :]):
        if tag not in _ACL_TAGS:
            raise TarError(f"unknown ACL tag {tag:#x}")
        name, qualified = _ACL_TAGS[tag]
        rights = ("r" if perm & 4 else "-") + ("w" if perm & 2 else "-") + ("x" if perm & 1 else "-")
        lines.append(f"{name}:{uid if qualified else ''}:{rights}")
    return "\n".join(lines)


def _text(value: bytes) -> str:
    # tarfile writes pax values back with the same error handler: the bytes come out unchanged
    return value.decode("utf-8", "surrogateescape")


def _name(path: bytes) -> str:
    return "./" if path == b"." else "./" + _text(path)


def _regions(entry: Entry) -> list[tuple[int, int]]:
    """Data regions of a file: its extents, the touching ones merged."""
    regions: list[list[int]] = []
    for x in entry.extents:
        if regions and regions[-1][0] + regions[-1][1] == x.offset:
            regions[-1][1] += x.length
        else:
            regions.append([x.offset, x.length])
    return [(o, n) for o, n in regions]


def _is_sparse(entry: Entry) -> bool:
    return entry.kind == FILE and entry.stored != entry.size


def _sparse_map(entry: Entry) -> bytes:
    """GNU sparse 1.0: the count, then offset and length of each region, padded to a block."""
    regions = _regions(entry)
    end = regions[-1][0] + regions[-1][1] if regions else 0
    if end < entry.size or not regions:
        regions.append((entry.size, 0))  # as GNU tar does: the size, when a hole ends the file
    text = f"{len(regions)}\n" + "".join(f"{o}\n{n}\n" for o, n in regions)
    return _padded(text.encode())


def _padded(data: bytes) -> bytes:
    return data + bytes(-len(data) % BLOCK_SIZE)


def header(entry: Entry) -> bytes:
    """The header block(s) of one entry, pax extended header included."""
    if entry.kind not in _TYPES:
        raise TarError(f"{entry.path!r}: unknown kind {entry.kind!r}")
    info = tarfile.TarInfo(_name(entry.path))
    info.type = _TYPES[entry.kind]
    info.mode = entry.mode
    info.uid, info.gid = entry.uid, entry.gid
    info.uname = info.gname = ""
    seconds, nanoseconds = divmod(entry.mtime_ns, 1_000_000_000)
    info.mtime = seconds
    pax = {"mtime": f"{seconds}.{nanoseconds:09d}" if nanoseconds else str(seconds)}
    if entry.kind == SYMLINK:
        info.linkname = _text(entry.target)
    elif entry.kind == HARDLINK:
        info.linkname = _name(entry.target)
    elif entry.kind in (BLOCK, CHAR):
        info.devmajor, info.devminor = entry.rdev
    elif entry.kind == FILE:
        info.size = entry.size
        if _is_sparse(entry):
            # As GNU tar names it (with 0 for its PID); the real name is in the pax header
            parent, _, base = entry.path.rpartition(b"/")
            folder = "./" + _text(parent) + "/" if parent else "./"
            info.name = folder + "GNUSparseFile.0/" + _text(base)
            info.size = len(_sparse_map(entry)) + entry.stored
            pax.update({
                "GNU.sparse.major": "1",
                "GNU.sparse.minor": "0",
                "GNU.sparse.name": _name(entry.path),
                "GNU.sparse.realsize": str(entry.size),
            })
    for name, value in sorted(entry.xattrs.items()):
        if name == ACL_ACCESS:
            pax["SCHILY.acl.access"] = acl_text(value)
        elif name == ACL_DEFAULT:
            pax["SCHILY.acl.default"] = acl_text(value)
        else:
            pax["SCHILY.xattr." + _text(name)] = _text(value)
    info.pax_headers = pax
    return info.tobuf(tarfile.PAX_FORMAT, "utf-8", "surrogateescape")


class ChunkCache:
    """The last chunks read, by digest."""

    def __init__(self, read_chunk: Callable[[bytes], bytes], size: int = CACHED_CHUNKS) -> None:
        self.read_chunk, self.size = read_chunk, size
        self._chunks: OrderedDict[bytes, bytes] = OrderedDict()

    def get(self, digest: bytes) -> bytes:
        data = self._chunks.get(digest)
        if data is None:
            data = self.read_chunk(digest)
            self._chunks[digest] = data
            if len(self._chunks) > self.size:
                self._chunks.popitem(last=False)
        else:
            self._chunks.move_to_end(digest)
        return data


def file_data(entry: Entry, chunks: ChunkCache) -> Iterator[bytes]:
    """The stored content of a file (its data regions, holes left out), extent by extent."""
    for x in entry.extents:
        data = chunks.get(x.digest)
        piece = data[x.chunk_offset : x.chunk_offset + x.length]
        if len(piece) != x.length:
            raise TarError(f"{entry.path!r}: chunk {x.digest.hex()} too short for its extent at {x.offset}")
        yield piece


def tar_stream(entries: Iterable[Entry], read_chunk: Callable[[bytes], bytes]) -> Iterator[bytes]:
    """The archive, piece by piece (headers, data, padding), ending with two zero blocks."""
    chunks = ChunkCache(read_chunk)
    for entry in entries:
        yield header(entry)
        if entry.kind != FILE:
            continue
        sparse = _is_sparse(entry)
        if sparse:
            yield _sparse_map(entry)
        written = 0
        for piece in file_data(entry, chunks):
            written += len(piece)
            yield piece
        if not sparse and written != entry.size:
            raise TarError(f"{entry.path!r}: {written} bytes of content instead of {entry.size}")
        if written % BLOCK_SIZE:
            yield bytes(BLOCK_SIZE - written % BLOCK_SIZE)
    yield bytes(2 * BLOCK_SIZE)
