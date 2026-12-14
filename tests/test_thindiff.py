"""Incremental reads of LVM-thin volumes: the changes told by thin_delta.

Everything here runs on any OS, without LVM: the node script runs with its commands
(lvs, dmsetup, thin_delta) replaced. Against a real thin pool: test_thin_live.py.
"""

import io
import json
import logging
import sys
import types

import pytest

from antigrafa.delta import changed_command, encode_changed, remote_command
from antigrafa.platforms.base import Guest
from antigrafa.platforms.proxmox import ProxmoxPlatform, ProxmoxSettings, thindiff
from antigrafa.platforms.proxmox.capture import Disk, LvmThinSource
from antigrafa.ssh import RemoteCommandError

MiB = 1 << 20
CHUNK = 4 * MiB
SIZE = 64 * MiB

# As printed by thin_delta 0.9 (Debian 12) and 1.1 (Debian 13) for a pool in 64 KiB blocks
REAL_OUTPUT = b"""<superblock uuid="" time="2" transaction="3" data_block_size="128" nr_data_blocks="0">
  <diff left="2" right="3">
    <same begin="0" length="5"/>
    <different begin="5" length="1"/>
    <same begin="6" length="26"/>
    <left_only begin="32" length="16"/>
    <same begin="48" length="272"/>
    <right_only begin="640" length="16"/>
  </diff>
</superblock>"""


@pytest.fixture
def script(monkeypatch):
    """The functions of the node script (its main part does not run)."""
    if sys.platform == "win32":  # only on the node, which runs Linux
        monkeypatch.setitem(sys.modules, "fcntl", types.SimpleNamespace(flock=lambda f, how: None, LOCK_EX=2))
    ns = {"__name__": "node"}
    exec(compile(thindiff.THIN_SCRIPT, "thin_script", "exec"), ns)
    return ns


def _xml(*entries, block=128):
    body = "".join(f'<{tag} begin="{begin}" length="{length}"/>' for tag, begin, length in entries)
    return io.BytesIO(f'<superblock data_block_size="{block}"><diff left="1" right="2">{body}</diff></superblock>'.encode())


# --------------------------------------------------------------------------- thin_delta's output


def test_rewritten_discarded_and_new_blocks_give_the_changed_chunks(script):
    ranges, records = script["changed_chunks"](io.BytesIO(REAL_OUTPUT), MiB, SIZE)
    # block 5: MiB 0; blocks 32 to 47: MiB 2; blocks 640 to 655: MiB 40
    assert ranges == [[0, 0], [2, 2], [40, 40]] and records == 3


def test_identical_snapshots_change_nothing(script):
    assert script["changed_chunks"](_xml(("same", 0, 1024)), CHUNK, SIZE) == ([], 0)
    assert script["changed_chunks"](_xml(), CHUNK, SIZE) == ([], 0)  # nothing ever written


def test_ranges_are_merged_and_cut_at_the_end_of_the_volume(script):
    # 4 MiB chunks of 64 blocks: chunks 0 and 1 touch, then the last one, past the end
    entries = (("different", 63, 2), ("right_only", 70, 1), ("different", 1023, 10), ("different", 5000, 1))
    assert script["changed_chunks"](_xml(*entries), CHUNK, SIZE) == ([[0, 1], [15, 15]], 4)


def test_blocks_larger_than_a_chunk_mark_every_chunk_they_hold(script):
    assert script["changed_chunks"](_xml(("different", 1, 1), block=16384), MiB, SIZE) == ([[8, 15]], 1)


@pytest.mark.parametrize("output", [
    b"",
    b"<superblock data_block_size='128'></superblock>",  # no <diff>
    b"<diff left='1' right='2'><different begin='0' length='1'/></diff>",  # no block size
    b"<superblock data_block_size='128'><diff><moved begin='0' length='1'/></diff></superblock>",
    b"<superblock data_block_size='128'><diff><different begin='0'/></diff></superblock>",
    b"<superblock data_block_size='128'><diff><different begin='0' length='0'/></diff></superblock>",
    b"<superblock data_block_size='0'><diff></diff></superblock>",
    REAL_OUTPUT[:200],  # cut short
])
def test_an_output_it_does_not_understand_is_an_error(script, output):
    with pytest.raises((script["ThinError"], script["ET"].ParseError, KeyError)):
        script["changed_chunks"](io.BytesIO(output), CHUNK, SIZE)


# --------------------------------------------------------------------------- the node script


class Node:
    """lvs, dmsetup and thin_delta of a node with one pool: pve/data."""

    def __init__(self, script, tmp_path):
        self.root, self.commands, self.output, self.code = "-", [], REAL_OUTPUT, 0
        self.volumes = {"pve/snap_a": "data:2", "pve/snap_b": "data:3", "pve/data": "[data_tmeta]"}
        self.script, self.state = script, tmp_path / "state"
        script["STATE"] = str(self.state)
        script["run"] = self.run
        script["subprocess"] = types.SimpleNamespace(Popen=self.popen, PIPE=-1)

    @property
    def marker(self):
        return self.state / "pve-data.held"

    def run(self, *command):
        self.commands.append(" ".join(command))
        if command[0] == "lvs":
            return f"  {self.volumes[command[-1]]}\n"
        if command[1] == "status":
            return f"0 409600 thin-pool 3 117/1024 337/3200 {self.root} rw discard_passdown queue_if_no_space - 256\n"
        if command[-1] == "reserve_metadata_snap":
            assert self.root == "-"  # the kernel refuses a second one
            self.root = "41"
        else:
            self.root = "-"
        return ""

    def popen(self, command, stdout, stderr):
        self.commands.append(" ".join(command))
        assert self.root == "41" and self.marker.read_text() == "41"  # reserved, and recorded
        stderr.write(b"metadata damaged" if self.code else b"")
        return types.SimpleNamespace(stdout=io.BytesIO(self.output), wait=lambda: self.code, returncode=self.code)

    def main(self):
        return self.script["main"](MiB, SIZE, "pve", "snap_a", "snap_b")


@pytest.fixture
def node(script, tmp_path):
    return Node(script, tmp_path)


def test_the_metadata_snapshot_is_reserved_read_and_released(node):
    assert node.main() == {"ranges": [[0, 0], [2, 2], [40, 40]], "records": 3}
    assert node.commands[-5:] == [
        "dmsetup status pve-data-tpool",
        "dmsetup message pve-data-tpool 0 reserve_metadata_snap",
        "dmsetup status pve-data-tpool",
        "thin_delta -m --thin1 2 --thin2 3 /dev/mapper/pve-data_tmeta",
        "dmsetup message pve-data-tpool 0 release_metadata_snap",
    ]
    assert node.root == "-" and not node.marker.exists()


@pytest.mark.parametrize(("output", "code", "message"), [
    (b"", 1, r"thin_delta failed \(exit 1\): metadata damaged"),
    (REAL_OUTPUT, 1, r"thin_delta failed \(exit 1\)"),  # complete or not, it failed
    (b"<other/>", 0, "thin_delta: unknown thin_delta output"),
])
def test_a_failure_releases_the_metadata_snapshot(node, output, code, message):
    node.output, node.code = output, code
    with pytest.raises(node.script["ThinError"], match=message):
        node.main()
    assert node.root == "-" and not node.marker.exists()


def test_the_metadata_snapshot_a_killed_script_left_is_released(node):
    node.state.mkdir()
    node.marker.write_text("41")
    node.root = "41"
    assert node.main()["records"] == 3
    assert node.root == "-"


@pytest.mark.parametrize("left", [None, "12"])
def test_the_metadata_snapshot_of_another_tool_is_never_released(node, left):
    node.state.mkdir()
    if left:
        node.marker.write_text(left)
    node.root = "41"
    with pytest.raises(node.script["ThinError"], match="in use by another tool"):
        node.main()
    assert node.root == "41" and not any("release" in c for c in node.commands)


def test_snapshots_that_cannot_be_compared_are_refused(node):
    node.volumes["pve/snap_b"] = "other:3"
    with pytest.raises(node.script["ThinError"], match="in two pools"):
        node.main()
    node.volumes["pve/snap_b"] = ":"
    with pytest.raises(node.script["ThinError"], match="pve/snap_b is not a thin volume"):
        node.main()
    node.volumes.update({"pve/snap_b": "data:3", "pve/data": ""})
    with pytest.raises(node.script["ThinError"], match="no metadata volume"):
        node.main()
    assert node.root == "-"


def test_an_unknown_pool_status_is_an_error(node, monkeypatch):
    node.script["run"] = lambda *command: "0 409600 thin-pool Fail\n"
    with pytest.raises(node.script["ThinError"], match="unknown status of the pool"):
        node.script["held"]("pve-data-tpool")


def test_hyphens_are_doubled_in_device_names(script):
    assert script["device"]("my-vg", "thin-pool_tmeta") == "my--vg-thin--pool_tmeta"


def test_a_command_that_fails_says_why(script):
    with pytest.raises(script["ThinError"], match=r"failed \(exit 3\): no such volume"):
        script["run"](sys.executable, "-c", "import sys; sys.stderr.write('no such volume'); sys.exit(3)")
    assert script["run"](sys.executable, "-c", "print('ok')").strip() == "ok"


def test_a_signal_stops_the_script_as_an_error(script):
    with pytest.raises(script["ThinError"], match="stopped by signal 15"):
        script["stopped"](15, None)


# --------------------------------------------------------------------------- over SSH


class FakeSSH:
    def __init__(self, replies=None, fail=()):
        self.replies, self.fail, self.commands, self.streams = dict(replies or {}), tuple(fail), [], []

    def run(self, cmd, timeout=120):
        self.commands.append(cmd)
        for part in self.fail:
            if part in cmd:
                raise RemoteCommandError("pve1", cmd, 1, "refused")
        return next((reply for key, reply in self.replies.items() if key in cmd), "")

    def stream(self, command, input=None):
        self.streams.append((command, input))
        return object()


def test_changed_ranges_runs_the_script_on_the_node():
    ssh = FakeSSH({"python3 -c": '{"ranges": [[1, 2]], "records": 4}'})
    assert thindiff.changed_ranges(ssh, "pve", "snap_a", "snap_b", SIZE, CHUNK, "nice ") == ([(1, 2)], 4)
    assert ssh.commands[0].startswith("nice python3 -c ")
    assert ssh.commands[0].endswith(f" {CHUNK} {SIZE} pve snap_a snap_b")


@pytest.mark.parametrize(("reply", "problem"), [
    ("  41.20:3.10\n", ""),
    ("  80.00:3.10\n", "thin pool pve/data: data 80% full (limit: 80%)"),
    ("  41.20:93.50\n", "thin pool pve/data: metadata 93.5% full (limit: 80%)"),
    ("missing\n  41.20:3.10\n", "thin_delta not found on the node (apt install thin-provisioning-tools)"),
    ("", "usage of the thin pool pve/data unknown"),
    ("  :\n", "usage of the thin pool pve/data unknown"),  # inactive pool
])
def test_no_base_is_kept_in_a_pool_too_full_or_without_thin_delta(reply, problem):
    assert thindiff.pool_problem(FakeSSH({"data_percent": reply}), "pve", "data") == problem


# --------------------------------------------------------------------------- the LVM-thin source

VOLUME = "vm-100-disk-0"
REFERENCE = [bytes([i]) * 32 for i in range(16)]


def _node(**changes):
    return {
        "data_percent": "  41.20:3.10\n",
        f"lv_uuid pve/snap_{VOLUME}_antigrafa_A": "  uuid-A\n",
        f"lv_uuid pve/snap_{VOLUME}_antigrafa_B": "  uuid-B\n",
        "blockdev": f"{SIZE}\n",
        "python3 -c": json.dumps({"ranges": [[1, 2]], "records": 3}),
        **changes,
    }


def _thin(ssh, base=("antigrafa_A", "uuid-A"), remote_hash=True, keep=True):
    src = LvmThinSource(ssh, {"type": "lvmthin", "vgname": "pve", "thinpool": "data"},
                        Disk("scsi0", f"local-lvm:{VOLUME}"), "antigrafa_B", True, remote_hash)
    src.base, src.base_size = base, SIZE
    src.plan_base(keep)
    return src


def test_a_thin_volume_with_its_base_reads_only_the_changes():
    ssh = FakeSSH(_node())
    src = _thin(ssh)
    src.prepare()
    src.open_hashed_stream(REFERENCE, CHUNK)
    assert src.read_mode == "incremental since antigrafa_A: 2 of 16 chunks changed (3 ranges of blocks)"
    asked = next(c for c in ssh.commands if "python3 -c" in c)
    assert asked.endswith(f" pve snap_{VOLUME}_antigrafa_A snap_{VOLUME}_antigrafa_B")
    device = f"/dev/pve/snap_{VOLUME}_antigrafa_B"
    assert ssh.streams == [(changed_command(device, CHUNK, SIZE, src.prefix), encode_changed(REFERENCE, [(1, 2)]))]
    src.reopener(CHUNK)(5)  # a new connection: the same changes, from chunk 5 on
    assert ssh.streams[1] == (changed_command(device, CHUNK, SIZE, src.prefix, 5), ssh.streams[0][1])


@pytest.mark.parametrize(("replies", "fail", "why"), [
    ({f"lv_uuid pve/snap_{VOLUME}_antigrafa_A": ""}, (), "base snapshot antigrafa_A is gone"),
    ({f"lv_uuid pve/snap_{VOLUME}_antigrafa_A": "another"}, (), "base snapshot antigrafa_A is gone"),
    ({"blockdev": f"{2 * SIZE}\n"}, (), "the volume changed size"),
    ({}, ("python3 -c",), "changes since antigrafa_A unknown: "),
])
def test_a_thin_volume_is_read_whole_when_its_changes_are_not_known(replies, fail, why):
    ssh = FakeSSH(_node(**replies), fail)
    src = _thin(ssh)
    src.prepare()
    src.open_hashed_stream(REFERENCE, CHUNK)
    assert src.read_mode.startswith(f"full read: {why}")
    assert ssh.streams[0][0] == remote_command(src.stream_command(), CHUNK, src.prefix)


def test_the_snapshot_kept_is_recorded_with_its_lvm_uuid():
    src = _thin(FakeSSH(_node()), base=None)
    src.prepare()
    assert src.keeps_base and src.manifest_extra() == {"source_snapshot": {"name": "antigrafa_B", "guid": "uuid-B"}}


@pytest.mark.parametrize(("replies", "fail", "why"), [
    ({"data_percent": "  85.00:3.10\n"}, (), "data 85% full"),
    ({}, ("data_percent",), "refused"),
    ({f"lv_uuid pve/snap_{VOLUME}_antigrafa_B": ""}, (), "its LVM UUID is unknown"),
])
def test_the_backup_goes_on_when_its_snapshot_cannot_be_kept(replies, fail, why, caplog):
    src = _thin(FakeSSH(_node(**replies), fail))
    src.prepare()
    assert not src.keeps_base and src.manifest_extra() == {}
    assert "the next backup reads the whole disk" in caplog.text and why in caplog.text


@pytest.mark.parametrize("kwargs", [{"keep": False}, {"remote_hash": False}])
def test_a_snapshot_not_meant_to_stay_asks_nothing_of_the_pool(kwargs, caplog):
    ssh = FakeSSH(_node())
    src = _thin(ssh, **kwargs)
    src.prepare()
    assert not src.keeps_base and not any("data_percent" in c for c in ssh.commands) and caplog.text == ""


@pytest.mark.parametrize(("uuid", "removed"), [("uuid-A", True), ("another", False), ("", False)])
def test_the_previous_thin_base_goes_only_if_it_is_the_one_kept(uuid, removed):
    ssh = FakeSSH(_node(**{f"lv_uuid pve/snap_{VOLUME}_antigrafa_A": uuid}))
    _thin(ssh).drop_base()
    assert (f"lvremove -f pve/snap_{VOLUME}_antigrafa_A" in ssh.commands) is removed


# --------------------------------------------------------------------------- the platform

GUEST = Guest("100", "vm", "web", "pve1", "stopped")


class API:
    def __init__(self, config):
        self.config, self.snapshots, self.asked = config, [], []

    def guest_config(self, guest):
        return self.config

    def storage(self, sid):
        return {"type": "lvmthin", "vgname": "pve", "thinpool": "data"}

    def permissions(self, path):
        return {"VM.Audit", "VM.Snapshot"}

    def list_snapshots(self, guest):
        return [{"name": n} for n in self.snapshots]


def _platform(ssh, mode="auto", disks=1, **settings):
    api = API({f"scsi{i}": f"local-lvm:vm-100-disk-{i},size=64M" for i in range(disks)})
    s = ProxmoxSettings(url="https://pve", token_id="a@pve!b", snapshot_mode=mode, **settings)
    return ProxmoxPlatform("c1", s, api=api, ssh_for_host=lambda node: ssh)


PYTHON3 = {"command -v python3": "/usr/bin/python3\n"}


def test_auto_takes_storage_snapshots_of_thin_volumes_to_keep_a_base(caplog):
    caplog.set_level(logging.INFO)
    ssh = FakeSSH({**PYTHON3, **_node()})
    _platform(ssh, disks=2).plan_backup(GUEST, "antigrafa_B")
    assert "captured by storage (incremental: the snapshot of scsi0, scsi1 stays as the next base)" in caplog.text
    assert sum("data_percent" in c for c in ssh.commands) == 1  # one pool, asked once


@pytest.mark.parametrize(("replies", "fail", "why"), [
    ({"data_percent": "  85.00:3.10\n"}, (), "local-lvm: no incremental reads: thin pool pve/data: data 85% full"),
    ({}, ("data_percent",), "local-lvm: no incremental reads: "),
])
def test_auto_lets_proxmox_snapshot_thin_volumes_that_cannot_keep_a_base(replies, fail, why, caplog):
    caplog.set_level(logging.INFO)
    ssh = FakeSSH({**PYTHON3, **_node(**replies)}, fail)
    _platform(ssh).plan_backup(GUEST, "antigrafa_B")
    assert "captured by proxmox" in caplog.text and why in caplog.text


def test_a_thin_base_stays_then_goes_with_the_next_backup(caplog):
    caplog.set_level(logging.INFO)
    prefix = f"snap_{VOLUME}_"
    left = "".join(f"  {prefix}{n}\n" for n in ("antigrafa_A", "antigrafa_B", "antigrafa_K", "antigrafa_P", "mine"))
    ssh = FakeSSH({**PYTHON3, **_node(**{"-o lv_name pve": left})})
    platform = _platform(ssh, mode="storage")
    platform.api.snapshots = ["antigrafa_P"]  # in Proxmox's list: only Proxmox deletes it
    previous = {"disks": [{"key": "scsi0", "volume": f"local-lvm:{VOLUME}", "format": "raw", "size": SIZE,
                           "source_snapshot": {"name": "antigrafa_A", "guid": "uuid-A"}}]}
    [disk] = platform.plan_backup(GUEST, "antigrafa_B", previous=previous).disks
    assert disk.base == ("antigrafa_A", "uuid-A") and disk.base_size == SIZE
    disk.prepare()
    assert platform.release_snapshot(GUEST, "antigrafa_B") is True  # kept
    assert platform.leftover_snapshots(GUEST, "antigrafa_") == ["antigrafa_B", "antigrafa_K", "antigrafa_P"]
    platform.drop_previous_bases(GUEST, "antigrafa_B", "antigrafa_")
    removed = [c for c in ssh.commands if "lvremove" in c]
    assert removed[0] == f"lvremove -f pve/{prefix}antigrafa_A"
    # antigrafa_K: the snapshot of a run that was killed. Never the new base nor the user's.
    assert {n for n in ("A", "B", "K", "P") if any(f"antigrafa_{n}" in c for c in removed)} == {"A", "K"}
    assert not any("mine" in c for c in removed)
