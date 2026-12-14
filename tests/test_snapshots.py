"""``antigrafa snapshots``: the snapshots Antigrafa left on the nodes, listed and deleted.

Against a real thin pool: test_thin_live.py.
"""

import json
import threading
from datetime import datetime, timezone

import pytest

from antigrafa import cli, snapnames, snapshots
from antigrafa.platforms.base import Guest, Platform, PlatformError, StorageSnapshot
from antigrafa.platforms.proxmox import ProxmoxPlatform, ProxmoxSettings, nodesnaps
from antigrafa.runlock import EXCLUSIVE
from antigrafa.snapshots import Scope
from antigrafa.ssh import RemoteCommandError

GiB = 1 << 30
MACHINE = "6f1c2a9b-04de-4c11-9d3a-0123456789ab"  # this server; its id in the names: 6f1c2a9b04de
A, B, C = (f"antigrafa_6f1c2a9b04de_2026120{day}T020000" for day in (1, 2, 3))
OTHER = "antigrafa_0a0b0c0d0e0f_20261201T020000"  # another server's
OLD = "antigrafa_20261201T020000"  # made by an older version: whose?

ZFS = f"""rpool/data/vm-100-disk-0@{A}\t111\t{3 * GiB}
rpool/data/vm-100-disk-0@{B}\t222\t4096
rpool/data/vm-100-disk-0@before-upgrade\t333\t0
rpool/data/vm-100-disk-0@antigrafa_mine\t334\t0
rpool/data/vm-100-disk-0@antigrafa_20261399T020000\t335\t0
rpool/data/subvol-210-disk-0@{A}\t444\t0
rpool/backups@{A}\t555\t0
"""
LVM = f"""  pve|data|uuid-pool
  pve|vm-300-disk-0|uuid-vol
  pve|snap_vm-300-disk-0_{A}|uuid-A
  pve|snap_vm-300-disk-0_before|uuid-x
"""


class Node:
    def __init__(self, zfs="", lvm="", fail="", rbd=None):
        self.zfs, self.lvm, self.fail, self.commands = zfs, lvm, fail, []
        self.rbd = rbd or {}  # image -> {snapshot: id}

    def run(self, cmd, timeout=120):
        self.commands.append(cmd)
        if self.fail and self.fail in cmd:
            raise RemoteCommandError("node", cmd, 1, "refused")
        if " ls -l --format json" in cmd:
            listed = [{"image": image.rsplit("/", 1)[-1], "size": 1} for image in self.rbd]
            return json.dumps(listed + [{"image": image.rsplit("/", 1)[-1], "snapshot": name}
                                        for image, snaps in self.rbd.items() for name in snaps])
        if " snap ls --format json" in cmd:
            return json.dumps([{"id": i, "name": n} for n, i in self.rbd[cmd.split()[-1]].items()])
        return {nodesnaps.ZFS_LIST: self.zfs, nodesnaps.LVM_LIST: self.lvm}.get(cmd, "")


# --------------------------------------------------------------------------- on a node


def test_only_the_snapshots_of_antigrafa_on_guest_volumes_are_found():
    found = nodesnaps.list_snapshots(Node(ZFS, LVM), "antigrafa_")
    assert [(f.storage, f.path, f.uid, f.guest_id, f.used) for f in found] == [
        ("ZFS", f"rpool/data/vm-100-disk-0@{A}", "111", "100", 3 * GiB),
        ("ZFS", f"rpool/data/vm-100-disk-0@{B}", "222", "100", 4096),
        ("ZFS", f"rpool/data/subvol-210-disk-0@{A}", "444", "210", 0),
        ("LVM-thin", f"pve/snap_vm-300-disk-0_{A}", "uuid-A", "300", None),
    ]


def test_a_snapshot_is_deleted_only_if_it_is_still_the_one_listed():
    zfs = nodesnaps.delete_command("ZFS", f"rpool/data/vm-100-disk-0@{A}", "111")
    assert zfs.startswith(f"uid=$(zfs get -Hp -o value guid rpool/data/vm-100-disk-0@{A}) && [ ")
    assert "= 111 ] || { " in zfs and zfs.endswith(f"exit 1; }}; zfs destroy rpool/data/vm-100-disk-0@{A}")
    lvm = nodesnaps.delete_command("LVM-thin", f"pve/snap_vm-300-disk-0_{A}", "uuid-A")
    assert lvm.endswith(f"exit 1; }}; lvremove -f pve/snap_vm-300-disk-0_{A}")


@pytest.mark.parametrize(("storage", "path"), [("ZFS", "rpool/data/vm-100-disk-0"), ("LVM-thin", "pve/vm-300-disk-0")])
def test_the_volume_itself_is_never_deleted(storage, path):
    with pytest.raises(ValueError, match="is not an? .* snapshot"):
        nodesnaps.delete_command(storage, path, "1")


# --------------------------------------------------------------------------- the Proxmox platform


class API:
    def __init__(self):
        self.snapshots, self.configs, self.node_list = {}, {}, [("pve1", "online"), ("pve2", "online")]
        self.storage_list, self.deleted = [{"storage": "local-zfs", "type": "zfspool"}], []

    def guests(self):
        return [Guest("100", "vm", "web", "pve1", "running"), Guest("210", "ct", "dns", "pve1", "running"),
                Guest("300", "vm", "db", "pve2", "running")]

    def nodes(self):
        return [{"node": n, "status": s} for n, s in self.node_list]

    def list_snapshots(self, guest):
        if isinstance(self.snapshots, Exception):
            raise self.snapshots
        return [{"name": n, "snaptime": 1700000000} for n in self.snapshots.get(guest.id, ["current"])]

    def delete_snapshot(self, guest, name):
        self.deleted.append((guest.id, name))

    def storages(self):
        return self.storage_list

    def storage(self, sid):
        return next(s for s in self.storage_list if s["storage"] == sid)

    def guest_config(self, guest):
        return self.configs.get(guest.id, {})


def _proxmox(nodes, api=None):
    settings = ProxmoxSettings(url="https://pve", token_id="a@pve!b")
    return ProxmoxPlatform("cluster1", settings, api=api or API(), ssh_for_host=lambda name: nodes[name])


def test_every_node_is_looked_at_with_what_proxmox_knows_of_each_guest():
    api = API()
    api.snapshots, api.configs = {"210": ["current", A]}, {"300": {"lock": "backup"}}
    found, problems = _proxmox({"pve1": Node(zfs=ZFS), "pve2": Node(lvm=LVM)}, api).storage_snapshots("antigrafa_")
    assert problems == []
    # The one Proxmox lists is told once, not again for each of its disks
    assert [(s.host, s.storage, s.guest_id, s.guest.name, s.in_platform, s.lock) for s in found] == [
        ("pve1", "Proxmox", "210", "dns", True, ""),
        ("pve1", "ZFS", "100", "web", False, ""), ("pve1", "ZFS", "100", "web", False, ""),
        ("pve2", "LVM-thin", "300", "db", False, "backup"),
    ]


def test_a_node_that_cannot_be_looked_at_is_reported_the_others_are_listed():
    api = API()
    api.node_list = [("pve3", "offline"), ("pve2", "online"), ("pve1", "online")]
    nodes = {"pve1": Node(zfs=ZFS, fail="lvs"), "pve2": Node(lvm=LVM)}
    found, problems = _proxmox(nodes, api).storage_snapshots("antigrafa_")
    assert [s.host for s in found] == ["pve2"]
    assert problems[0].startswith("node pve1: ") and problems[1] == "node pve3: offline, not looked at"


def test_a_guest_proxmox_cannot_tell_about_is_marked():
    api = API()
    api.snapshots = OSError("connection refused")
    [s], problems = _proxmox({"pve1": Node(), "pve2": Node(lvm=LVM)}, api).storage_snapshots("antigrafa_")
    assert s.problem == "VM 300 (db) could not be looked at in Proxmox: connection refused"
    assert [p.split(" could")[0] for p in problems] == ["VM 100 (web)", "CT 210 (dns)"]  # it may have one, unseen


def test_the_platform_deletes_on_the_node_of_the_snapshot():
    nodes = {"pve1": Node(), "pve2": Node(lvm=LVM)}
    platform = _proxmox(nodes)
    [s] = platform.storage_snapshots("antigrafa_")[0]
    platform.delete_storage_snapshot(s)
    assert nodes["pve2"].commands[-1] == nodesnaps.delete_command("LVM-thin", s.path, "uuid-A")
    assert len(nodes["pve1"].commands) == 2  # only looked at


def test_a_snapshot_of_proxmox_on_any_storage_is_found_and_deleted_by_proxmox():
    api = API()
    api.snapshots = {"100": ["before-upgrade", A, "current"]}  # on NFS, say: no node sees it
    nodes = {"pve1": Node(), "pve2": Node()}
    platform = _proxmox(nodes, api)
    [s], problems = platform.storage_snapshots("antigrafa_")
    assert (s.path, s.storage, s.host, problems) == (f"qemu/100@{A}", "Proxmox", "pve1", [])
    platform.delete_storage_snapshot(s)
    assert api.deleted == [("100", A)]
    api.snapshots = {"100": ["current"]}
    with pytest.raises(PlatformError, match="changed since it was listed"):
        platform.delete_storage_snapshot(s)
    assert len(api.deleted) == 1 and not any("destroy" in c for c in nodes["pve1"].commands)


def test_the_snapshots_of_ceph_storages_are_found_once_and_deleted():
    api = API()
    api.storage_list = [
        {"storage": "ceph", "type": "rbd", "pool": "vms", "nodes": "pve2"},
        {"storage": "ceph-ct", "type": "rbd", "pool": "vms"},  # the same pool
        {"storage": "off", "type": "rbd", "pool": "old", "disable": 1},
        {"storage": "far", "type": "rbd", "pool": "far", "nodes": "pve9"},
    ]
    rbd = {"vms/vm-300-disk-0": {A: 4, "mine": 5}, "vms/vm-100-disk-0": {"mine": 6}, "vms/other": {A: 7}}
    nodes = {"pve1": Node(), "pve2": Node(rbd=rbd)}
    platform = _proxmox(nodes, api)
    [s], problems = platform.storage_snapshots("antigrafa_")
    assert (s.storage, s.path, s.uid, s.guest.name, s.shared) == ("Ceph RBD", f"vms/vm-300-disk-0@{A}", "4", "db", "ceph")
    assert problems == ["storage far: no node that uses it is online, not looked at"]
    platform.delete_storage_snapshot(s)
    assert nodes["pve2"].commands[-1] == f"rbd snap rm --no-progress vms/vm-300-disk-0@{A}"
    rbd["vms/vm-300-disk-0"][A] = 8  # deleted and made again
    with pytest.raises(ValueError, match="changed since it was listed"):
        platform.delete_storage_snapshot(s)
    with pytest.raises(ValueError, match="is not a Ceph RBD snapshot"):
        nodesnaps.delete_rbd_snapshot(nodes["pve2"], "ceph", api.storage_list[0], "vms/vm-300-disk-0", "4")


def test_a_ceph_storage_that_does_not_answer_is_reported():
    api = API()
    api.storage_list = [{"storage": "ceph", "type": "rbd"}]
    found, problems = _proxmox({"pve1": Node(fail="rbd"), "pve2": Node()}, api).storage_snapshots("antigrafa_")
    assert found == [] and problems[0].startswith("storage ceph: ")


def test_a_platform_without_storages_to_look_at_says_so():
    with pytest.raises(PlatformError, match="not supported on other"):
        Platform.storage_snapshots(type("P", (), {"type": "other"})(), "antigrafa_")
    with pytest.raises(PlatformError, match="not supported on other"):
        Platform.delete_storage_snapshot(type("P", (), {"type": "other"})(), None)


def test_a_backup_through_qemu_deletes_the_bases_another_mode_left():
    class QemuAPI(API):
        def guest_config(self, guest):
            return {"scsi0": "local-zfs:vm-100-disk-0", "scsi1": "local-lvm:vm-100-disk-1"}

        def storage(self, sid):
            return {"local-zfs": {"type": "zfspool", "pool": "rpool/data"},
                    "local-lvm": {"type": "lvmthin", "vgname": "pve", "thinpool": "data"}}[sid]

    class QemuNode(Node):
        def run(self, cmd, timeout=120):
            super().run(cmd, timeout)
            if cmd.startswith("command -v python3"):
                return "/usr/bin/python3"
            if cmd.startswith("zfs list -H -o name -t snapshot -d 1"):
                return f"rpool/data/vm-100-disk-0@{A}\nrpool/data/vm-100-disk-0@mine\n"
            return f"snap_vm-100-disk-1_{A}\n" if cmd.startswith("lvs --noheadings -o lv_name pve") else ""

    node = QemuNode()
    settings = ProxmoxSettings(url="https://pve", token_id="a@pve!b", snapshot_mode="qemu")
    platform = ProxmoxPlatform("cluster1", settings, api=QemuAPI(), ssh_for_host=lambda name: node)
    guest = Guest("100", "vm", "web", "pve1", "running")
    platform.plan_backup(guest, B)
    platform.drop_previous_bases(guest, B, "antigrafa_")
    deleted = [c for c in node.commands if "zfs destroy" in c or "lvremove" in c]
    assert len(deleted) == 2 and f"vm-100-disk-0@{A}" in deleted[0] and f"snap_vm-100-disk-1_{A}" in deleted[1]


def test_a_backup_never_deletes_the_bases_of_another_server():
    class TwoServers(Node):
        def run(self, cmd, timeout=120):
            super().run(cmd, timeout)
            if cmd.startswith("zfs list -H -o name -t snapshot -d 1"):
                return "".join(f"rpool/data/vm-100-disk-0@{n}\n" for n in (A, B, OTHER, OLD))
            return "/usr/bin/python3" if cmd.startswith("command -v python3") else ""

    class OneDisk(API):
        def guest_config(self, guest):
            return {"scsi0": "local-zfs:vm-100-disk-0"}

        def storage(self, sid):
            return {"type": "zfspool", "pool": "rpool/data"}

    node = TwoServers()
    settings = ProxmoxSettings(url="https://pve", token_id="a@pve!b", snapshot_mode="storage")
    platform = ProxmoxPlatform("cluster1", settings, api=OneDisk(), ssh_for_host=lambda name: node)
    platform.plan_backup(WEB, B)
    platform.drop_previous_bases(WEB, B, snapnames.own_prefix(MACHINE))
    [deleted] = [c for c in node.commands if "zfs destroy" in c]
    assert A in deleted


# --------------------------------------------------------------------------- the names


def test_a_name_tells_whose_the_snapshot_is_and_fits_in_proxmox():
    assert snapnames.server_id(MACHINE) == "6f1c2a9b04de" and snapnames.own_prefix(None) == "antigrafa_"
    name = snapnames.own_prefix(MACHINE) + "20261201T020000"
    assert name == A and len(name) <= 40  # the longest name Proxmox accepts
    taken = datetime(2026, 12, 1, 2, tzinfo=timezone.utc)
    assert snapnames.parse(A) == ("6f1c2a9b04de", taken) and snapnames.parse(OLD) == ("", taken)
    for name in ("antigrafa_mine", "antigrafa_20261399T020000", "antigrafa_6F1C2A9B04DE_20261201T020000", f"x{A}", f"{A}x"):
        assert snapnames.parse(name) is None


# --------------------------------------------------------------------------- the command

WEB = Guest("100", "vm", "web", "pve1", "running")


def _snap(name, uid, guest=WEB, host="pve1", **kwargs):
    return StorageSnapshot(host, "ZFS", f"rpool/data/vm-{guest.id if guest else 999}-disk-0@{name}", name, uid,
                           guest.id if guest else "999", 4096, guest, **kwargs)


class FakePlatform:
    name = "cluster1"

    def __init__(self, *found, problems=()):
        self.found, self.problems, self.deleted, self.fail = list(found), list(problems), [], ()

    def storage_snapshots(self, prefix):
        assert prefix == "antigrafa_"
        return list(self.found), list(self.problems)

    def delete_storage_snapshot(self, s):
        if s.name in self.fail:
            raise RemoteCommandError("pve1", "zfs destroy", 1, "dataset is busy")
        self.found.remove(s)
        self.deleted.append(s.name)


@pytest.fixture
def lab(tmp_path, monkeypatch):
    """A configuration, a target where the last backup of VM 100 kept snapshot B, and the
    node: that base, and the snapshot A nobody uses."""
    target = tmp_path / "repo"
    config = tmp_path / "antigrafa.toml"
    config.write_text(
        '[source.cluster1]\ntype = "proxmox"\nurl = "https://pve1:8006"\ntoken_id = "a@pve!b"\ntoken_secret = "x"\n'
        f'[target.local]\npath = "{target.as_posix()}"\n[instance]\nname = "here"\n'
        f'[scheduler]\ndata_dir = "{(tmp_path / "sched").as_posix()}"\n'
    )
    (tmp_path / "sched").mkdir()
    (tmp_path / "sched" / "machine-id").write_text(MACHINE)
    for day, name, uid in (("01", A, "111"), ("02", B, "222")):
        directory = target / "here" / "cluster1" / "vm" / "100" / f"2026-12-{day}T02-00-00Z"
        directory.mkdir(parents=True)
        manifest = {"disks": [{"key": "scsi0", "source_snapshot": {"name": name, "guid": uid}}, {"key": "scsi1"}]}
        (directory / "manifest.json").write_text(json.dumps(manifest))

    class Lab:
        platform = FakePlatform(_snap(A, "111"), _snap(B, "222"))
        manifest = directory / "manifest.json"
        marker = target / "here" / ".instance.json"
        toml = config

        def run(self, *args):
            return cli.main(["-c", str(config), "snapshots", *args])

    lab = Lab()
    monkeypatch.setattr(cli, "open_platform", lambda cfg, name: lab.platform)
    return lab


def test_the_list_tells_the_base_of_the_next_backup_from_what_is_left_over(lab, capsys):
    assert lab.run() == 0
    lines = capsys.readouterr().out.splitlines()
    assert f"rpool/data/vm-100-disk-0@{A}" in lines[0] and "left over: no backup uses it" in lines[1]
    assert f"rpool/data/vm-100-disk-0@{B}" in lines[2] and "base of the next backup" in lines[3]
    assert lab.platform.deleted == []


def test_leftovers_alone_are_deleted_the_base_stays(lab, capsys):
    assert lab.run("--leftovers", "--delete", "--yes") == 0
    out = capsys.readouterr().out
    assert lab.platform.deleted == [A] and "1 snapshot(s) deleted" in out and B not in out
    assert lab.run("--leftovers") == 0
    assert "no Antigrafa snapshot left over on the nodes" in capsys.readouterr().out


def test_every_snapshot_of_a_guest_is_deleted_before_a_rollback(lab, capsys):
    other = _snap(A, "9", Guest("200", "vm", "mail", "pve1"))
    lab.platform.found.append(other)
    assert lab.run("--guest", "100", "--delete", "--yes") == 0
    assert lab.platform.deleted == [A, B] and lab.platform.found == [other]
    assert "1 of them: base of a next backup, which will read the whole disk once" in capsys.readouterr().out


def test_a_dry_run_or_a_no_deletes_no_snapshot(lab, monkeypatch, capsys):
    assert lab.run("--leftovers", "--delete", "--dry-run") == 0
    assert "dry run: nothing changed" in capsys.readouterr().out
    monkeypatch.setattr(cli, "_confirm", lambda question: False)
    assert lab.run("--leftovers", "--delete") == 1
    assert "nothing deleted" in capsys.readouterr().out and lab.platform.deleted == []


def test_delete_says_what_it_needs(lab, caplog):
    assert lab.run("--delete") == 2
    assert "--delete needs --leftovers, --guest or --all" in caplog.text
    for wrong in (["--guest", "100"], ["--leftovers"]):
        assert lab.run("--all", "--delete", *wrong) == 2
    assert "not with --guest or --leftovers" in caplog.text and lab.platform.deleted == []


@pytest.mark.parametrize("args", [("--leftovers",), ("--guest", "100")])
def test_snapshots_of_locked_guests_or_guests_not_seen_stay(lab, args, caplog, capsys):
    lab.platform.found = [_snap(A, "111", in_platform=True, lock="snapshot"), _snap(C, "3", lock="backup"),
                          _snap(C, "4", problem="VM 100 (web) could not be looked at in Proxmox: timeout")]
    assert lab.run(*args, "--delete", "--yes") == 0
    assert lab.platform.deleted == [] and "nothing to delete" in capsys.readouterr().out
    for why in ("VM 100 (web) is locked (snapshot)", "VM 100 (web) is locked (backup)", "timeout"):
        assert why in caplog.text


def test_copies_on_another_node_and_unknown_guests_are_not_left_over(lab, caplog, capsys):
    lab.platform.found = [_snap(B, "222", host="pve2"), _snap(A, "5", guest=None)]
    assert lab.run("--leftovers", "--delete", "--yes") == 0
    assert lab.platform.deleted == []
    assert "copy on another node than the guest's" in caplog.text and "no such guest, or a template" in caplog.text


@pytest.mark.parametrize("broken", ["manifest", "target"])
def test_nothing_is_left_over_while_a_backup_cannot_be_read(lab, broken, monkeypatch, caplog):
    if broken == "manifest":
        lab.manifest.write_text("{")
    else:
        def unavailable(cfg, name):
            raise OSError("not mounted")

        monkeypatch.setattr(snapshots, "open_repository", unavailable)
    assert lab.run("--leftovers", "--delete", "--yes") == 1
    assert lab.platform.deleted == [] and "it may be the base of the next one" in caplog.text


def test_a_node_not_looked_at_makes_the_list_incomplete(lab, caplog, capsys):
    lab.platform = FakePlatform(problems=["node pve3: offline, not looked at"])
    assert lab.run() == 1
    assert "pve3: offline" in caplog.text and "on the nodes looked at" in capsys.readouterr().out


def test_a_snapshot_that_cannot_be_deleted_is_reported_the_others_go(lab, caplog, capsys):
    lab.platform.fail = (A,)
    assert lab.run("--guest", "100", "--delete", "--yes") == 1
    assert lab.platform.deleted == [B] and "dataset is busy" in caplog.text
    assert "1 snapshot(s) deleted, 1 failed" in capsys.readouterr().out


def test_a_snapshot_that_became_a_base_meanwhile_is_left_alone(lab, monkeypatch, capsys):
    def confirm(question):  # a backup ends while the question is on the screen
        lab.manifest.write_text(json.dumps({"disks": [{"source_snapshot": {"name": A, "guid": "111"}}]}))
        return True

    monkeypatch.setattr(cli, "_confirm", confirm)
    assert lab.run("--leftovers", "--delete") == 0
    assert lab.platform.deleted == []
    assert "0 snapshot(s) deleted, 1 changed meanwhile and left alone" in capsys.readouterr().out


def test_the_deletion_waits_until_no_backup_runs():
    assert {"snapshot deletion", "snapshots"} <= EXCLUSIVE


def test_a_snapshot_left_over_in_the_list_of_proxmox_is_deleted_too(lab):
    lab.platform.found = [_snap(A, "111", in_platform=True)]
    assert lab.run("--leftovers", "--delete", "--yes") == 0 and lab.platform.deleted == [A]


@pytest.mark.parametrize("args", [("--leftovers",), ("--guest", "100"), ("--all",)])
def test_the_snapshots_of_another_server_are_listed_never_deleted(lab, args, caplog, capsys):
    other, old = _snap(OTHER, "7"), _snap(OLD, "8")
    lab.platform.found = [_snap(A, "111"), other, old]
    assert lab.run() == 0
    out = capsys.readouterr().out
    assert "of another Antigrafa server (0a0b0c0d0e0f)" in out and "made by an older version" in out
    assert lab.run(*args, "--delete", "--yes") == 0
    assert lab.platform.deleted == [A] and lab.platform.found == [other, old]


def test_a_base_with_an_older_name_is_this_servers_when_its_backup_names_it(lab):
    lab.manifest.write_text(json.dumps({"disks": [{"source_snapshot": {"name": OLD, "guid": "8"}}]}))
    lab.platform.found = [_snap(OLD, "8"), _snap(OLD, "9")]  # same name, on a disk no backup of ours names
    assert lab.run("--all", "--delete", "--yes") == 0
    assert [s.uid for s in lab.platform.found] == ["9"]


def test_what_the_backups_of_another_server_name_is_not_this_servers(lab, caplog):
    lab.marker.write_text(json.dumps({"machine_id": "0a0b0c0d-0e0f-4000-8000-000000000000"}))
    lab.manifest.write_text(json.dumps({"disks": [{"source_snapshot": {"name": OTHER, "guid": "7"}}]}))
    lab.platform.found = [_snap(OTHER, "7")]
    assert lab.run("--all", "--delete", "--yes") == 1
    assert lab.platform.deleted == [] and "belongs to another Antigrafa server" in caplog.text


# --------------------------------------------------------------------------- a server retired


def test_a_server_retired_leaves_no_snapshot_whatever_its_state(lab, capsys):
    other = _snap(OTHER, "7")
    lab.platform.found += [_snap(C, "3", lock="backup"), _snap(C, "4", host="pve2"), _snap(C, "5", guest=None),
                           _snap(C, "6", in_platform=True), other]
    assert lab.run("--all", "--delete", "--dry-run") == 0 and lab.platform.deleted == []
    assert lab.run("--all", "--delete", "--yes") == 0
    assert lab.platform.found == [other]
    out = capsys.readouterr().out
    assert "6 snapshot(s) deleted" in out and "cluster1: no snapshot of this server is left" in out
    assert "Stop the jobs of this server before you retire it" in out
    assert lab.run("--all") == 0 and "no Antigrafa snapshot of this server on the nodes" in capsys.readouterr().out


@pytest.mark.parametrize("trouble", ["node", "busy", "locked"])
def test_a_cleanup_that_leaves_something_says_so(lab, trouble, capsys):
    if trouble == "node":
        lab.platform.problems = ["node pve3: offline, not looked at"]
    elif trouble == "busy":
        lab.platform.fail = (A,)
    else:
        lab.platform.found.append(_snap(C, "3", in_platform=True, lock="snapshot"))
    assert lab.run("--all", "--delete", "--yes") == 1
    out = capsys.readouterr().out
    assert "cluster1: cleanup NOT complete" in out and "Stop the jobs" not in out
    assert {"node": "pve3: offline", "busy": "1 failed", "locked": "is locked (snapshot)"}[trouble] in out


def test_every_source_is_cleaned(lab, monkeypatch, capsys):
    lab.toml.write_text(lab.toml.read_text() + '[source.cluster2]\ntype = "proxmox"\nurl = "https://pve2:8006"\n'
                        'token_id = "a@pve!b"\ntoken_secret = "x"\n')
    second = FakePlatform(_snap(C, "3"))
    second.name = "cluster2"
    monkeypatch.setattr(cli, "open_platform", lambda cfg, name: {"cluster1": lab.platform, "cluster2": second}[name])
    assert lab.run("--all", "--delete", "--yes") == 0
    assert lab.platform.found == second.found == []
    out = capsys.readouterr().out
    assert "Source cluster2:" in out and "cluster2: no snapshot of this server is left" in out


def test_a_deletion_cancelled_stops_there(lab):
    from antigrafa.config import load_config

    cancel = threading.Event()
    cancel.set()
    done = snapshots.remove(load_config(str(lab.toml)), lab.platform, Scope(every=True), cancel=cancel)
    assert done.cancelled and not done.complete and lab.platform.deleted == [] and len(done.left) == 2


def test_the_age_comes_from_the_name_of_the_snapshot():
    entry = snapshots.Entry(_snap(A, "1"), snapshots.LEFTOVER, "")
    assert entry.age(datetime(2026, 12, 1, 23, 30, tzinfo=timezone.utc)) == "21 h"
    assert entry.age(datetime(2026, 12, 11, 3, 0, tzinfo=timezone.utc)) == "10 d"
    assert snapshots.Entry(_snap("x", "1"), snapshots.LEFTOVER, "").age() == "?"
