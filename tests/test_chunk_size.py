"""The size of the chunks: set per target and per guest, checked, kept in the manifest."""

import os

import pytest
from test_config import MINIMAL, PROXMOX, _write
from test_files_backup import TreeDisk
from test_jobs import HashedDisk, MemoryPlatform

from antigrafa.chunksize import KiB, MiB, parse_chunk_size
from antigrafa.config import ConfigError, Tuning, load_config
from antigrafa.index import read_dynamic_index, read_index
from antigrafa.jobs import BackupRunner
from antigrafa.pipeline import restore_stream
from antigrafa.platforms import proxmox
from antigrafa.platforms.base import Guest
from antigrafa.targets import Repository, TargetConfig

GUEST = Guest("1", "vm", "web", "h1")


class SizedPlatform(MemoryPlatform):
    """Guests with their own chunk size."""

    def __init__(self, guests, disks, sizes):
        super().__init__(guests, disks)
        self.sizes = sizes

    def chunk_size(self, guest):
        return self.sizes.get(guest.id)


def _repo(path, chunk_size=None):
    repo = Repository(TargetConfig(name="t", path=str(path), chunk_size=chunk_size))
    repo.open()
    return repo


def _backup(repo, disks, sizes=None, **tuning):
    """One backup of each guest of ``disks`` (id -> disk); the entry of its disk by guest id."""
    guests = [Guest(gid, "vm", f"g{gid}", "h1") for gid in disks]
    platform = SizedPlatform(guests, {gid: [disk] for gid, disk in disks.items()}, sizes or {})
    runner = BackupRunner(Tuning(**{"chunk_size_mib": 1, **tuning}), platform, repo)
    try:
        results = runner.run(guests)
    finally:
        runner.close()
    assert all(r.ok for r in results), [r.error for r in results]
    return {r.guest.id: r.disks[0] for r in results}


def _entries(repo):
    """(folder, disk entry of the manifest) of each backup, oldest first."""
    return [(repo.resolve(path), manifest["disks"][0]) for path, manifest in repo.list_snapshots()]


def _restored(repo, folder, entry, tmp_path):
    size, chunk_size, digests = read_index(folder / entry["index"])
    out = tmp_path / "restored.img"
    with open(out, "wb") as f:
        restore_stream(repo.store, digests, f, size, chunk_size=chunk_size)
    return out.read_bytes()


# --------------------------------------------------------------------------- values


@pytest.mark.parametrize(
    ("text", "size"),
    [("64KiB", 64 * KiB), ("512 kib", 512 * KiB), ("1024KiB", MiB), ("4MiB", 4 * MiB), ("64MiB", 64 * MiB)],
)
def test_a_chunk_size_is_a_number_and_its_unit(text, size):
    assert parse_chunk_size(text) == size


@pytest.mark.parametrize("value", ["32KiB", "128MiB", "3MiB", "0MiB", "100KiB"])
def test_a_chunk_size_out_of_range_or_not_a_power_of_two_is_refused(value):
    with pytest.raises(ValueError, match=f"chunk_size must be a power of two from 64 KiB to 64 MiB, not '{value}'"):
        parse_chunk_size(value)


@pytest.mark.parametrize("value", [4, 4194304, True, "", "4", "4MB", "4M", "1.5MiB", "-4MiB", "4MiB\n", "٤MiB"])
def test_a_chunk_size_without_a_known_unit_is_refused(value):
    with pytest.raises(ValueError, match='must be a size like "512KiB" or "4MiB"'):
        parse_chunk_size(value)


# --------------------------------------------------------------------------- configuration


def test_a_target_has_its_own_chunk_size_or_none(tmp_path):
    text = MINIMAL + '[target.nas]\npath = "/mnt/nas"\nchunk_size = "512KiB"\n'
    targets = load_config(_write(tmp_path, text)).targets
    assert targets["nas"].chunk_bytes == 512 * KiB
    assert targets["local"].chunk_bytes is None


def test_a_guest_has_its_own_chunk_size_beside_its_snapshot_mode(tmp_path):
    text = MINIMAL + PROXMOX + (
        '[source.pve.guests.650]\nsnapshot_mode = "qemu"\nchunk_size = "8MiB"\n'
        '[source.pve.guests.911]\nsnapshot_mode = "auto"\n'
    )
    settings = load_config(_write(tmp_path, text)).source("pve").settings
    assert settings.mode_for("650") == "qemu"
    platform = proxmox.ProxmoxPlatform("pve", settings, api=object())
    sizes = [platform.chunk_size(Guest(gid, "vm", "", "n")) for gid in ("650", "911", "100")]
    assert sizes == [8 * MiB, None, None]


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[target.x]\npath = '/x'\nchunk_size = '3MiB'\n", r"\[target.x\]: chunk_size must be a power of two"),
        ("[target.x]\npath = '/x'\nchunk_size = 4\n", r"\[target.x\]: chunk_size must be a size like"),
        (MINIMAL + PROXMOX + "[source.pve.guests.650]\nchunk_size = '128MiB'\n",
         r"\[source.pve.guests.650\]: chunk_size must be a power of two"),
        (MINIMAL + PROXMOX + "[source.pve.guests.650]\nchunk_size = ''\n",
         r"\[source.pve.guests.650\]: chunk_size must be a size like"),
        (MINIMAL + "[tuning]\nchunk_size_mib = 3\n", r"\[tuning\]: chunk_size_mib must be a power of two.*not 3"),
        (MINIMAL + "[tuning]\nchunk_size_mib = 0\n", r"\[tuning\]: chunk_size_mib must be a power of two"),
        (MINIMAL + "[tuning]\nchunk_size_mib = 128\n", r"\[tuning\]: chunk_size_mib must be a power of two"),
        (MINIMAL + "[tuning]\nchunk_size_mib = 0.5\n", r"\[tuning\]: chunk_size_mib must be a whole number of MiB"),
        (MINIMAL + "[tuning]\nchunk_size_mib = true\n", r"\[tuning\]: chunk_size_mib must be a whole number of MiB"),
    ],
)
def test_an_invalid_chunk_size_names_its_section(tmp_path, text, message):
    with pytest.raises(ConfigError, match=message):
        load_config(_write(tmp_path, text))


# --------------------------------------------------------------------------- backups


def test_the_size_is_the_guest_s_then_the_target_s_then_the_default(tmp_path):
    data = os.urandom(2 * MiB)
    disks = {gid: HashedDisk("disk0", data) for gid in ("1", "2")}
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()

    results = _backup(_repo(tmp_path / "a", "256KiB"), disks, sizes={"2": 64 * KiB})
    assert [results[g].chunk_size for g in ("1", "2")] == [256 * KiB, 64 * KiB]
    assert [results[g].stats.chunks for g in ("1", "2")] == [8, 32]

    results = _backup(_repo(tmp_path / "b"), disks, sizes={"2": 2 * MiB})
    assert [results[g].chunk_size for g in ("1", "2")] == [MiB, 2 * MiB]  # [tuning]: 1 MiB


def test_the_manifest_and_the_index_hold_the_size_and_the_disk_comes_back_whole(tmp_path):
    repo = _repo(tmp_path, "64KiB")
    data = os.urandom(3 * 64 * KiB) + bytes(5 * 64 * KiB) + os.urandom(1000)
    _backup(repo, {"1": HashedDisk("disk0", data)})
    [(folder, entry)] = _entries(repo)
    assert entry["chunk_size"] == 64 * KiB
    assert read_index(folder / entry["index"])[1] == 64 * KiB
    assert _restored(repo, folder, entry, tmp_path) == data


def test_with_the_same_small_size_only_the_small_chunk_that_changed_is_sent(tmp_path):
    repo = _repo(tmp_path, "64KiB")
    data = bytearray(os.urandom(2 * MiB))
    _backup(repo, {"1": HashedDisk("disk0", bytes(data))})
    data[MiB] ^= 0xFF
    stats = _backup(repo, {"1": HashedDisk("disk0", bytes(data))})["1"].stats
    assert (stats.sent_bytes, stats.unchanged_chunks) == (64 * KiB, 31)


def test_after_a_change_of_size_everything_is_sent_once_and_both_backups_stay_readable(tmp_path):
    data = os.urandom(2 * MiB + 5)
    _backup(_repo(tmp_path), {"1": HashedDisk("disk0", data)})
    repo, disk = _repo(tmp_path, "128KiB"), HashedDisk("disk0", data)
    assert _backup(repo, {"1": disk})["1"].stats.sent_bytes == len(data)
    assert disk.references == []  # the digests of the other size are of no use
    assert _backup(repo, {"1": disk})["1"].stats.sent_bytes == 0  # the next one compares again

    entries = _entries(repo)
    assert [entry["chunk_size"] for _, entry in entries] == [MiB, 128 * KiB, 128 * KiB]
    assert all(_restored(repo, folder, entry, tmp_path) == data for folder, entry in entries)


def test_a_damaged_chunk_of_zeros_is_made_again_at_the_size_of_the_guest(tmp_path):
    repo = _repo(tmp_path, "1MiB")
    disk = HashedDisk("disk0", os.urandom(128 * KiB) + bytes(512 * KiB))
    _backup(repo, {"1": disk}, sizes={"1": 128 * KiB})
    zeros = repo.store.insert(bytes(128 * KiB))
    repo.store.path_for(zeros).write_bytes(b"damaged")
    assert repo.store.quarantine(zeros)
    stats = _backup(repo, {"1": disk}, sizes={"1": 128 * KiB})["1"].stats
    assert repo.store.has(zeros) and stats.sent_bytes == 0


def test_a_container_file_by_file_is_cut_at_the_size_of_its_target(tmp_path):
    root = tmp_path / "rootfs"
    _tree_file(root / "db.bin", os.urandom(2 * MiB))
    (tmp_path / "t").mkdir()
    repo = _repo(tmp_path / "t", "128KiB")
    _backup(repo, {"1": TreeDisk(root)}, container_format="files")
    [(folder, entry)] = _entries(repo)
    assert (entry["format"], entry["chunk_size"]) == ("files", 128 * KiB)
    assert entry["stats"]["new_chunks"] >= 16
    assert read_dynamic_index(folder / entry["index"])[0] > 0


def _size_warnings(caplog):
    found = [r.getMessage() for r in caplog.records if r.levelname == "WARNING" and "previous backup has chunks" in r.message]
    caplog.clear()
    return found


def test_a_change_of_size_is_told_once_and_only_then(tmp_path, caplog):
    disk = HashedDisk("disk0", os.urandom(MiB))
    _backup(_repo(tmp_path), {"1": disk})
    _backup(_repo(tmp_path), {"1": disk})
    assert _size_warnings(caplog) == []  # the first backup, then the same size
    repo = _repo(tmp_path, "256KiB")
    _backup(repo, {"1": disk})
    [warning] = _size_warnings(caplog)
    assert "disk0: chunks of 256" in warning and "the whole disk is sent once" in warning
    _backup(repo, {"1": disk})
    assert _size_warnings(caplog) == []


def test_a_container_file_by_file_tells_a_change_of_size_and_keeps_its_unchanged_files(tmp_path, caplog):
    root = tmp_path / "rootfs"
    _tree_file(root / "db.bin", os.urandom(2 * MiB))
    (tmp_path / "t").mkdir()
    disk = TreeDisk(root)
    _backup(_repo(tmp_path / "t"), {"1": disk}, container_format="files")
    assert _size_warnings(caplog) == []
    repo = _repo(tmp_path / "t", "128KiB")
    result = _backup(repo, {"1": disk}, container_format="files")["1"]
    [warning] = _size_warnings(caplog)
    assert "the files read again are sent again" in warning
    assert result.stats.sent_bytes == 0  # nothing changed: nothing read again
    _backup(repo, {"1": disk}, container_format="files")
    assert _size_warnings(caplog) == []


@pytest.mark.parametrize("previous", [None, {}, {"disks": None}, {"disks": ["?"]}, {"disks": [{"key": "rootfs"}]},
                                      {"disks": [{"key": "rootfs", "chunk_size": "4"}]}])
def test_a_manifest_without_a_chunk_size_gives_none(tmp_path, previous):
    assert BackupRunner._previous_chunk_size(TreeDisk(tmp_path), previous) is None


def _tree_file(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
