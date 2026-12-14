"""Which chunks of an LVM-thin volume changed between two snapshots.

A thin pool maps each block of a volume to a block of the pool. Two snapshots of a volume
share the blocks not written in between (a write to a shared block goes to a new one), so
``thin_delta`` compares the two mappings and no data is read: ``same`` blocks did not
change, any other (``different``, ``left_only``: discarded since, ``right_only``: new) did.
A block in neither is unmapped in both: zeros, unchanged.

``thin_delta`` cannot read the metadata of a pool in use, only a metadata snapshot of it.
A pool has one at most: the script below reserves it, reads it and releases it, under a
lock, so that two backups take turns. One left by a script that was killed would stay for
ever (it survives a reboot) and take metadata space: its place is recorded on the node
as soon as it exists, and the next script releases it. One that someone else holds is
never touched.

Anything unexpected fails: the volume is then read in full.
"""

from __future__ import annotations

import json
import shlex

from ...ssh import SSHHost, StoppableSSH

# The pool must keep room for the guests: a full thin pool stops their writes. Above
# this (data or metadata, in percent), no snapshot is kept between two backups.
POOL_FULL = 80.0

# argv: chunk size, size of the volume, volume group, base snapshot, new snapshot.
# Prints {"ranges": [[first, last], ...], "records": n}; fails with a message.
THIN_SCRIPT = r'''
import fcntl, json, os, signal, subprocess, sys, tempfile
import xml.etree.ElementTree as ET

STATE = "/var/lib/antigrafa/thin"  # on the disk: a metadata snapshot survives a reboot
CHANGED = ("different", "left_only", "right_only")


class ThinError(Exception):
    pass


def run(*command):
    p = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, err = p.communicate()
    if p.returncode:
        raise ThinError("%s failed (exit %d): %s" % (
            command[0], p.returncode, err.decode("utf-8", "replace").strip()))
    return out.decode("utf-8", "replace")


def changed_chunks(stream, chunk_size, size):
    """Sorted, merged (first, last) chunk ranges that differ, and the differences read."""
    block, diff, extents, records = 0, False, [], 0
    for event, e in ET.iterparse(stream, events=("start", "end")):
        if event == "start":
            if e.tag == "superblock":
                block = int(e.attrib["data_block_size"]) * 512
                if block <= 0:
                    raise ThinError("invalid block size")
            elif e.tag == "diff":
                diff = True
            elif e.tag != "same" and e.tag not in CHANGED:
                raise ThinError("unknown thin_delta output: <%s>" % e.tag)
            continue
        if e.tag in CHANGED:
            records += 1
            begin, length = int(e.attrib["begin"]) * block, int(e.attrib["length"]) * block
            if begin < 0 or length <= 0:
                raise ThinError("invalid range from thin_delta")
            if begin < size:
                end = min(begin + length, size)
                extents.append((begin // chunk_size, (end - 1) // chunk_size))
        e.clear()
    if not block or not diff:
        raise ThinError("unknown thin_delta output: no differences listed")
    ranges = []
    for first, last in sorted(extents):
        if ranges and first <= ranges[-1][1] + 1:
            ranges[-1][1] = max(ranges[-1][1], last)
        else:
            ranges.append([first, last])
    return ranges, records


def volume(vg, name):
    """(pool, thin id) of a thin volume."""
    fields = run("lvs", "--noheadings", "--separator", ":", "-o", "pool_lv,thin_id", vg + "/" + name)
    pool, _, thin_id = fields.strip().partition(":")
    if not pool or not thin_id.isdigit():
        raise ThinError("%s/%s is not a thin volume" % (vg, name))
    return pool, thin_id


def device(vg, name):
    """Device-mapper name of a logical volume: its hyphens are doubled."""
    return vg.replace("-", "--") + "-" + name.replace("-", "--")


def held(pool):
    """Where the metadata snapshot of the pool is, "" when it has none."""
    fields = run("dmsetup", "status", pool).split()
    if len(fields) < 7 or fields[2] != "thin-pool":
        raise ThinError("unknown status of the pool %s: %s" % (pool, " ".join(fields)))
    return "" if fields[6] == "-" else fields[6]


def release(pool, marker):
    run("dmsetup", "message", pool, "0", "release_metadata_snap")
    os.unlink(marker)


def release_ours(pool, marker):
    """Release the metadata snapshot a killed script left; never someone else's."""
    root = held(pool)
    try:
        with open(marker) as f:
            left = f.read().strip()
    except IOError:
        left = None
    if root and root == left:
        release(pool, marker)
    elif root:
        raise ThinError("the metadata snapshot of the pool is in use by another tool "
                        "(if none runs: dmsetup message %s 0 release_metadata_snap)" % pool)


def compare(pool, metadata, marker, base, snapshot, chunk_size, size):
    release_ours(pool, marker)
    run("dmsetup", "message", pool, "0", "reserve_metadata_snap")
    try:
        with open(marker, "w") as f:
            f.write(held(pool))
            f.flush()
            os.fsync(f.fileno())
        with tempfile.TemporaryFile() as errors:
            p = subprocess.Popen(["thin_delta", "-m", "--thin1", base, "--thin2", snapshot, metadata],
                                 stdout=subprocess.PIPE, stderr=errors)
            try:
                result, why = changed_chunks(p.stdout, chunk_size, size), None
            except (ThinError, ET.ParseError, KeyError, ValueError) as exc:
                result, why = None, exc
            p.stdout.close()
            if p.wait() and not (why and p.returncode < 0):  # killed by the pipe closed: not the cause
                errors.seek(0)
                raise ThinError("thin_delta failed (exit %d): %s" % (
                    p.returncode, errors.read().decode("utf-8", "replace").strip()))
            if why:
                raise ThinError("thin_delta: %s" % why)
            return result
    finally:
        release(pool, marker)


def main(chunk_size, size, vg, base, snapshot):
    pool, base_id = volume(vg, base)
    other, snapshot_id = volume(vg, snapshot)
    if pool != other:
        raise ThinError("the two snapshots are in two pools (%s, %s)" % (pool, other))
    metadata = run("lvs", "--noheadings", "-o", "metadata_lv", vg + "/" + pool).strip().strip("[]")
    if not metadata:
        raise ThinError("no metadata volume for the pool %s" % pool)
    if not os.path.isdir(STATE):
        os.makedirs(STATE, 0o700)
    name = device(vg, pool)
    with open(os.path.join(STATE, name + ".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        ranges, records = compare(name + "-tpool", "/dev/mapper/" + device(vg, metadata),
                                  os.path.join(STATE, name + ".held"), base_id, snapshot_id, chunk_size, size)
    return {"ranges": ranges, "records": records}


def stopped(signum, frame):
    raise ThinError("stopped by signal %d" % signum)  # the metadata snapshot is released


if __name__ == "__main__":
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(signum, stopped)
    try:
        result = main(int(sys.argv[1]), int(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5])
    except (ThinError, OSError) as exc:
        sys.stderr.write("%s\n" % exc)
        sys.exit(1)
    sys.stdout.write(json.dumps(result))
'''

# Only metadata is read, but another backup may be using the pool's metadata snapshot
TIMEOUT = 3600.0


def changed_ranges(
    ssh: SSHHost | StoppableSSH, vg: str, base: str, snapshot: str, size: int, chunk_size: int, prefix: str = ""
) -> tuple[list[tuple[int, int]], int]:
    """Chunk ranges of ``snapshot`` that may differ from ``base`` (two logical volumes of
    ``vg``), and the differences seen. Raises when it cannot tell: read everything."""
    args = " ".join(shlex.quote(a) for a in (str(int(chunk_size)), str(int(size)), vg, base, snapshot))
    out = ssh.run(f"{prefix}python3 -c {shlex.quote(THIN_SCRIPT)} {args}", timeout=TIMEOUT)
    answer = json.loads(out)
    ranges = [(int(first), int(last)) for first, last in answer["ranges"]]
    return ranges, int(answer["records"])


def pool_problem(ssh: SSHHost, vg: str, pool: str) -> str:
    """Why no snapshot may be kept in this thin pool between two backups; "": one may."""
    spec = shlex.quote(f"{vg}/{pool}")
    out = ssh.run(
        "command -v thin_delta >/dev/null || echo missing; "
        f"lvs --noheadings --separator : -o data_percent,metadata_percent {spec}"
    ).split()
    if "missing" in out:
        return "thin_delta not found on the node (apt install thin-provisioning-tools)"
    try:
        data, metadata = (float(value) for value in out[-1].split(":"))
    except (IndexError, ValueError):
        return f"usage of the thin pool {vg}/{pool} unknown"
    for what, used in (("data", data), ("metadata", metadata)):
        if used >= POOL_FULL:
            return f"thin pool {vg}/{pool}: {what} {used:g}% full (limit: {POOL_FULL:g}%)"
    return ""
