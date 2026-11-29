import os
import random

import pytest

from antigrafa import catalog
from antigrafa.catalog import (
    MAGIC,
    CatalogCorrupted,
    Entry,
    Extent,
    catalog_chunks,
    decode_entry,
    encode_entry,
    read_catalog,
    tree_key,
)
from antigrafa.index import IndexCorrupted, read_dynamic_index, write_dynamic_index


def _make_entries():
    return [
        Entry(b".", "d", 0o755, mtime_ns=1_700_000_000_123_456_789),
        Entry(b"bin", "l", 0o777, target=b"usr/bin"),
        Entry(b"dev", "d", 0o755),
        Entry(b"dev/null", "c", 0o666, rdev=(1, 3)),
        Entry(b"dev/sda", "b", 0o660, gid=6, rdev=(8, 0)),
        Entry(b"etc", "d", 0o755, xattrs={b"user.note": b"\x00\xffraw", b"security.selinux": b"x"}),
        Entry(b"etc/hostname", "f", 0o644, 100000, 100000, 5, 6, 7, 9, hash=os.urandom(32),
              extents=[Extent(0, 9, os.urandom(32), 4096)]),
        Entry(b"etc/hosts", "h", 0o644, target=b"etc/hostname"),
        Entry("etc/café".encode() + b"\xff", "f", 0o4755, mtime_ns=-5, size=3 << 30, hash=os.urandom(32),
              extents=[Extent(0, 1 << 20, os.urandom(32)), Extent(2 << 30, 4096, os.urandom(32))]),
        Entry(b"run/fifo", "p", 0o600),
    ]


ENTRIES = _make_entries()


def _entries():
    return list(ENTRIES)


def test_entries_come_back_as_written():
    for entry in _entries():
        record = encode_entry(entry)
        assert decode_entry(record[4:]) == entry
    assert list(read_catalog(catalog_chunks(_entries()))) == _entries()


def test_records_may_span_chunks():
    data = b"".join(catalog_chunks(_entries()))
    for cut in (3, 7, len(MAGIC) + 5, 100, len(data) - 1):  # in the magic, in a length, in a body
        assert list(read_catalog([data[:cut], b"", data[cut:]])) == _entries()
    assert list(read_catalog(data[i : i + 1] for i in range(len(data)))) == _entries()


def test_empty_tree_is_a_valid_catalog():
    assert list(read_catalog(catalog_chunks([]))) == []


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"", "empty catalog"),
        (b"NOTACATA" + b"\0" * 8, "not an Antigrafa catalog"),
        (MAGIC + b"\x05\x00\x00\x00abc", "truncated catalog"),
        (MAGIC + encode_entry(Entry(b"a", "f"))[:-1], "truncated catalog"),
    ],
)
def test_damaged_catalog_is_refused(data, message):
    with pytest.raises(CatalogCorrupted, match=message):
        list(read_catalog([data]))


def test_damaged_entry_is_refused():
    record = bytearray(encode_entry(Entry(b"a", "f")))
    record[4] = ord("z")  # kind
    with pytest.raises(CatalogCorrupted, match="unknown kind"):
        decode_entry(bytes(record[4:]))
    body = encode_entry(Entry(b"a", "f"))[4:]
    with pytest.raises(CatalogCorrupted, match="bytes left"):
        decode_entry(body + b"x")
    with pytest.raises(CatalogCorrupted, match="truncated entry"):
        decode_entry(body[:-1])


def test_entry_without_its_chunk_digest_is_not_written():
    with pytest.raises(ValueError, match="without its chunk digest"):
        encode_entry(Entry(b"a", "f", extents=[Extent(0, 1, b"")]))
    with pytest.raises(ValueError, match="unknown kind"):
        encode_entry(Entry(b"a", "s"))


def test_tree_order_puts_a_directory_before_what_it_holds():
    paths = [b"a.txt", b"a/b", b".", b"a", b"a/b/c", b"a-b", b"Z"]
    # bytes order alone would put "a.txt" (0x2e) before "a/b" (0x2f) but after "a"
    assert sorted(paths, key=tree_key) == [b".", b"Z", b"a", b"a/b", b"a/b/c", b"a-b", b"a.txt"]


def _tree(count, seed=7):
    rnd = random.Random(seed)
    entries = [Entry(b".", "d", 0o755)]
    for i in range(count):
        path = f"var/lib/data/{i // 100:04d}/file-{i:06d}".encode()
        entries.append(Entry(path, "f", 0o644, size=rnd.randrange(1 << 20), mtime_ns=rnd.getrandbits(60),
                             hash=rnd.randbytes(32), extents=[Extent(0, 100, rnd.randbytes(32))]))
    return entries


def test_catalog_is_cut_by_content_so_a_change_stays_in_its_chunk():
    entries = _tree(60_000)
    before = list(catalog_chunks(entries))
    assert 4 <= len(before) <= 40
    assert all(catalog.CUT_MIN <= len(c) <= catalog.CUT_MAX for c in before[:-1])

    changed = list(entries)
    changed[30_000] = Entry(changed[30_000].path, "f", 0o600, size=1)  # chmod and truncate
    changed.insert(45_000, Entry(b"var/lib/data/0449/new-file", "f", 0o644))  # one file added
    del changed[10_000]  # one removed
    after = list(catalog_chunks(changed))

    new = set(after) - set(before)
    assert len(new) <= 3 * 2  # each change: its chunk, and at most the next one
    assert list(read_catalog(after)) == changed


def test_dynamic_index_keeps_the_chunks(tmp_path):
    chunks = [(5, os.urandom(32)), (1, os.urandom(32)), (4 << 20, os.urandom(32))]
    write_dynamic_index(tmp_path / "rootfs.catalog.didx", chunks)
    size, back = read_dynamic_index(tmp_path / "rootfs.catalog.didx")
    assert size == 5 + 1 + (4 << 20) and back == chunks
    write_dynamic_index(tmp_path / "empty.didx", [])
    assert read_dynamic_index(tmp_path / "empty.didx") == (0, [])
    with pytest.raises(ValueError):
        write_dynamic_index(tmp_path / "x.didx", [(0, os.urandom(32))])


def test_damaged_dynamic_index_is_refused(tmp_path):
    path = tmp_path / "x.didx"
    write_dynamic_index(path, [(10, b"a" * 32), (10, b"b" * 32)])
    good = path.read_bytes()

    def check(raw, message):
        path.write_bytes(raw)
        with pytest.raises(IndexCorrupted, match=message):
            read_dynamic_index(path)

    check(good[:10], "truncated index")
    check(b"AGFIDX01" + good[8:], "not an Antigrafa dynamic index")
    check(good[:-1], "invalid length")
    check(good[:16] + good[56:] + good[16:56], "chunk ends go back")  # 20 before 10
    check(good[:8] + (99).to_bytes(8, "little") + good[16:], "size is 99")
