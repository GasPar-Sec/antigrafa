"""A file tree into the chunk store: content chunks, then the catalog that points to them.

``build_entries`` takes the nodes of ``filetree.walk`` (or, later, what the node sends
for them) and stores their content:

- a large file: each piece is a chunk of its own (pieces never cross a multiple of the
  chunk size in the file, so an unchanged region is an unchanged chunk);
- a small file: its data goes into a pack, a chunk shared with the other small files
  read around it, up to ``pack_size``. A file is never split between two packs.

Entries come out in the order of the nodes; one whose pack is not full yet waits, and
those after it too.

``put(digest, data)`` stores a chunk (it may already exist: content-addressed).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass

from .catalog import CatalogCorrupted, Entry, Extent, catalog_chunks, read_catalog
from .chunkstore import digest_of

PACK_SIZE = 4 * 1024 * 1024

Put = Callable[[bytes, bytes], None]


@dataclass
class TreeStats:
    entries: int = 0
    files: int = 0
    bytes_read: int = 0  # file data read (holes not counted)
    chunks: int = 0  # content chunks given to ``put`` (packs included)
    packs: int = 0


def entry_of(node) -> Entry:
    """The catalog entry of a ``filetree.Node``, without its content."""
    return Entry(
        path=node.path, kind=node.kind, mode=node.mode, uid=node.uid, gid=node.gid,
        mtime_ns=node.mtime_ns, ctime_ns=node.ctime_ns, ino=node.ino, size=node.size,
        target=node.target, rdev=node.rdev, xattrs=dict(node.xattrs),
    )


class _Packer:
    def __init__(self, put: Put, pack_size: int, stats: TreeStats) -> None:
        self.put, self.pack_size, self.stats = put, pack_size, stats
        self.data = bytearray()
        self.waiting: list[Extent] = []  # extents in the pack being filled

    def add(self, offset: int, data: bytes) -> Extent:
        extent = Extent(offset, len(data), b"", len(self.data))
        self.data += data
        self.waiting.append(extent)
        return extent

    def fits(self, size: int) -> bool:
        return not self.data or len(self.data) + size <= self.pack_size

    def seal(self) -> None:
        if not self.data:
            return
        data = bytes(self.data)
        digest = digest_of(data)
        self.put(digest, data)
        for extent in self.waiting:
            extent.digest = digest
        self.data.clear()
        self.waiting.clear()
        self.stats.chunks += 1
        self.stats.packs += 1


def _waits(entry: Entry) -> bool:
    return any(not x.digest for x in entry.extents)


def build_entries(nodes: Iterable, put: Put, pack_size: int = PACK_SIZE, stats: TreeStats | None = None) -> Iterator[Entry]:
    """Catalog entries of ``nodes``, their content stored (see the module docstring)."""
    stats = stats if stats is not None else TreeStats()
    packer = _Packer(put, pack_size, stats)
    queue: deque[Entry] = deque()
    for node in nodes:
        entry = entry_of(node)
        stats.entries += 1
        if node.kind == "f":
            stats.files += 1
            if node.small and not packer.fits(node.size):
                packer.seal()
            for offset, data in node.pieces():
                stats.bytes_read += len(data)
                if node.small:
                    if not packer.fits(len(data)):  # the file grew past what fits
                        packer.seal()
                    entry.extents.append(packer.add(offset, data))
                else:
                    digest = digest_of(data)
                    put(digest, data)
                    stats.chunks += 1
                    entry.extents.append(Extent(offset, len(data), digest))
            entry.hash = node.hash
        queue.append(entry)
        while queue and not _waits(queue[0]):
            yield queue.popleft()
    packer.seal()
    yield from queue


def store_catalog(entries: Iterable[Entry], put: Put) -> list[tuple[int, bytes]]:
    """Store the catalog; (length, digest) of its chunks, for the dynamic index."""
    chunks = []
    for data in catalog_chunks(entries):
        digest = digest_of(data)
        put(digest, data)
        chunks.append((len(data), digest))
    return chunks


def load_catalog(chunks: Iterable[tuple[int, bytes]], get: Callable[[bytes], bytes]) -> Iterator[Entry]:
    """Entries of a stored catalog; ``chunks`` as ``read_dynamic_index`` gives them."""

    def data() -> Iterator[bytes]:
        for length, digest in chunks:
            blob = get(digest)
            if len(blob) != length:
                raise CatalogCorrupted(f"catalog chunk {digest.hex()}: {len(blob)} bytes instead of {length}")
            yield blob

    return read_catalog(data())
