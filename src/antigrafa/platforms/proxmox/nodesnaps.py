"""Antigrafa's snapshots on the storages: ZFS and LVM-thin of a node, and Ceph RBD.

Proxmox does not show them (``snapshot_mode = "storage"``, ``incremental``), and a guest
no longer backed up keeps its last one for ever. One command per kind of storage lists
them all, whatever the guest, its configuration or the mode of its backups today.
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass

from ...snapnames import parse
from ...ssh import SSHHost
from .capture import rbd_command, rbd_pool

# A storage the node does not have is not an error; a list that fails is one
ZFS_LIST = "if command -v zfs >/dev/null; then zfs list -Hp -t snapshot -o name,guid,used; fi"
LVM_LIST = "if command -v lvs >/dev/null; then lvs --noheadings --separator '|' -o vg_name,lv_name,lv_uuid; fi"
TIMEOUT = 300.0  # a node may hold thousands of snapshots

_VOLUME = re.compile(r"^(?:vm|subvol|base)-(\d+)-")


@dataclass(frozen=True)
class Found:
    storage: str  # "ZFS", "LVM-thin" or "Ceph RBD"
    path: str  # rpool/data/vm-100-disk-0@antigrafa_..., pve/snap_vm-100-disk-0_antigrafa_...
    name: str  # antigrafa_...
    uid: str  # ZFS GUID, LVM UUID, Ceph snapshot id
    guest_id: str
    used: int | None  # space only this snapshot holds; None: LVM does not tell


def is_ours(name: str, prefix: str) -> bool:
    """A name Antigrafa writes, of any server, starting with ``prefix``."""
    return name.startswith(prefix) and parse(name) is not None


def list_snapshots(ssh: SSHHost, prefix: str) -> list[Found]:
    """The snapshots named by Antigrafa (``prefix``...) of the guests' volumes."""
    name = re.escape(prefix) + r"\w*"
    zfs = re.compile(rf"^(.+)@({name})$")
    lvm = re.compile(rf"^snap_(.+)_({name})$")
    found = []
    for line in ssh.run(ZFS_LIST, timeout=TIMEOUT).splitlines():
        path, uid, used = (line.split("\t") + ["", ""])[:3]
        m = zfs.match(path)
        volume = _VOLUME.match(m.group(1).rsplit("/", 1)[-1]) if m else None
        if m and volume and uid and is_ours(m.group(2), prefix):
            found.append(Found("ZFS", path, m.group(2), uid, volume.group(1), int(used) if used.isdigit() else None))
    for line in ssh.run(LVM_LIST, timeout=TIMEOUT).splitlines():
        vg, lv, uid = (line.strip().split("|") + ["", ""])[:3]
        m = lvm.match(lv)
        volume = _VOLUME.match(m.group(1)) if m else None
        if m and volume and uid and is_ours(m.group(2), prefix):
            found.append(Found("LVM-thin", f"{vg}/{lv}", m.group(2), uid, volume.group(1), None))
    return found


def list_rbd_snapshots(ssh: SSHHost, storage_id: str, cfg: dict, prefix: str) -> list[Found]:
    """The same on a Ceph RBD storage, asked through any node that uses it."""
    rbd, pool = rbd_command(storage_id, cfg), rbd_pool(cfg)
    out = ssh.run(f"{rbd} ls -l --format json {shlex.quote(pool)}", timeout=TIMEOUT)
    images = {str(e["image"]) for e in json.loads(out or "[]")
              if is_ours(str(e.get("snapshot") or ""), prefix) and _VOLUME.match(str(e.get("image") or ""))}
    found = []
    for image in sorted(images):
        gid = _VOLUME.match(image).group(1)
        found += [Found("Ceph RBD", f"{pool}/{image}@{name}", name, uid, gid, None)
                  for name, uid in _rbd_ids(ssh, rbd, f"{pool}/{image}").items() if is_ours(name, prefix)]
    return found


def _rbd_ids(ssh: SSHHost, rbd: str, image: str) -> dict[str, str]:
    out = ssh.run(f"{rbd} snap ls --format json {shlex.quote(image)}", timeout=TIMEOUT)
    return {str(s["name"]): str(s["id"]) for s in json.loads(out or "[]")}


def delete_rbd_snapshot(ssh: SSHHost, storage_id: str, cfg: dict, path: str, uid: str) -> None:
    """Delete one snapshot of a Ceph RBD storage, only if it still is the one listed."""
    image, sep, name = path.partition("@")
    if not sep or not name:  # without it, the image itself
        raise ValueError(f"{path} is not a Ceph RBD snapshot")
    rbd = rbd_command(storage_id, cfg)
    if _rbd_ids(ssh, rbd, image).get(name) != uid:
        raise ValueError(f"{path}: changed since it was listed, not deleted")
    ssh.run(f"{rbd} snap rm --no-progress {shlex.quote(path)}", timeout=TIMEOUT)


def delete_command(storage: str, path: str, uid: str) -> str:
    """Delete one snapshot, only if it still is the one listed (``uid``)."""
    q = shlex.quote(path)
    if storage == "ZFS":
        if "@" not in path:  # without it, the volume itself
            raise ValueError(f"{path} is not a ZFS snapshot")
        check, delete = f"zfs get -Hp -o value guid {q}", f"zfs destroy {q}"
    else:
        if not path.rsplit("/", 1)[-1].startswith("snap_"):
            raise ValueError(f"{path} is not an LVM-thin snapshot")
        check, delete = f"lvs --noheadings -o lv_uuid {q}", f"lvremove -f {q}"
    return (f'uid=$({check}) && [ "$(echo $uid)" = {shlex.quote(uid)} ] '
            f"|| {{ echo 'changed since it was listed, not deleted' >&2; exit 1; }}; {delete}")
