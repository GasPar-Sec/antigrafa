"""Damaged chunks: ``verify`` puts them in quarantine, and the next backup stores them again,
even when nothing changed on the source."""

import io
import json
import logging
import os

import pytest
from test_cli import SNAP, _reset_logging, backup, config, repo_dir  # noqa: F401 - fixtures
from test_files_backup import TreeDisk, _archive, _latest, clock, repo, tree  # noqa: F401 - fixtures
from test_files_backup import _args as _verify_args
from test_files_backup import _backup as _files_backup
from test_incremental import CHUNK, REFERENCE, _namespace, _node, _sha, _zvol
from test_jobs import HashedDisk, MemoryPlatform, _run

from antigrafa import chunkstore, cli, delta, garbage
from antigrafa.chunkstore import ChunkCorrupted, ChunkStore, digest_of, encode_chunk
from antigrafa.delta import NOT_READ, NOT_STORED, DeltaError, encode_changed, read_records
from antigrafa.index import read_dynamic_index, read_index
from antigrafa.platforms.base import Guest
from antigrafa.targets import INSTANCE_FILE
from antigrafa.treestore import load_catalog

MiB = 1024 * 1024
DAMAGED = encode_chunk(b"something else", 3)  # a valid header, the wrong data


@pytest.fixture
def store(tmp_path):
    s = ChunkStore(tmp_path / "store")
    s.init()
    return s


# --------------------------------------------------------------------------- the store


@pytest.mark.parametrize("left", [b"", b"AGCH", bytes(5000), b"AGCHUNK1\x07data"])
def test_a_chunk_that_is_empty_or_has_an_invalid_header_is_written_again(store, left, caplog):
    digest = store.insert(b"data" * 100)
    store.path_for(digest).write_bytes(left)
    assert not store.has(digest)
    assert store.insert(b"data" * 100) == digest
    assert store.read(digest) == b"data" * 100
    assert f"chunk {digest.hex()} was empty or had an invalid header: written again" in caplog.text


def test_the_chunk_of_no_data_is_a_whole_chunk(store):
    assert store.has(store.insert(b""))


def test_a_chunk_that_cannot_be_opened_is_not_taken_as_absent(store, monkeypatch):
    digest = store.insert(b"data")

    def refused(*args, **kwargs):
        raise PermissionError(13, "in use")

    monkeypatch.setattr(chunkstore, "open", refused, raising=False)
    assert store.has(digest)


def test_a_damaged_chunk_goes_to_quarantine_until_it_is_stored_again(store):
    digest = store.insert(b"data")
    store.path_for(digest).write_bytes(DAMAGED)
    assert store.quarantine(digest)
    assert store.bad_path(digest).read_bytes() == DAMAGED and not store.path_for(digest).exists()
    assert store.quarantine(digest)  # again: still there
    assert store.to_send_again() == {digest}
    with pytest.raises(ChunkCorrupted, match="in quarantine, found damaged"):
        store.read(digest)
    store.insert(b"data")
    assert store.to_send_again() == set() and store.read(digest) == b"data"


def test_a_missing_chunk_is_noted_and_still_said_to_be_missing(store):
    digest = digest_of(b"gone")
    assert store.quarantine(digest) and store.to_send_again() == {digest}
    with pytest.raises(FileNotFoundError):
        store.read(digest)


def test_a_chunk_that_is_good_or_cannot_be_read_stays_in_place(store, monkeypatch):
    digest = store.insert(b"data")
    assert not store.quarantine(digest)

    def failing(self, digest):
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(ChunkStore, "read", failing)
    assert not store.quarantine(digest)
    assert store.path_for(digest).exists() and store.to_send_again() == set()


def test_other_files_in_the_quarantine_folder_are_ignored(store):
    store.bad_dir.mkdir()
    for name in ("note.txt", "short.bad", "z" * 64 + ".bad"):
        (store.bad_dir / name).write_bytes(b"x")
    assert store.quarantined() == {}


# --------------------------------------------------------------------------- what the source sends


def test_a_chunk_the_store_lost_is_read_although_the_volume_says_it_did_not_change(tmp_path):
    data = os.urandom(CHUNK * 6)
    image = tmp_path / "disk.img"
    image.write_bytes(data)
    reference = [_sha(data[i:i + CHUNK]) for i in range(0, len(data), CHUNK)]
    reference[1] = reference[4] = NOT_STORED
    ns = _namespace(delta.CHANGED_SCRIPT)
    out = io.BytesIO()
    sent = encode_changed(reference, [(3, 5)])  # overlaps chunk 4
    ns["relay_changed"](ns["Device"](str(image), CHUNK), io.BytesIO(sent), out, CHUNK, len(data))
    out.seek(0)
    records = list(read_records(out, reference))
    assert [r[1] for r in records] == [NOT_READ, data[CHUNK:2 * CHUNK], NOT_READ, None, data[4 * CHUNK:5 * CHUNK], None]


def test_the_read_of_a_zvol_asks_for_the_chunks_lost():
    ssh = _node()
    reference = [*REFERENCE[:6], NOT_STORED, REFERENCE[7]]
    _zvol(ssh).open_hashed_stream(reference, CHUNK)
    assert ssh.streams[0][1] == encode_changed(REFERENCE, [(1, 2), (6, 6)]).replace(REFERENCE[6], NOT_STORED)


def test_a_lost_chunk_told_unchanged_is_an_error_not_a_hole_in_the_backup():
    raw = delta.MAGIC + b"K" + (100).to_bytes(4, "big") + b"E"
    with pytest.raises(DeltaError, match="the store does not have it"):
        list(read_records(io.BytesIO(raw), [NOT_STORED]))


# --------------------------------------------------------------------------- backup, verify, backup


def _whole_disk(repo, path, manifest):
    digests = read_index(repo.resolve(path) / manifest["disks"][0]["index"])[2]
    return b"".join(repo.store.read(d) for d in digests)


def test_a_disk_that_did_not_change_sends_its_damaged_chunks_again(repo, clock, caplog):  # noqa: F811
    guest = Guest("1", "vm", "web", "h1")
    data = os.urandom(MiB) + bytes(2 * MiB) + os.urandom(MiB)
    platform = MemoryPlatform([guest], {"1": [HashedDisk("disk0", data)]})
    [result] = _run(platform, repo, [guest])
    assert result.ok
    for piece in (data[:MiB], bytes(MiB)):
        digest = digest_of(piece)
        repo.store.path_for(digest).write_bytes(DAMAGED)
        assert repo.store.quarantine(digest)

    with caplog.at_level(logging.INFO, logger="antigrafa.jobs"):
        [result] = _run(platform, repo, [guest])
    assert result.ok, result.error
    assert result.disks[0].stats.sent_bytes == MiB  # the chunk of zeros is made here
    assert "1 chunks in quarantine: asked again from the source" in caplog.text
    backups = repo.list_snapshots()
    assert len(backups) == 2
    assert all(_whole_disk(repo, path, manifest) == data for path, manifest in backups)  # the older one too


def _content(repo, name):  # noqa: F811
    path, _, entry = _latest(repo)
    _, catalog = read_dynamic_index(repo.resolve(path) / entry["index"])
    return next(e for e in load_catalog(catalog, repo.store.read) if e.path == name)


@pytest.mark.parametrize("full_read", [False, True])
@pytest.mark.parametrize("name", [b"var/lib/db.bin", b"etc/passwd"])  # its own chunks; in a pack
def test_a_file_that_did_not_change_is_sent_again_when_its_chunk_is_damaged(
        repo, tree, clock, monkeypatch, capsys, caplog, name, full_read):  # noqa: F811
    monkeypatch.setattr(cli, "open_repository", lambda cfg, target: repo)
    disk = TreeDisk(tree)
    _files_backup(repo, disk)
    before = _archive(repo)
    digest = _content(repo, name).extents[0].digest
    repo.store.path_for(digest).write_bytes(DAMAGED)
    assert cli.cmd_verify(None, _verify_args(snapshot=None)) == 1
    assert "1 bad chunk(s) in quarantine" in capsys.readouterr().out

    with caplog.at_level(logging.INFO, logger="antigrafa.jobs"):
        _files_backup(repo, disk, full_read=full_read)
    assert "with a chunk in quarantine: sent again" in caplog.text
    assert cli.cmd_verify(None, _verify_args(snapshot=_latest(repo)[0])) == 0
    assert _archive(repo) == before


def test_a_damaged_catalog_is_stored_again_by_the_next_backup(repo, tree, clock, monkeypatch, capsys):  # noqa: F811
    monkeypatch.setattr(cli, "open_repository", lambda cfg, target: repo)
    _files_backup(repo, TreeDisk(tree))
    path, _, entry = _latest(repo)
    _, [(_, digest), *_] = read_dynamic_index(repo.resolve(path) / entry["index"])
    repo.store.path_for(digest).write_bytes(DAMAGED)
    assert cli.cmd_verify(None, _verify_args(snapshot=None)) == 1
    assert "catalog unreadable" in capsys.readouterr().out and repo.store.to_send_again() == {digest}
    _files_backup(repo, TreeDisk(tree))
    assert cli.cmd_verify(None, _verify_args(snapshot=None)) == 0  # the older backup too


def test_a_files_index_that_cannot_be_read_gives_no_chunk_to_check(tmp_path):
    assert cli._catalog_chunks(tmp_path, {"format": "files", "index": "gone.didx"}) == []
    assert cli._catalog_chunks(tmp_path, {"format": "raw", "index": "x"}) == []


# --------------------------------------------------------------------------- antigrafa verify


def test_verify_puts_the_bad_chunks_in_quarantine_and_leaves_the_others(config, backup, capsys):  # noqa: F811
    repo, _, digests = backup
    repo.store.path_for(digests[1]).write_bytes(DAMAGED)
    repo.store.path_for(digests[2]).unlink()
    assert cli.main(["-c", config, "verify", SNAP]) == 1
    assert "2 bad chunk(s) in quarantine" in capsys.readouterr().out
    assert repo.store.to_send_again() == {digests[1], digests[2]} and repo.store.has(digests[0])


def test_verify_touches_nothing_when_every_chunk_is_good(config, backup, capsys):  # noqa: F811
    assert cli.main(["-c", config, "verify"]) == 0
    assert "quarantine" not in capsys.readouterr().out and not backup[0].store.bad_dir.exists()


def test_verify_leaves_the_chunks_of_another_machine_in_place(config, backup, caplog):  # noqa: F811
    repo, _, digests = backup
    (repo.root / INSTANCE_FILE).write_text(json.dumps({"machine_id": "another"}))
    repo.store.path_for(digests[1]).write_bytes(DAMAGED)
    assert cli.main(["-c", config, "verify"]) == 1
    assert "belongs to another Antigrafa machine" in caplog.text and repo.store.path_for(digests[1]).exists()


def test_verify_says_when_the_target_refuses_the_quarantine(config, backup, caplog, monkeypatch):  # noqa: F811
    repo, _, digests = backup
    repo.store.path_for(digests[1]).write_bytes(DAMAGED)

    def read_only(self, digest):
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(ChunkStore, "quarantine", read_only)
    assert cli.main(["-c", config, "verify"]) == 1
    assert "cannot be put in quarantine: " in caplog.text and "Read-only file system" in caplog.text


def test_verify_says_when_a_chunk_is_good_the_second_time(config, backup, caplog, monkeypatch, capsys):  # noqa: F811
    _, _, digests = backup
    real, failed = ChunkStore.read, []

    def once(self, digest):
        if digest == digests[1] and not failed:
            failed.append(digest)
            raise ChunkCorrupted("a passing error")
        return real(self, digest)

    monkeypatch.setattr(ChunkStore, "read", once)
    assert cli.main(["-c", config, "verify"]) == 1
    assert "1 chunk(s) left in place" in caplog.text and "in quarantine" not in capsys.readouterr().out


# --------------------------------------------------------------------------- garbage collection


def test_a_garbage_collection_keeps_only_the_quarantine_still_needed(backup):  # noqa: F811
    repo, data, digests = backup
    unused = repo.store.insert(b"of a deleted backup")
    for digest in (digests[1], digests[2], unused):
        repo.store.path_for(digest).write_bytes(DAMAGED)
        assert repo.store.quarantine(digest)
    repo.store.insert(b"tail")  # digests[2], stored again
    dry = garbage.collect(repo, dry_run=True)
    assert dry.quarantined == 2 and len(repo.store.quarantined()) == 3
    result = garbage.collect(repo)
    assert (result.quarantined, result.quarantined_bytes, result.removed) == (2, 2 * len(DAMAGED), 0)
    assert "; 2 chunk(s) in quarantine removed (" in garbage.report_line(result)
    assert list(repo.store.quarantined()) == [digests[1]]


def test_a_quarantined_chunk_that_cannot_be_removed_is_reported(backup, monkeypatch, caplog):  # noqa: F811
    repo, _, _ = backup
    gone, refused = digest_of(b"gone"), digest_of(b"refused")
    assert repo.store.quarantine(gone) and repo.store.quarantine(refused)
    path_type = type(repo.root)
    real = path_type.unlink

    def unlink(self, missing_ok=False):
        if self.name == repo.store.bad_path(gone).name:
            raise FileNotFoundError(self)
        if self.name == repo.store.bad_path(refused).name:
            raise PermissionError(13, "refused")
        return real(self, missing_ok=missing_ok)

    monkeypatch.setattr(path_type, "unlink", unlink)
    result = garbage.collect(repo)
    assert (result.failed, result.quarantined) == (1, 0) and "not removed" in caplog.text
