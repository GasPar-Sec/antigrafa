"""Files backup of a container on the node: the scan script, its records, the merge.

The script is run for real, locally, on a tree (as on the node, through python3); only
its error paths are run in-process, to make a read fail.
"""

import base64
import errno
import io
import os
import shlex
import string
import subprocess
import sys
import zlib
from types import SimpleNamespace

import pytest
from test_treestore import CHUNK, SMALL, Store, _sample_tree, _write

from antigrafa import filescan, filetree
from antigrafa.catalog import Entry
from antigrafa.chunkstore import digest_of
from antigrafa.filescan import ScanError, ScanStats, TreeMerge, encode_reference, merge, read_records, scan_command
from antigrafa.treestore import build_entries

PACK = 8 * 1024


def _scan(root, previous=(), after=b"", full=False):
    """The script's output for ``root``, against the catalog ``previous``."""
    argv = [sys.executable, "-c", filescan.NODE_SCRIPT, str(CHUNK), str(SMALL), str(root),
            after.hex() or "-", "full" if full else "meta"]
    proc = subprocess.run(argv, input=encode_reference(previous), capture_output=True, check=False)
    assert proc.returncode == 0, proc.stderr.decode(errors="replace")
    return proc.stdout


def _backup(root, store, previous=(), full=False):
    stats = ScanStats()
    out = _scan(root, previous, full=full)
    entries = list(merge(io.BytesIO(out), previous, store.put, SMALL, PACK, stats))
    return entries, stats, _codes(out)


def _codes(out):
    """path -> record code, "F" followed by its pieces' codes ("FSSD")."""
    codes = {}
    for record in read_records(io.BytesIO(out)):
        if record[0] == "U":
            codes[record[1]] = "U"
        elif record[0] == "M":
            codes[record[1].path] = "M"
        else:
            codes[record[1].path] = "F" + "".join("D" if p.data is not None else "S" for p in record[2])
    return codes


def _local(root):
    """The catalog a local walk gives (step 1), with its own store."""
    return list(build_entries(filetree.walk(root, CHUNK, SMALL), Store().put, pack_size=PACK))


def _meta(entries):
    return [(e.path, e.kind, e.mode, e.uid, e.gid, e.mtime_ns, e.ino, e.size, e.target, e.xattrs, e.hash)
            for e in entries]


def _check_contents(root, entries, store):
    """Every file of the catalog has the content of the file in the tree (holes as zeros)."""
    for e in entries:
        if e.kind != "f":
            continue
        data = bytearray(e.size)
        for x in e.extents:
            data[x.offset : x.offset + x.length] = store[x.digest][x.chunk_offset : x.chunk_offset + x.length]
        assert bytes(data) == (root / os.fsdecode(e.path)).read_bytes(), e.path


# --------------------------------------------------------------------------- the script, for real


def test_a_first_scan_gives_the_catalog_of_a_local_walk(tmp_path):
    _sample_tree(tmp_path)
    store = Store()
    entries, stats, codes = _backup(tmp_path, store)

    assert entries == _local(tmp_path)  # same entries, same chunks, same packs
    assert "U" not in codes.values() and codes[b"var/big.bin"] == "FDDDD"
    files = [e for e in entries if e.kind == "f"]
    assert stats.files_read == len(files) and stats.files_reused == 0
    assert stats.bytes_read == stats.sent_bytes == sum(e.stored for e in files)
    _check_contents(tmp_path, entries, store)


def test_a_second_scan_without_change_reads_no_file(tmp_path):
    _sample_tree(tmp_path)
    store = Store()
    first, _, _ = _backup(tmp_path, store)
    chunks = len(store)

    second, stats, codes = _backup(tmp_path, store, first)

    assert second == first
    assert set(codes.values()) == {"U"} and len(codes) == len(first)
    unchanged = sum(e.size for e in first if e.kind == "f")  # their data not sent
    assert stats == ScanStats(entries=len(first), files_reused=len(first), unchanged_bytes=unchanged)
    assert unchanged and stats.files_read == stats.bytes_read == stats.sent_bytes == 0
    assert len(store) == chunks


def test_only_what_changed_is_read_and_sent(tmp_path):
    _sample_tree(tmp_path)
    store = Store()
    first, _, _ = _backup(tmp_path, store)
    big = bytearray((tmp_path / "var" / "big.bin").read_bytes())

    _write(tmp_path / "small.txt", b"hello, world\n")  # new content
    os.utime(tmp_path / "etc" / "conf" / "deep.conf", ns=(1_500_000_000_000_000_000,) * 2)  # metadata only
    big[CHUNK + 7] ^= 1  # one chunk of a large file, same size
    _write(tmp_path / "var" / "big.bin", bytes(big), mtime=1_700_000_000_000_000_000)
    os.rename(tmp_path / "var" / "exact.bin", tmp_path / "var" / "moved.bin")  # same data, new path
    os.remove(tmp_path / "empty")
    _write(tmp_path / "new.txt", b"new file\n")

    second, stats, codes = _backup(tmp_path, store, first)

    assert codes[b"small.txt"] == "FD" and codes[b"new.txt"] == "FD"
    assert codes[b"etc/conf/deep.conf"] == "M"  # read, but its data is where it was
    assert codes[b"var/big.bin"] == "FSDSS"  # only the changed chunk
    assert codes[b"var/moved.bin"] == "FSS"  # renamed: read, nothing sent
    assert codes[b"sparse.img"] == "U" and b"empty" not in codes and b"var/exact.bin" not in codes
    assert stats.sent_bytes == len(b"hello, world\n") + len(b"new file\n") + CHUNK
    assert stats.files_read == 5
    assert _meta(second) == _meta(_local(tmp_path))
    _check_contents(tmp_path, second, store)


def test_a_new_ctime_alone_means_a_new_read(tmp_path):
    _write(tmp_path / "f.txt", b"before", mtime=1_600_000_000_000_000_000)
    store = Store()
    first, _, _ = _backup(tmp_path, store)

    # Same size, the old mtime put back (touch -d): only the ctime tells
    _write(tmp_path / "f.txt", b"after!", mtime=1_600_000_000_000_000_000)
    second, _, codes = _backup(tmp_path, store, first)

    if sys.platform == "win32":
        # Windows' ctime is the creation time: the change goes unseen there (the nodes are Linux)
        assert codes[b"f.txt"] == "U"
    else:
        assert codes[b"f.txt"] == "FD"
        _check_contents(tmp_path, second, store)


def test_a_full_read_reads_every_file_and_sends_only_new_data(tmp_path):
    _sample_tree(tmp_path)
    store = Store()
    first, _, _ = _backup(tmp_path, store)
    chunks = len(store)

    second, stats, codes = _backup(tmp_path, store, first, full=True)

    assert second == first and "U" not in codes.values()
    assert codes[b"var/big.bin"] == "FSSSS" and codes[b"small.txt"] == "M"
    assert stats.files_read == len([e for e in first if e.kind == "f"]) and stats.files_reused == 0
    assert stats.sent_bytes == 0 and len(store) == chunks


def test_a_hard_link_whose_first_path_is_gone_holds_the_content(tmp_path):
    _sample_tree(tmp_path)
    store = Store()
    first, _, _ = _backup(tmp_path, store)

    os.remove(tmp_path / "etc" / "conf" / "deep.conf")
    second, _, codes = _backup(tmp_path, store, first)

    assert codes[b"hard"] == "FD"
    hard = next(e for e in second if e.path == b"hard")
    assert hard.kind == "f" and hard.target == b""
    _check_contents(tmp_path, second, store)


def test_a_scan_cut_short_goes_on_after_the_last_path_received(tmp_path):
    _sample_tree(tmp_path)
    expected, _, _ = _backup(tmp_path, Store())
    out = _scan(tmp_path)
    cut = out.index(b"var/big.bin") + CHUNK + CHUNK // 2  # in the middle of its second chunk

    store = Store()
    tree = TreeMerge([], store.put, SMALL, PACK)
    got = []
    with pytest.raises(ScanError, match="ended early"):
        got.extend(tree.feed(read_records(io.BytesIO(out[:cut]))))
    assert tree.last_path == b"var"  # big.bin was not received whole: it is sent again

    again = _scan(tmp_path, after=tree.last_path)
    assert next(iter(_codes(again))) == b"var/big.bin"
    got.extend(tree.feed(read_records(io.BytesIO(again))))
    got.extend(tree.finish())

    assert got == expected
    _check_contents(tmp_path, got, store)
    # big.bin, read on both connections, is one file read
    assert tree.stats.files_read == sum(e.kind == "f" for e in expected)


def test_unchanged_files_are_credited_as_they_are_taken(tmp_path):
    _sample_tree(tmp_path)
    first, _, _ = _backup(tmp_path, Store())
    _write(tmp_path / "etc" / "hostname", b"changed\n")

    credited = []
    tree = TreeMerge(first, Store().put, SMALL, PACK)
    entries = list(tree.feed(read_records(io.BytesIO(_scan(tmp_path, first))), credit=credited.append))
    entries += tree.finish()

    unchanged = [e for e in first if e.kind == "f" and e.path != b"etc/hostname"]
    assert sorted(credited) == sorted(e.size for e in unchanged if e.size)  # one by one, as taken
    assert sum(credited) == tree.stats.unchanged_bytes
    assert b"etc/hostname" in [e.path for e in entries]


def test_scan_command_runs_the_script_with_its_arguments():
    cmd = scan_command("/rpool/data/subvol-101-disk-0/.zfs/snapshot/s 1", CHUNK, SMALL, after=b"var/log",
                       full=True, prefix="nice -n 19 ")
    argv = shlex.split(cmd)
    assert argv[:6] == ["nice", "-n", "19", "python3", "-c", filescan.NODE_LOADER]
    # the script reaches python3 unchanged, compressed in base64 as the loader's argument
    assert zlib.decompress(base64.b64decode(argv[6])).decode() == filescan.NODE_SCRIPT
    assert argv[7:] == [str(CHUNK), str(SMALL), "/rpool/data/subvol-101-disk-0/.zfs/snapshot/s 1",
                        b"var/log".hex(), "full"]
    assert shlex.split(scan_command("/r", CHUNK))[-2:] == ["-", "meta"]


def test_scan_command_has_nothing_a_command_line_could_rewrite():
    # Sent as text, the script reached the node damaged through Git's ssh on Windows
    cmd = scan_command("/rpool/data/subvol-101-disk-0/.zfs/snapshot/s", CHUNK)
    loader = shlex.quote(filescan.NODE_LOADER)
    assert loader.startswith("'") and "'" not in loader[1:-1] and '"' not in cmd
    rest = cmd.replace(loader, "")
    assert set(rest) <= set(string.ascii_letters + string.digits + "+/=_.- ")
    assert chr(10) not in cmd and chr(92) not in cmd  # no newline, no backslash
    assert len(cmd) < len(filescan.NODE_SCRIPT)


def test_scan_command_runs_as_sent(tmp_path):
    # The command as the node gets it, with this Python in place of python3
    _write(tmp_path / "etc" / "hostname", b"ct")
    argv = shlex.split(scan_command(str(tmp_path), CHUNK, SMALL))
    assert argv[0] == "python3"
    proc = subprocess.run([sys.executable] + argv[1:], input=encode_reference([]), capture_output=True, check=False)
    assert proc.returncode == 0, proc.stderr.decode()
    assert _codes(proc.stdout) == {b".": "M", b"etc": "M", b"etc/hostname": "FD"}


# --------------------------------------------------------------------------- read errors on the node


def _script():
    namespace = {"__name__": "remote"}
    exec(compile(filescan.NODE_SCRIPT, "remote", "exec"), namespace)  # noqa: S102 - our own script
    return namespace


def _run_in_process(namespace, root, previous=()):
    out = io.BytesIO()
    code = namespace["scan"](os.fsencode(str(root)), CHUNK, SMALL, encode_reference(previous), out)
    return code, out.getvalue()


def test_a_path_that_cannot_be_read_stops_the_scan_with_its_name(tmp_path):
    _write(tmp_path / "a.txt", b"a")
    _write(tmp_path / "b.txt", b"b")
    script = _script()
    walk = script["walk"]

    def failing_walk(*args):
        for n in walk(*args):
            yield n
            if n.path == b"a.txt":
                raise OSError(errno.EACCES, "Permission denied", "b.txt")

    script["walk"] = failing_walk
    code, out = _run_in_process(script, tmp_path)
    assert code == 3
    with pytest.raises(ScanError, match=r"a.txt.*Permission denied"):
        list(merge(io.BytesIO(out), [], Store().put))


def test_a_read_error_in_the_middle_of_a_file_stops_the_scan(tmp_path):
    _write(tmp_path / "big.bin", os.urandom(3 * CHUNK))
    script = _script()
    read_at = script["_read_at"]

    def failing_read(fd, offset, length):
        if offset == CHUNK:
            raise OSError(errno.EIO, "Input/output error")
        return read_at(fd, offset, length)

    script["_read_at"] = failing_read
    code, out = _run_in_process(script, tmp_path)
    assert code == 3
    with pytest.raises(ScanError, match=r"big.bin.*Input/output error"):
        list(merge(io.BytesIO(out), [], Store().put))


def test_the_reference_reaches_the_script_as_written():
    script = _script()
    entries = [
        Entry(b".", "d", ino=2, mtime_ns=-5, ctime_ns=7),
        Entry(b"f", "f", ino=3, size=10, hash=b"h" * 32, extents=[filescan.Extent(0, 10, b"d" * 32)]),
        Entry(b"g", "h", ino=3, target=b"f"),
        Entry(b"l", "l", target=b"f"),
    ]
    digests, refs = script["read_reference"](encode_reference(entries))
    assert digests == {b"d" * 32}
    assert list(refs) == [
        ((), ("d", 2, 0, -5, 7, b"", b"")),
        ((b"f",), ("f", 3, 10, 0, 0, b"", b"h" * 32)),
        ((b"g",), ("h", 3, 0, 0, 0, b"f", b"")),
        ((b"l",), ("l", 0, 0, 0, 0, b"", b"")),  # a symlink's target changes its ctime: not sent
    ]
    with pytest.raises(ValueError, match="cut short"):
        list(script["read_reference"](encode_reference(entries)[:-3])[1])


def test_the_page_cache_hint_is_optional(tmp_path, monkeypatch):
    _write(tmp_path / "f", b"data")

    def refused(*args):
        raise OSError(errno.EINVAL, "not supported")

    monkeypatch.setattr(os, "posix_fadvise", refused, raising=False)
    monkeypatch.setattr(os, "POSIX_FADV_DONTNEED", 4, raising=False)
    nodes = {n.path: list(n.pieces()) for n in filetree.walk(tmp_path, CHUNK, SMALL)}
    assert nodes[b"f"] == [(0, b"data")]


# --------------------------------------------------------------------------- invalid answers


def _entry_bytes(path, kind="f", size=0, hash_=b""):
    node = SimpleNamespace(path=path, kind=kind, mode=0o644, uid=0, gid=0, mtime_ns=0, ctime_ns=0, ino=1,
                           size=size, rdev=(0, 0), target=b"", xattrs={b"user.x": b"1"})
    return _script()["_entry"](node, hash_)


def _piece(code, offset, data, digest=None):
    return code + filescan._PIECE.pack(offset, len(data), digest or digest_of(data)) + (data if code == b"D" else b"")


def _end(count):
    return b"E" + filescan._U64.pack(count)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b"", "is python3 installed"),
        (b"Traceback (most recent call last):\n", "is python3 installed"),
        (filescan.MAGIC + b"Z", "invalid record"),
        (filescan.MAGIC + b"M" + _entry_bytes(b"a", kind="d"), "ended early"),
        (filescan.MAGIC + b"M" + _entry_bytes(b"a", kind="d") + _end(2), "2 entries, 1 arrived"),
        (filescan.MAGIC + b"F" + _entry_bytes(b"a", size=3) + _piece(b"D", 0, b"abc", b"x" * 32), "digest mismatch"),
        (filescan.MAGIC + b"F" + _entry_bytes(b"a", size=3) + b"U", "invalid record b'U' in a file"),
        (filescan.MAGIC + b"M" + _entry_bytes(b"a", kind="?"), "unknown entry kind"),
        (filescan.MAGIC + b"X" + filescan._blob(b"a") + filescan._blob(b"gone"), "'a': gone"),
    ],
)
def test_an_invalid_answer_is_refused(body, message):
    with pytest.raises(ScanError, match=message):
        list(merge(io.BytesIO(body), [], Store().put))


def test_records_that_do_not_match_the_previous_catalog_are_refused():
    previous = [Entry(b".", "d"), Entry(b"f", "f", size=3, hash=b"h" * 32)]
    unknown = filescan.MAGIC + b"U" + filescan._blob(b"g") + _end(1)
    with pytest.raises(ScanError, match="not in the previous catalog"):
        list(merge(io.BytesIO(unknown), previous, Store().put))
    other_hash = filescan.MAGIC + b"M" + _entry_bytes(b"f", size=3, hash_=b"o" * 32) + _end(1)
    with pytest.raises(ScanError, match="same content for the node"):
        list(merge(io.BytesIO(other_hash), previous, Store().put))


def test_a_small_file_sent_as_known_chunks_keeps_them():
    # The script never does it, but such a record is still a valid one
    store = Store()
    body = filescan.MAGIC + b"F" + _entry_bytes(b"a", size=3) + _piece(b"S", 0, b"abc") + b"H" + b"h" * 32 + _end(1)
    (entry,) = merge(io.BytesIO(body), [], store.put)
    assert entry.extents == [filescan.Extent(0, 3, digest_of(b"abc"))] and store == {}


def test_a_small_file_that_grew_past_its_pack_starts_a_new_one():
    store = Store()
    first = _piece(b"D", 0, b"a" * 3000)
    grown = _piece(b"D", 0, b"b" * 3000) + _piece(b"D", 3000, b"c" * 3000)
    body = (filescan.MAGIC + b"F" + _entry_bytes(b"a", size=3000) + first + b"H" + b"h" * 32
            + b"F" + _entry_bytes(b"b", size=3000) + grown + b"H" + b"h" * 32 + _end(2))
    a, b = merge(io.BytesIO(body), [], store.put, SMALL, pack_size=7000)
    assert a.extents[0].digest == b.extents[0].digest != b.extents[1].digest
