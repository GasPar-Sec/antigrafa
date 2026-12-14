"""Files backup of a container: walk, store, catalog, then the tar of the restore.

The round trip runs everywhere with Python's tarfile; where GNU tar is installed (Linux,
the nodes), the archive also goes through the very command a restore runs on the node.
"""

import io
import os
import shutil
import stat
import struct
import subprocess
import sys
import tarfile

import pytest

from antigrafa import filetree, tarstream
from antigrafa.catalog import Entry, Extent
from antigrafa.chunkstore import digest_of
from antigrafa.tarstream import TarError, acl_text, tar_stream
from antigrafa.treestore import TreeStats, build_entries, load_catalog, store_catalog

KiB = 1024
CHUNK = 64 * KiB
SMALL = 16 * KiB


class Store(dict):
    def put(self, digest, data):
        assert digest == digest_of(data)
        self.setdefault(digest, data)


class FakeNode:
    """What ``filetree.walk`` gives, from memory: ``pieces`` as (offset, data)."""

    def __init__(self, path, kind="f", pieces=(), size=None, small=None, **meta):
        self.path, self.kind = path, kind
        self._pieces = list(pieces)
        self.size = size if size is not None else sum(len(d) for _, d in self._pieces)
        self.small = small if small is not None else self.size < SMALL
        self.mode, self.uid, self.gid = meta.get("mode", 0o644), 0, 0
        self.mtime_ns = self.ctime_ns = self.ino = 0
        self.target, self.rdev, self.xattrs = meta.get("target", b""), (0, 0), {}
        self.hash = b""

    def pieces(self):
        yield from self._pieces
        self.hash = b"h" * 32


# --------------------------------------------------------------------------- store


def test_small_files_share_packs_and_large_ones_get_chunks():
    store = Store()
    stats = TreeStats()
    big = [(0, b"A" * CHUNK), (CHUNK, b"B" * 100)]
    nodes = [
        FakeNode(b".", "d"),
        FakeNode(b"a", pieces=[(0, b"x" * 3000)]),
        FakeNode(b"b", pieces=[(0, b"y" * 3000)]),
        FakeNode(b"big", pieces=big, small=False),
        FakeNode(b"c", pieces=[(0, b"z" * 3000)]),
        FakeNode(b"empty"),
        FakeNode(b"link", "l", target=b"a"),
    ]
    entries = list(build_entries(nodes, store.put, pack_size=7000, stats=stats))

    assert [e.path for e in entries] == [n.path for n in nodes]  # order kept
    a, b, bigf, c = entries[1], entries[2], entries[3], entries[4]
    assert a.extents[0].digest == b.extents[0].digest  # one pack
    assert (a.extents[0].chunk_offset, b.extents[0].chunk_offset) == (0, 3000)
    assert c.extents[0].digest != a.extents[0].digest  # did not fit: a new pack, not split
    assert store[a.extents[0].digest] == b"x" * 3000 + b"y" * 3000
    assert [x.digest for x in bigf.extents] == [digest_of(d) for _, d in big]
    assert [(x.offset, x.length, x.chunk_offset) for x in bigf.extents] == [(0, CHUNK, 0), (CHUNK, 100, 0)]
    assert entries[5].extents == [] and entries[5].hash == b"h" * 32
    assert stats == TreeStats(entries=7, files=5, bytes_read=9000 + CHUNK + 100, chunks=4, packs=2)


def test_entries_wait_for_their_pack_but_keep_their_order():
    store = Store()
    seen = []

    def nodes():
        yield FakeNode(b"a", pieces=[(0, b"1" * 10)])
        seen.append("b")
        yield FakeNode(b"b", "d")
        seen.append("c")
        yield FakeNode(b"c", pieces=[(0, b"2" * 10)])

    out = build_entries(nodes(), store.put)
    first = next(out)  # "a" waits for its pack: nothing comes out until the end
    assert seen == ["b", "c"] and first.path == b"a" and first.extents[0].digest
    assert [e.path for e in out] == [b"b", b"c"]


def test_catalog_goes_through_the_store():
    store = Store()
    entries = list(build_entries([FakeNode(b".", "d"), FakeNode(b"f", pieces=[(0, b"data")])], store.put))
    chunks = store_catalog(entries, store.put)
    assert list(load_catalog(chunks, store.__getitem__)) == entries
    with pytest.raises(Exception, match="instead of"):
        list(load_catalog([(chunks[0][0] + 1, chunks[0][1])], store.__getitem__))


# --------------------------------------------------------------------------- walk


def _write(path, data=b"", mtime=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mtime is not None:
        os.utime(path, ns=(mtime, mtime))


def _sample_tree(root):
    """Files of every size, nested directories; links and special files where possible.

    Returns what this system could make: {"symlink", "hardlink", "fifo", "sparse", "xattr", "acl"}.
    """
    _write(root / "empty")
    _write(root / "small.txt", b"hello\n", mtime=1_600_000_000_123_456_700)
    _write(root / "etc" / "conf" / "deep.conf", os.urandom(5000))
    _write(root / "var" / "big.bin", os.urandom(3 * CHUNK + 1234))
    _write(root / "var" / "exact.bin", os.urandom(2 * CHUNK))
    _write(root / ("café " * 30).strip(), b"long name")  # > 100 characters
    (root / "emptydir").mkdir()
    os.chmod(root / "var" / "exact.bin", 0o640)
    made = set()
    try:
        os.symlink("small.txt", root / "to-small")
        os.symlink("nowhere/at/all", root / "dangling")
        made.add("symlink")
    except (OSError, NotImplementedError):  # Windows without the right to make symlinks
        pass
    os.link(root / "etc" / "conf" / "deep.conf", root / "hard")
    made.add("hardlink")
    if hasattr(os, "mkfifo"):
        os.mkfifo(root / "fifo")
        made.add("fifo")
    with open(root / "sparse.img", "wb") as f:  # data, hole, data, hole to the end
        f.write(b"S" * 5000)
        f.seek(4 * CHUNK)
        f.write(b"T" * 7000)
        f.truncate(10 * CHUNK)
    with open(root / "sparse.img", "rb") as f:
        if len(filetree.data_regions(f.fileno(), 10 * CHUNK)) == 2:
            made.add("sparse")
    if hasattr(os, "setxattr"):
        try:
            os.setxattr(root / "small.txt", "user.antigrafa", b"\x00\xffvalue")
            made.add("xattr")
        except OSError:
            pass
        acl = struct.pack("<I", 2) + b"".join(
            struct.pack("<HHI", tag, perm, uid)
            for tag, perm, uid in [(1, 7, 0xFFFFFFFF), (2, 4, 1234), (4, 4, 0xFFFFFFFF), (0x10, 4, 0xFFFFFFFF), (0x20, 0, 0xFFFFFFFF)]
        )
        try:
            os.setxattr(root / "etc", "system.posix_acl_access", acl)
            made.add("acl")
        except OSError:
            pass
    return made


def test_walk_lists_the_tree_in_order_and_cuts_files_on_chunk_boundaries(tmp_path):
    made = _sample_tree(tmp_path)
    nodes = []
    for n in filetree.walk(tmp_path, CHUNK, SMALL):
        pieces = list(n.pieces())
        nodes.append((n, pieces))
    paths = [n.path for n, _ in nodes]
    assert paths[0] == b"." and paths.index(b"etc") < paths.index(b"etc/conf") < paths.index(b"etc/conf/deep.conf")
    assert paths == [b"."] + sorted(paths[1:], key=lambda p: p.split(b"/"))
    kinds = {n.path: n for n, _ in nodes}

    big, big_pieces = next((n, p) for n, p in nodes if n.path == b"var/big.bin")
    assert not big.small and [(o, len(d)) for o, d in big_pieces] == [(0, CHUNK), (CHUNK, CHUNK), (2 * CHUNK, CHUNK), (3 * CHUNK, 1234)]
    assert b"".join(d for _, d in big_pieces) == (tmp_path / "var" / "big.bin").read_bytes()
    assert len(big.hash) == 32
    small, small_pieces = next((n, p) for n, p in nodes if n.path == b"small.txt")
    assert small.small and small_pieces == [(0, b"hello\n")] and small.mtime_ns == 1_600_000_000_123_456_700
    assert kinds[b"empty"].size == 0 and kinds[b"emptydir"].kind == "d"
    assert stat.S_IMODE(os.stat(tmp_path / "var" / "exact.bin").st_mode) == kinds[b"var/exact.bin"].mode
    # the second path of an inode points to the first, in tree order
    assert kinds[b"etc/conf/deep.conf"].kind == "f" and kinds[b"hard"].kind == "h"
    assert kinds[b"hard"].target == b"etc/conf/deep.conf" and kinds[b"hard"].size == 0
    if "symlink" in made:
        assert kinds[b"to-small"].kind == "l" and kinds[b"to-small"].target == b"small.txt"
    if "fifo" in made:
        assert kinds[b"fifo"].kind == "p"
    if "sparse" in made:  # only data is read (regions as the file system tells them: whole blocks)
        sparse = [p for n, p in nodes if n.path == b"sparse.img"][0]
        assert [o for o, _ in sparse] == [0, 4 * CHUNK] and sum(len(d) for _, d in sparse) < 2 * CHUNK
        assert sparse[0][1][:5001] == b"S" * 5000 + bytes(1) and sparse[1][1][:7001] == b"T" * 7000 + bytes(1)
    if "xattr" in made:
        assert kinds[b"small.txt"].xattrs[b"user.antigrafa"] == b"\x00\xffvalue"


def test_a_change_in_a_file_changes_only_its_own_chunks(tmp_path):
    data = bytearray(os.urandom(4 * CHUNK))
    _write(tmp_path / "db", bytes(data))
    _write(tmp_path / "log", b"line\n" * 100)

    def digests():
        store = Store()
        entries = {e.path: e for e in build_entries(filetree.walk(tmp_path, CHUNK, SMALL), store.put)}
        return [x.digest for x in entries[b"db"].extents]

    before = digests()
    data[2 * CHUNK + 10] ^= 1  # one page of the database
    _write(tmp_path / "db", bytes(data))
    _write(tmp_path / "log", b"line\n" * 101)  # and the log grew
    after = digests()
    assert [a == b for a, b in zip(before, after)] == [True, True, False, True]


def test_walk_needs_a_directory(tmp_path):
    _write(tmp_path / "f")
    with pytest.raises(NotADirectoryError):
        list(filetree.walk(tmp_path / "f", CHUNK))


# --------------------------------------------------------------------------- tar


def test_acl_as_tar_writes_it():
    blob = struct.pack("<I", 2) + b"".join(
        struct.pack("<HHI", *e) for e in [(1, 7, 0xFFFFFFFF), (2, 5, 1000), (4, 4, 0xFFFFFFFF), (8, 6, 33), (0x10, 7, 0xFFFFFFFF), (0x20, 1, 0xFFFFFFFF)]
    )
    assert acl_text(blob) == "user::rwx\nuser:1000:r-x\ngroup::r--\ngroup:33:rw-\nmask::rwx\nother::--x"
    with pytest.raises(TarError, match="version"):
        acl_text(struct.pack("<I", 1))
    with pytest.raises(TarError, match="invalid ACL"):
        acl_text(blob[:-1])
    with pytest.raises(TarError, match="unknown ACL tag"):
        acl_text(struct.pack("<IHHI", 2, 0x40, 0, 0))


def _archive(entries, store):
    raw = b"".join(tar_stream(entries, store.__getitem__))
    assert len(raw) % 512 == 0
    return tarfile.open(fileobj=io.BytesIO(raw), encoding="utf-8", errors="surrogateescape")


def test_headers_keep_what_tar_keeps():
    d = digest_of(b"abc")
    store = Store({d: b"abc"})
    name = b"dir/\xffodd-" + b"n" * 120
    entries = [
        Entry(b".", "d", 0o755, mtime_ns=5),
        Entry(name, "f", 0o4750, 1000, 2000, 1_600_000_000_000_000_001, size=3, extents=[Extent(0, 3, d)],
              xattrs={b"user.x": b"\xff\x00v", b"system.posix_acl_default": struct.pack("<IHHI", 2, 1, 7, 0xFFFFFFFF)}),
        Entry(b"hard", "h", 0o644, target=name),
        Entry(b"sym", "l", 0o777, target=b"../\xfftarget"),
        Entry(b"null", "c", 0o666, rdev=(1, 3)),
        Entry(b"sda", "b", 0o660, rdev=(8, 16)),
        Entry(b"pipe", "p", 0o600),
    ]
    t = _archive(entries, store)
    m = {x.name: x for x in t.getmembers()}
    odd = "./dir/\udcffodd-" + "n" * 120
    f = m[odd]
    assert f.isfile() and f.mode == 0o4750 and (f.uid, f.gid) == (1000, 2000) and f.size == 3
    assert f.pax_headers["mtime"] == "1600000000.000000001"
    assert f.pax_headers["SCHILY.xattr.user.x"] == "\udcff\x00v"
    assert f.pax_headers["SCHILY.acl.default"] == "user::rwx"
    assert t.extractfile(f).read() == b"abc"
    assert m["./hard"].islnk() and m["./hard"].linkname == odd
    assert m["./sym"].issym() and m["./sym"].linkname == "../\udcfftarget"
    assert m["./null"].ischr() and (m["./null"].devmajor, m["./null"].devminor) == (1, 3)
    assert m["./sda"].isblk() and (m["./sda"].devmajor, m["./sda"].devminor) == (8, 16)
    assert m["./pipe"].isfifo()
    assert m["."].isdir() and m["."].pax_headers["mtime"] == "0.000000005"


def test_sparse_file_keeps_its_holes():
    a, b = b"A" * 1000, b"B" * 600
    store = Store({digest_of(a): a, digest_of(b): b})
    entries = [
        Entry(b"disk.img", "f", 0o600, size=1 << 20, extents=[Extent(4096, 1000, digest_of(a)), Extent(8192, 600, digest_of(b))]),
        Entry(b"holes-only", "f", 0o600, size=12345),
        Entry(b"ends-with-data", "f", 0o600, size=8192 + 600, extents=[Extent(8192, 600, digest_of(b))]),
    ]
    t = _archive(entries, store)
    m = {x.name: x for x in t.getmembers()}
    img = m["./disk.img"]
    assert img.size == 1 << 20 and img.sparse == [(4096, 1000), (8192, 600), (1 << 20, 0)]
    content = t.extractfile(img).read()
    assert content == bytes(4096) + a + bytes(8192 - 5096) + b + bytes((1 << 20) - 8792)
    assert t.extractfile(m["./holes-only"]).read() == bytes(12345)
    assert t.extractfile(m["./ends-with-data"]).read() == bytes(8192) + b


def test_content_that_does_not_match_its_entry_stops_the_archive():
    d = digest_of(b"abc")
    beyond = Entry(b"f", "f", size=3, extents=[Extent(0, 3, d, chunk_offset=1)])  # past the chunk's end
    with pytest.raises(TarError, match="too short"):
        b"".join(tar_stream([beyond], Store({d: b"abc"}).__getitem__))
    with pytest.raises(TarError, match="too short"):  # the chunk is not what the catalog says
        b"".join(tar_stream([Entry(b"f", "f", size=3, extents=[Extent(0, 3, d)])], {d: b"ab"}.__getitem__))
    with pytest.raises(TarError, match="unknown kind"):
        tarstream.header(Entry(b"s", "s"))


def test_chunks_are_read_once_for_the_files_of_a_pack():
    store = Store()
    nodes = [FakeNode(b".", "d")] + [FakeNode(f"f{i}".encode(), pieces=[(0, bytes([i]) * 100)]) for i in range(50)]
    entries = list(build_entries(nodes, store.put))
    reads = []

    def read(digest):
        reads.append(digest)
        return store[digest]

    b"".join(tar_stream(entries, read))
    assert len(reads) == 1


# --------------------------------------------------------------------------- round trip


def _gnu_tar():
    """GNU tar of a Linux system, as on the nodes (the restore command needs its options), or None.

    Not Git's GNU tar on Windows: it takes no Windows path, and the restore never runs there.
    """
    tar = shutil.which("tar")
    if tar is None or not sys.platform.startswith("linux"):
        return None
    out = subprocess.run([tar, "--version"], capture_output=True, text=True, check=False).stdout
    return tar if "GNU tar" in out else None


def _snapshot(root):
    """What a restore must give back, per path."""
    out = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            st = os.lstat(full)
            item = {"type": stat.S_IFMT(st.st_mode), "mode": stat.S_IMODE(st.st_mode)}
            if stat.S_ISLNK(st.st_mode):
                item["target"] = os.readlink(full)
            elif stat.S_ISREG(st.st_mode):
                item["data"] = open(full, "rb").read()
                item["mtime"] = st.st_mtime_ns
            if hasattr(os, "listxattr"):
                try:
                    item["xattrs"] = {n: os.getxattr(full, n, follow_symlinks=False)
                                      for n in os.listxattr(full, follow_symlinks=False)}
                except OSError:
                    pass
            out[rel] = item
    return out


def test_tree_comes_back_from_the_catalog(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    made = _sample_tree(source)
    store = Store()
    entries = list(build_entries(filetree.walk(source, CHUNK, SMALL), store.put, pack_size=8 * KiB))
    catalog = store_catalog(entries, store.put)
    archive = b"".join(tar_stream(load_catalog(catalog, store.__getitem__), store.__getitem__))
    expected = _snapshot(source)

    # Python's tarfile, everywhere
    out = tmp_path / "python"
    out.mkdir()
    with tarfile.open(fileobj=io.BytesIO(archive), encoding="utf-8", errors="surrogateescape") as t:
        links = {m.name.removeprefix("./"): m.linkname for m in t if m.issym()}
        t.extractall(out, filter="fully_trusted")
    got = _snapshot(out)
    assert got.keys() == expected.keys()
    for path, item in expected.items():
        assert got[path].get("data") == item.get("data"), path
        assert got[path]["type"] == item["type"], path
        if "target" in item:
            assert links[path] == item["target"], path  # in the archive, on every system
            target = got[path]["target"]
            if sys.platform == "win32":  # from Python 3.15, tarfile makes the link with "\\"
                target = target.replace("\\", "/")
            assert target == item["target"], path
        if sys.platform != "win32":  # Windows keeps no Unix modes nor nanoseconds
            assert got[path]["mode"] == item["mode"], path
            if "mtime" in item:  # tarfile reads it as a float: nanoseconds only from GNU tar, below
                assert abs(got[path]["mtime"] - item["mtime"]) < 1000, path

    # The command a restore runs on the node, where GNU tar is
    tar = _gnu_tar()
    if tar is None:
        return
    out = tmp_path / "gnu"
    out.mkdir()
    subprocess.run([tar, "--numeric-owner", "--xattrs", "--xattrs-include=*", "--acls", "-xpf", "-", "-C", str(out)],
                   input=archive, check=True)
    assert _snapshot(out) == expected
    if "sparse" in made:  # the holes are made again, not written
        assert os.stat(out / "sparse.img").st_blocks * 512 < 10 * CHUNK
    assert os.stat(out / "hard").st_ino == os.stat(out / "etc" / "conf" / "deep.conf").st_ino


def test_a_file_that_shrinks_while_read_is_an_error(tmp_path):
    _write(tmp_path / "f", os.urandom(3 * CHUNK))
    walk = filetree.walk(tmp_path, CHUNK, SMALL)
    next(walk)  # "."
    node = next(walk)
    with open(tmp_path / "f", "r+b") as f:  # after lstat, before the read: only on a live tree
        f.truncate(CHUNK + 10)
    with pytest.raises(OSError, match="instead of"):
        list(node.pieces())


def test_holes_unknown_to_the_file_system_mean_a_whole_read(tmp_path, monkeypatch):
    _write(tmp_path / "f", b"x" * 5000)
    with open(tmp_path / "f", "rb") as f:
        assert filetree.data_regions(f.fileno(), 0) == []
        monkeypatch.setattr(filetree.os, "SEEK_DATA", 3, raising=False)
        monkeypatch.setattr(filetree.os, "SEEK_HOLE", 4, raising=False)

        def refuse(fd, pos, how):
            raise OSError(22, "Invalid argument")  # EINVAL: no SEEK_DATA here

        monkeypatch.setattr(filetree.os, "lseek", refuse)
        assert filetree.data_regions(f.fileno(), 5000) == [(0, 5000)]

        def hole_to_the_end(fd, pos, how):
            raise OSError(6, "No such device or address")  # ENXIO: no data after pos

        monkeypatch.setattr(filetree.os, "lseek", hole_to_the_end)
        monkeypatch.setattr(filetree.errno, "ENXIO", 6)
        assert filetree.data_regions(f.fileno(), 5000) == []
        monkeypatch.delattr(filetree.os, "SEEK_DATA")
        assert filetree.data_regions(f.fileno(), 5000) == [(0, 5000)]


def test_extended_attributes_that_cannot_be_read(monkeypatch, tmp_path):
    monkeypatch.setattr(filetree.os, "listxattr", lambda *a, **k: (_ for _ in ()).throw(OSError(95, "unsupported")), raising=False)
    assert filetree.read_xattrs(os.fsencode(tmp_path)) == {}
    monkeypatch.setattr(filetree.os, "listxattr", lambda *a, **k: ["user.gone", "user.kept"], raising=False)

    def getxattr(path, name, follow_symlinks=True):
        if name == "user.gone":
            raise OSError(filetree.errno.ENODATA, "removed since listed")
        return b"v"

    monkeypatch.setattr(filetree.os, "getxattr", getxattr, raising=False)
    assert filetree.read_xattrs(os.fsencode(tmp_path)) == {b"user.kept": b"v"}
    monkeypatch.delattr(filetree.os, "listxattr")
    assert filetree.read_xattrs(os.fsencode(tmp_path)) == {}


def test_a_snapshot_mounted_when_first_read_is_walked_whole(tmp_path, monkeypatch):
    # ZFS mounts .zfs/snapshot/<name> when it is first read. Before that, its lstat gives
    # the device of the automount point (seen on a node: 47, then 142 for the root and
    # everything in it): taken then, the walk entered no directory and gave 22 entries.
    _write(tmp_path / "etc" / "hostname", b"ct")
    _write(tmp_path / "usr" / "bin" / "tool", b"x")
    root = os.fsencode(tmp_path)
    real_lstat, real_listdir = os.lstat, os.listdir
    mounted = []

    class Unmounted:
        def __init__(self, st):
            self._st = st
            self.st_dev = st.st_dev + 1

        def __getattr__(self, name):
            return getattr(self._st, name)

    def listdir(path):
        if os.fsencode(path) == root:
            mounted.append(True)
        return real_listdir(path)

    def lstat(path, *args, **kwargs):
        st = real_lstat(path, *args, **kwargs)
        return Unmounted(st) if os.fsencode(path) == root and not mounted else st

    monkeypatch.setattr(filetree.os, "listdir", listdir)
    monkeypatch.setattr(filetree.os, "lstat", lstat)
    paths = [n.path for n in filetree.walk(tmp_path, CHUNK, SMALL)]
    assert paths == [b".", b"etc", b"etc/hostname", b"usr", b"usr/bin", b"usr/bin/tool"]
