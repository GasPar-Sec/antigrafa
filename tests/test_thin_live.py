"""Incremental reads checked against a real LVM-thin pool. Optional: skipped unless configured.

Needs a Linux machine with a thin pool, python3 and thin_delta (thin-provisioning-tools),
reachable over SSH as root:

    ANTIGRAFA_TEST_THIN_SSH=root@lvm-host       who to connect as
    ANTIGRAFA_TEST_THIN_POOL=pve/data           volume group and thin pool
    ANTIGRAFA_TEST_THIN_SSH_KEY=~/.ssh/id_test  optional: identity file
    ANTIGRAFA_TEST_THIN_SSH_OPTIONS="UserKnownHostsFile=/tmp/kh"   optional: -o options

Each test creates a thin 64 MiB volume named ``antigrafa-selftest-<random>`` in that pool,
and removes it (with its snapshots) at the end, even on failure. No other volume is
touched. The same behaviour without LVM: test_thindiff.py.
"""

import hashlib
import os
import secrets
import shlex
import threading

import pytest

from antigrafa.delta import NOT_READ, read_records
from antigrafa.platforms.proxmox import nodesnaps, thindiff
from antigrafa.platforms.proxmox.capture import Disk, LvmThinSource
from antigrafa.ssh import RemoteCommandError, SSHHost

TARGET = os.environ.get("ANTIGRAFA_TEST_THIN_SSH", "")
VG, _, POOL = os.environ.get("ANTIGRAFA_TEST_THIN_POOL", "").partition("/")

pytestmark = pytest.mark.skipif(
    not (TARGET and VG and POOL),
    reason="optional: no thin pool to test against (set ANTIGRAFA_TEST_THIN_SSH and ANTIGRAFA_TEST_THIN_POOL)",
)

MiB = 1 << 20
CHUNK = MiB
SIZE = 64 * MiB
POOL_DEVICE = f"{VG.replace('-', '--')}-{POOL.replace('-', '--')}-tpool"


class Volume:
    def __init__(self) -> None:
        user, _, host = TARGET.rpartition("@")
        key = os.environ.get("ANTIGRAFA_TEST_THIN_SSH_KEY")
        self.ssh = SSHHost(host, user=user or "root", port=22, identity_file=os.path.expanduser(key) if key else None,
                           options=shlex.split(os.environ.get("ANTIGRAFA_TEST_THIN_SSH_OPTIONS", "")))
        self.name = f"antigrafa-selftest-{secrets.token_hex(4)}"
        self.device = f"/dev/{VG}/{self.name}"
        self.digests: dict[str, list[bytes]] = {}

    def run(self, command: str) -> str:
        return self.ssh.run(command, timeout=300)

    def write(self, offset: int, length: int, source: str = "/dev/urandom") -> None:
        self.run(f"dd if={source} of={self.device} bs=4096 seek={offset // 4096} count={length // 4096} "
                 "oflag=direct conv=notrunc status=none")

    def source(self, name: str, base: str | None = None) -> LvmThinSource:
        src = LvmThinSource(self.ssh, {"type": "lvmthin", "vgname": VG, "thinpool": POOL},
                            Disk("scsi0", f"test:{self.name}"), name, False, True)
        src.plan_base(True)
        if base:
            src.base, src.base_size = (base, self.source(base)._guid(base)), SIZE
        return src

    def backup(self, name: str, base: str | None = None) -> tuple[LvmThinSource, list]:
        """Snapshot and read as a backup does; the digests must be those of a full read."""
        src = self.source(name, base)
        src.take_snapshot()
        src.prepare()
        try:
            reference = self.digests.get(base or "", [])
            with src.open_hashed_stream(reference, CHUNK) as stream:
                records = list(read_records(stream.stdout, reference))
            with self.ssh.stream(f"dd if={src.device} bs=1M iflag=direct status=none") as stream:
                data = stream.stdout.read()
        finally:
            src.cleanup()
        truth = [hashlib.sha256(data[i:i + CHUNK]).digest() for i in range(0, SIZE, CHUNK)]
        assert len(data) == SIZE and [digest for digest, _, _ in records] == truth
        self.digests[name] = truth
        assert src.keeps_base and src.snapshot_guid
        return src, records

    def held(self) -> str:
        return self.run(f"dmsetup status {POOL_DEVICE}").split()[6]


@pytest.fixture
def volume():
    vol = Volume()
    vol.run(f"lvcreate -y -V {SIZE}b -T {VG}/{POOL} -n {vol.name}")
    try:
        vol.write(0, SIZE // 2)
        yield vol
        assert vol.held() == "-"  # no metadata snapshot left in the pool
    finally:
        for name in vol.source("x").snapshots():
            vol.source("x").destroy_snapshot(name)
        vol.run(f"lvremove -f {VG}/{vol.name}")


def _read(records) -> list[int]:
    return [i for i, (_, data, _) in enumerate(records) if data is not NOT_READ]


def test_only_what_changed_is_read_and_the_backup_is_complete(volume):
    volume.backup("antigrafa_1")
    volume.write(5 * MiB + 8192, 4096)  # rewritten
    volume.write(40 * MiB, 2 * MiB)  # never written before
    volume.run(f"blkdiscard -o {10 * MiB} -l {MiB} {volume.device}")  # freed: zeros now
    src, records = volume.backup("antigrafa_2", "antigrafa_1")
    assert src.read_mode.startswith("incremental since antigrafa_1: 4 of 64 chunks changed")
    assert _read(records) == [5, 10, 40, 41]


def test_nothing_written_means_nothing_read_from_a_thin_volume(volume):
    volume.backup("antigrafa_1")
    assert _read(volume.backup("antigrafa_2", "antigrafa_1")[1]) == []


def test_each_backup_starts_from_the_one_before_and_drops_its_base(volume):
    volume.backup("antigrafa_1")
    for n in (2, 3):
        volume.write(n * MiB, 65536)
        src, records = volume.backup(f"antigrafa_{n}", f"antigrafa_{n - 1}")
        assert _read(records) == [n]
        src.drop_base()
        assert src.snapshots() == [f"antigrafa_{n}"]


def test_a_rollback_between_two_backups_is_seen(volume):
    volume.run(f"lvcreate -s -n snap_{volume.name}_before {VG}/{volume.name}")
    volume.write(7 * MiB, MiB)
    volume.backup("antigrafa_1")
    # What Proxmox does (LvmThinPlugin): the volume removed, made again from the snapshot
    volume.run(f"lvremove -f {VG}/{volume.name}")
    volume.run(f"lvcreate -kn -n {volume.name} -s {VG}/snap_{volume.name}_before")
    src, records = volume.backup("antigrafa_2", "antigrafa_1")
    assert src.read_mode.startswith("incremental") and _read(records) == [7]


def test_a_volume_that_grew_is_read_whole(volume):
    volume.backup("antigrafa_1")
    volume.run(f"lvextend -L +4M {VG}/{volume.name}")
    src = volume.source("antigrafa_2", "antigrafa_1")
    src.take_snapshot()
    src.prepare()
    try:
        assert src._changes(volume.digests["antigrafa_1"], CHUNK) is None
    finally:
        src.cleanup()
    assert "the volume changed size" in src.read_mode


def test_a_metadata_snapshot_left_by_a_killed_script_is_released(volume):
    volume.backup("antigrafa_1")
    volume.run(f"dmsetup message {POOL_DEVICE} 0 reserve_metadata_snap")
    marker = f"/var/lib/antigrafa/thin/{POOL_DEVICE[: -len('-tpool')]}.held"
    volume.run(f"echo {volume.held()} > {marker}")
    assert volume.backup("antigrafa_2", "antigrafa_1")[0].read_mode.startswith("incremental")


def test_a_metadata_snapshot_held_by_another_tool_is_left_alone(volume):
    volume.backup("antigrafa_1")
    volume.run(f"dmsetup message {POOL_DEVICE} 0 reserve_metadata_snap")
    try:
        src, _ = volume.backup("antigrafa_2", "antigrafa_1")  # complete all the same
        assert src.read_mode.startswith("full read: ") and "in use by another tool" in src.read_mode
        assert volume.held() != "-"
    finally:
        volume.run(f"dmsetup message {POOL_DEVICE} 0 release_metadata_snap")


def test_backups_at_the_same_time_take_turns_on_the_pool(volume):
    volume.backup("antigrafa_1")
    volume.write(3 * MiB, MiB)
    volume.backup("antigrafa_2", "antigrafa_1")
    answers = []

    def compare():
        names = [f"snap_{volume.name}_antigrafa_{n}" for n in (1, 2)]
        answers.append(thindiff.changed_ranges(volume.ssh, VG, *names, SIZE, CHUNK)[0])

    threads = [threading.Thread(target=compare) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert answers == [[(3, 3)]] * 6


def test_a_snapshot_left_on_the_node_is_found_then_deleted_alone(volume):
    name, guest = "antigrafa_6f1c2a9b04de_20261201T020000", f"vm-{900000000 + secrets.randbelow(10**7)}-disk-0"
    volume.run(f"lvrename {VG} {volume.name} {guest}")
    volume.name = guest
    volume.source(name).take_snapshot()
    volume.source("mine").take_snapshot()
    [found] = [f for f in nodesnaps.list_snapshots(volume.ssh, "antigrafa_") if f.guest_id == guest.split("-")[1]]
    assert (found.storage, found.path, found.name) == ("LVM-thin", f"{VG}/snap_{guest}_{name}", name)
    with pytest.raises(RemoteCommandError, match="changed since it was listed"):
        volume.run(nodesnaps.delete_command(found.storage, found.path, "another"))
    volume.run(nodesnaps.delete_command(found.storage, found.path, found.uid))
    assert volume.source("x").snapshots() == ["mine"]
    volume.run(f"lvs {VG}/{guest}")  # the disk itself is still there
