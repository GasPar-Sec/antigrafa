"""Content-addressed chunk store (SHA-256), deduplicated across all backups.

On-disk layout: ``<root>/.chunks/<first 4 hex>/<sha256 hex>``.
Each file starts with a header (magic + encoding) followed by the data, either raw
or zstd-compressed. The digest is always computed over the raw data.

Quarantine: ``<root>/.chunks/bad/<sha256 hex>.bad``, a damaged chunk that ``verify`` moved
away (an empty file: a chunk it found missing). The chunk is then absent, so a backup that
has its data writes it again; ``to_send_again`` names those a backup must ask its source for
although they did not change. All in one folder: listed at once, where looking for them next
to the chunks would mean reading 65536 folders.
"""

from __future__ import annotations

import hashlib
import logging
import os
import struct
import threading
from pathlib import Path

from . import compress as _compress

log = logging.getLogger(__name__)

MAGIC = b"AGCHUNK1"
ENC_RAW = 0
ENC_ZSTD = 1
_HEADER = struct.Struct("<8sB")
BAD_DIR = "bad"
BAD_SUFFIX = ".bad"


class ChunkCorrupted(Exception):
    pass


def digest_of(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def encode_chunk(data: bytes, level: int) -> bytes:
    """Compress the chunk; keep it raw when compression does not make it smaller."""
    packed = _compress.compress(data, level)
    if len(packed) < len(data):
        return _HEADER.pack(MAGIC, ENC_ZSTD) + packed
    return _HEADER.pack(MAGIC, ENC_RAW) + data


def decode_chunk(blob: bytes) -> bytes:
    if len(blob) < _HEADER.size:
        raise ChunkCorrupted("truncated chunk")
    magic, enc = _HEADER.unpack_from(blob)
    if magic != MAGIC:
        raise ChunkCorrupted("invalid chunk header")
    payload = blob[_HEADER.size :]
    if enc == ENC_RAW:
        return payload
    if enc == ENC_ZSTD:
        try:
            return _compress.decompress(payload)
        except Exception as exc:  # a zstd error: the payload is damaged
            raise ChunkCorrupted(f"undecodable chunk: {exc}") from exc
    raise ChunkCorrupted(f"unknown encoding: {enc}")


class ChunkStore:
    def __init__(self, root: Path, sync_each: bool = False) -> None:
        self.root = Path(root)
        self.chunk_dir = self.root / ".chunks"
        self.bad_dir = self.chunk_dir / BAD_DIR
        self.sync_each = sync_each

    def init(self) -> None:
        self.chunk_dir.mkdir(parents=True, exist_ok=True)

    def path_for(self, digest: bytes) -> Path:
        h = digest.hex()
        return self.chunk_dir / h[:4] / h

    def bad_path(self, digest: bytes) -> Path:
        return self.bad_dir / (digest.hex() + BAD_SUFFIX)

    def has(self, digest: bytes) -> bool:
        """The chunk is stored, with a valid header: one left empty or overwritten (a power
        cut, a failing disk) counts as absent, so it is written again. Its data is not read:
        ``verify`` does that."""
        path = self.path_for(digest)
        try:
            with open(path, "rb", buffering=0) as f:
                head = f.read(_HEADER.size)
        except FileNotFoundError:
            return False
        except OSError:  # cannot tell (Windows: being put in place by another writer)
            return path.exists()
        if len(head) < _HEADER.size:
            return False
        magic, enc = _HEADER.unpack(head)
        return magic == MAGIC and enc in (ENC_RAW, ENC_ZSTD)

    def quarantine(self, digest: bytes) -> bool:
        """Move a damaged chunk away, or note a missing one, so that a backup stores it again.

        It is read once more first: False when it is good after all (a passing error, or a
        backup has just written it again), or when it cannot be read (an I/O error says
        nothing about its content). An OSError: the target refuses the change."""
        try:
            self.read(digest)
            return False
        except FileNotFoundError:
            self.bad_dir.mkdir(exist_ok=True)
            self.bad_path(digest).touch()
        except ChunkCorrupted:
            self.bad_dir.mkdir(exist_ok=True)
            try:
                os.replace(self.path_for(digest), self.bad_path(digest))
            except FileNotFoundError:  # in quarantine already
                pass
        except OSError:
            return False
        return True

    def quarantined(self) -> dict[bytes, Path]:
        """Every chunk in quarantine, stored again since or not."""
        found = {}
        try:
            names = os.listdir(self.bad_dir)
        except FileNotFoundError:
            return found
        for name in names:
            stem = name[: -len(BAD_SUFFIX)]
            if name.endswith(BAD_SUFFIX) and len(stem) == 64:
                try:
                    found[bytes.fromhex(stem)] = self.bad_dir / name
                except ValueError:  # not ours
                    continue
        return found

    def to_send_again(self) -> set[bytes]:
        """Chunks in quarantine that no backup has stored again yet."""
        return {digest for digest in self.quarantined() if not self.has(digest)}

    def write_blob(self, digest: bytes, blob: bytes) -> int:
        """Write an already-encoded chunk. Return the number of bytes written (0 if it existed)."""
        path = self.path_for(digest)
        if self.has(digest):
            return 0
        damaged = path.exists()
        path.parent.mkdir(exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            with open(tmp, "wb") as f:
                f.write(blob)
                if self.sync_each:
                    f.flush()
                    os.fsync(f.fileno())
            os.replace(tmp, path)  # atomic: a chunk is either complete or absent
        except PermissionError:
            tmp.unlink(missing_ok=True)
            # Windows refuses to replace a file that another writer has just put in
            # place (two guests sharing a chunk): same content, so it is already stored.
            if self.has(digest):
                return 0
            raise
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        if damaged:
            log.warning("chunk %s was empty or had an invalid header: written again", digest.hex())
        return len(blob)

    def insert(self, data: bytes, level: int = 3) -> bytes:
        digest = digest_of(data)
        if not self.has(digest):
            self.write_blob(digest, encode_chunk(data, level))
        return digest

    def read(self, digest: bytes) -> bytes:
        """Read a chunk and check that it matches its digest."""
        try:
            blob = self.path_for(digest).read_bytes()
        except FileNotFoundError:
            bad = self.bad_path(digest)
            if bad.exists() and bad.stat().st_size:
                raise ChunkCorrupted(f"{digest.hex()} in quarantine, found damaged by antigrafa verify") from None
            raise
        data = decode_chunk(blob)
        if digest_of(data) != digest:
            raise ChunkCorrupted(f"digest mismatch for {digest.hex()}")
        return data
