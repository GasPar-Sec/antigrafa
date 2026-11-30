"""Walks a file tree and reads its files, as the source host will do it.

Standard library only, and no import from Antigrafa: this module is meant to run on
the node (sent as a script), where only python3 is available.

``walk(root)`` gives one ``Node`` per path, in tree order (each directory before what
it holds, names sorted by bytes), without leaving the file system of ``root`` (like
``tar --one-file-system``: a mount point is listed, not entered). Sockets are skipped,
as tar does. A file's content is read only when its ``pieces()`` are, so that a file
known to be unchanged is never opened:

- a file is read by pieces that never cross a multiple of ``chunk_size`` in the file:
  the same content gives the same pieces wherever it is, whatever changed elsewhere;
- holes are not read (``SEEK_DATA`` / ``SEEK_HOLE``): only data regions are;
- a file smaller than ``small`` comes as one piece per data region, for packing.
"""

from __future__ import annotations

import errno
import hashlib
import os
import stat
import struct
from collections.abc import Iterator

SMALL = 1024 * 1024  # bytes: smaller files are packed together
_PIECE_HEAD = struct.Struct("<QQ")  # offset, length: hashed before each piece

_KINDS = {
    stat.S_IFREG: "f",
    stat.S_IFDIR: "d",
    stat.S_IFLNK: "l",
    stat.S_IFBLK: "b",
    stat.S_IFCHR: "c",
    stat.S_IFIFO: "p",
}


class Node:
    """One path of the tree: its metadata, and its content through ``pieces()``.

    ``kind``: "f" file, "d" directory, "l" symlink, "h" hard link (to ``target``, the
    first path of the same inode), "b"/"c" block/character device, "p" fifo.
    ``hash`` (files): SHA-256 of the (offset, length, data) of each piece, once read.
    """

    __slots__ = (
        "path", "full", "kind", "mode", "uid", "gid", "mtime_ns", "ctime_ns", "ino", "size",
        "target", "rdev", "xattrs", "small", "hash", "_chunk_size",
    )

    def __init__(self, path: bytes, full: bytes, kind: str, st: os.stat_result, chunk_size: int, small: int):
        self.path, self.full, self.kind = path, full, kind
        self.mode = stat.S_IMODE(st.st_mode)
        self.uid, self.gid = st.st_uid, st.st_gid
        self.mtime_ns, self.ctime_ns = st.st_mtime_ns, st.st_ctime_ns
        self.ino = st.st_ino
        self.size = st.st_size if kind == "f" else 0
        self.target = b""
        self.rdev = (os.major(st.st_rdev), os.minor(st.st_rdev)) if kind in ("b", "c") else (0, 0)
        self.xattrs: dict[bytes, bytes] = {}
        self.small = kind == "f" and self.size < small
        self.hash = b""
        self._chunk_size = chunk_size

    def pieces(self) -> Iterator[tuple[int, bytes]]:
        """(offset in the file, data) of each piece, in file order; sets ``hash`` at the end."""
        if self.kind != "f":
            return
        h = hashlib.sha256()
        fd = os.open(self.full, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
        try:
            self._check_size(fd)
            for start, end in data_regions(fd, self.size):
                step = end - start if self.small else self._chunk_size
                offset = start
                while offset < end:
                    # Up to the next multiple of the step (from the region start for small files)
                    stop = min(end, offset + step if self.small else (offset // step + 1) * step)
                    data = _read_at(fd, offset, stop - offset)
                    if len(data) != stop - offset:
                        raise OSError(errno.EIO, f"{self.path!r}: {len(data)} bytes at {offset} instead of {stop - offset}")
                    h.update(_PIECE_HEAD.pack(offset, len(data)))
                    h.update(data)
                    yield offset, data
                    offset = stop
            self._check_size(fd)
        finally:
            _drop_cache(fd)
            os.close(fd)
        self.hash = h.digest()

    def _check_size(self, fd: int) -> None:
        # On a snapshot, never; a file that changes size while read would be cut short
        # silently (its holes are asked to the file system as it is now)
        size = os.fstat(fd).st_size
        if size != self.size:
            raise OSError(errno.EIO, f"{self.path!r}: {size} bytes instead of {self.size}, changed while read")


def _drop_cache(fd: int) -> None:
    """Leave the page cache as it was: a backup must not push the guests' pages out."""
    if hasattr(os, "posix_fadvise"):
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        except OSError:
            pass


def _read_at(fd: int, offset: int, length: int) -> bytes:
    if hasattr(os, "pread"):
        parts = []
        while length:
            data = os.pread(fd, length, offset)
            if not data:
                break
            parts.append(data)
            offset += len(data)
            length -= len(data)
        return b"".join(parts)
    os.lseek(fd, offset, os.SEEK_SET)
    parts = []
    while length:
        data = os.read(fd, length)
        if not data:
            break
        parts.append(data)
        length -= len(data)
    return b"".join(parts)


def data_regions(fd: int, size: int) -> list[tuple[int, int]]:
    """(start, end) of each region holding data; the whole file when holes are unknown."""
    if size == 0:
        return []
    seek_data, seek_hole = getattr(os, "SEEK_DATA", None), getattr(os, "SEEK_HOLE", None)
    if seek_data is None or seek_hole is None:
        return [(0, size)]
    regions: list[tuple[int, int]] = []
    pos = 0
    while pos < size:
        try:
            start = os.lseek(fd, pos, seek_data)
        except OSError as exc:
            if exc.errno == errno.ENXIO:  # no data after pos: a hole up to the end
                break
            return [(0, size)]  # the file system does not tell holes
        if start >= size:
            break
        end = min(os.lseek(fd, start, seek_hole), size)
        regions.append((start, end))
        pos = end
    return regions


def read_xattrs(full: bytes) -> dict[bytes, bytes]:
    """Extended attributes, POSIX ACLs included (``system.posix_acl_*``), raw."""
    if not hasattr(os, "listxattr"):
        return {}
    try:
        names = os.listxattr(full, follow_symlinks=False)
    except OSError:  # not supported here, or not on a symlink
        return {}
    attrs = {}
    for name in names:
        try:
            attrs[os.fsencode(name)] = os.getxattr(full, name, follow_symlinks=False)
        except OSError as exc:
            if exc.errno != errno.ENODATA:  # removed since listed: only on a live tree
                raise
    return attrs


def walk(root: str | bytes, chunk_size: int, small: int = SMALL) -> Iterator[Node]:
    """Every path under ``root`` (``.`` first), in tree order; see the module docstring.

    Read each node's ``pieces()`` (or not) before asking for the next node.
    """
    root = os.fsencode(root)
    # List the root before its lstat: a ZFS snapshot (.zfs/snapshot/<name>) is mounted
    # when first read, and before that its lstat gives the device of the automount point.
    # Taken then, root_dev would match no directory of the snapshot: not one entered.
    top_names = sorted(os.listdir(root))
    st = os.lstat(root)
    root_dev = st.st_dev
    first_path: dict[tuple[int, int], bytes] = {}  # (dev, inode) -> path holding the content

    def node(rel: bytes, full: bytes, st: os.stat_result) -> Node | None:
        kind = _KINDS.get(stat.S_IFMT(st.st_mode))
        if kind is None:  # socket
            return None
        n = Node(rel, full, kind, st, chunk_size, small)
        if kind == "l":
            n.target = os.readlink(full)
        elif kind == "f" and st.st_nlink > 1:
            key = (st.st_dev, st.st_ino)
            if key in first_path:
                n.kind, n.target, n.size, n.small = "h", first_path[key], 0, False
            else:
                first_path[key] = rel
        n.xattrs = read_xattrs(full)
        return n

    top = node(b".", root, st)
    if top is None or top.kind != "d":
        raise NotADirectoryError(f"{root!r} is not a directory")
    yield top
    stack: list[tuple[bytes, Iterator[bytes]]] = [(b"", iter(top_names))]
    while stack:
        prefix, names = stack[-1]
        name = next(names, None)
        if name is None:
            stack.pop()
            continue
        rel = prefix + name
        full = os.path.join(root, rel)
        st = os.lstat(full)
        n = node(rel, full, st)
        if n is None:
            continue
        yield n
        if n.kind == "d" and st.st_dev == root_dev:
            stack.append((rel + b"/", iter(sorted(os.listdir(full)))))
