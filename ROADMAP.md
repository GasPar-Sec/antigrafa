# Roadmap

## Bugs

- [x] A base snapshot left on the node forever: with `incremental` (ZFS storage
      snapshots), deleting the latest backup of a guest left the snapshot it kept as the
      next base, and nothing removed it. Fixed: once a backup is complete, the other
      `antigrafa_` snapshots of the guest's zvols go (an old base, one left by a deleted
      backup or a killed run), never one Proxmox lists
- [x] Manifests read in the system encoding: on Windows (cp1252), a guest named `café`
      was read `cafÃ©`, and written back that way with its UUID. Fixed: manifests and the
      configuration are read as UTF-8
- [x] One unreadable manifest stopped `list`, `delete` and the UUID lookup for the whole
      target. Fixed: `list` shows it as unreadable, `verify` reports it as an error, the
      web page and the UUID check skip it, and `delete` removes it by its name or UUID
- [x] `delete` warns that after deleting the latest backup of a guest "a container is read
      whole once": true for a ZFS `incremental` disk, not for a container in the "files"
      format (only the files changed since the older backup are read). Fixed: the warning
      says what the next backup reads, disk by disk: "its incremental disks are read whole
      once" for incremental ZFS disks, "only the files changed since then are read" for a
      container in the "files" format, nothing for disks read whole every time anyway
- [x] The directory of a guest (`<source>/<vm|ct>/<id>/`) stays, empty, once all its
      backups are deleted (the garbage collection removes it)
- [x] The directory of a backup killed during its run (no manifest) is neither listed nor
      deleted, and keeps its partial indexes (the garbage collection removes it)
- [x] Keep the original error when snapshot deletion also fails (the deletion error
      replaced it). Fixed: the read error is reported; the failed deletion is still
      logged ("FAILED to delete snapshot ..., remove it by hand")
- [x] Clean error messages in `restore`/`verify`; remove the partial output file of a
      failed `restore`. Fixed: one line instead of a traceback (damaged or missing chunk
      named, unreadable index, output not writable); the partial file is removed, even
      on Ctrl+C; `verify` says "index unreadable" for a disk image ("catalog" for a
      container backed up file by file); an undecodable zstd chunk counts as damaged

## Reliability (I/O errors)

- [x] Quarantine corrupted chunks: `verify` renames them to `.bad` (in `.chunks/bad`), and a
      backup rewrites an existing chunk that is empty or has an invalid header
- [ ] Per-disk timeout and stall detection: kill the read, delete the snapshot and stop the
      batch (a `hard` NFS mount can otherwise hang forever)
- [ ] Stop the whole batch on the first destination error (`ENOSPC`, `EIO`, `ESTALE`)
      instead of snapshotting the remaining guests
- [ ] Bounded retries for transient errors (SSH, Proxmox API)

### Step 1: choose the chunk size

- [ ] Set the chunk size per target, with an optional per-guest override
- [ ] Validate the value (power of two, e.g. 64 KiB to 64 MiB) and record it in the manifest
- [ ] Warn when a guest is backed up with a different size than its previous backup
      (deduplication with older backups is lost)
- [ ] Document the trade-off: smaller chunks deduplicate better but create more files and
      a larger index; larger chunks are faster on slow or high-latency destinations

### Step 2: convert existing data to the new chunk size

- [ ] `antigrafa rechunk` command: rebuild the stream from an existing index, cut it at the
      new size, write the new chunks and a new index
- [ ] Atomic swap: keep the old index until the new one is written and verified
- [ ] Scope: one backup, one guest or a whole target; resumable after interruption
- [ ] Throttled like a backup (uses the destination `WriteController`)
- [x] Let garbage collection remove the old chunks once no index references them
      (`antigrafa gc` does it, see below)

## Backup speed

Today every backup reads each disk in full on the source host. With `remote_hash`, only
changed chunks cross the network, but the whole snapshot is still read and hashed. Before
picking an item, measure a real run (phase timings and per-disk rate in the report, `-v`):
the bottleneck can be the read on the node, the network or the destination.

### Step 1: cheap wins (no repository format change)

- [ ] All-zero chunks detected on the source host: send a short record instead of the
      data (first backups and thin disks: unallocated space no longer crosses SSH, and is
      no longer hashed and compressed at the destination)
- [ ] Read the disks of one guest in parallel, with a limit (disks are read one after the
      other today)
- [ ] Hash in parallel in the script on the source host (`hashlib` releases the GIL): the
      single-threaded hash at low priority can cap the rate on a busy node
- [ ] Containers: read their files without filling the node's page cache (`tar` reads
      them buffered; disks are already read with `O_DIRECT`)
- [ ] Revisit the default `max_parallel_per_host = 1` (one guest at a time per node), now
      that the iowait throttle protects the guests

### Step 2: native incrementals (read only the changed blocks)

- [x] Keep the last Antigrafa snapshot on the source as the base of the next backup
      (`incremental`, ZFS volumes; costs space on the source storage)
- [ ] Ceph RBD: `rbd diff --from-snap` gives the changed extents directly
- [x] ZFS zvol: changed blocks from `zfs send -i` (read by `zstream dump -v`)
- [x] A read of the changed blocks of a zvol that collapses starts again on a new
      connection from the chunk it stopped at (`stream_min_mib_s`), like a full read
- [x] LVM-thin: changed blocks from `thin_delta` (only the pool's metadata is read). Two
      backups take turns on a pool; a snapshot is kept only while the pool is under 80%
      full, data and metadata. Tested on a real thin pool (Debian 12 and 13 tools)
- [ ] LVM-thin incremental reads: measure on a real Proxmox node
- [x] Fall back to a full read when the base snapshot is missing or does not match the
      previous backup
- [x] A command to remove the bases of a guest, before a Proxmox rollback to an older
      snapshot (refused while a base exists): `antigrafa snapshots --guest <id> --delete`.
      `antigrafa snapshots` lists every Antigrafa snapshot on the nodes,
      and `--leftovers --delete` removes those no backup uses. A backup in "qemu" mode now
      removes the bases another mode left
- [x] `antigrafa snapshots`: Ceph RBD too, and what is left in Proxmox's own snapshot lists
- [ ] `antigrafa snapshots`: try the deletion on a real ZFS and a real Ceph RBD
- [x] The snapshots have the id of their server in their name (`antigrafa_<id>_<date>`, the
      first 12 digits of its UUID: Proxmox allows 40 characters). A server only deletes its
      own; before, two servers on one guest deleted each other's bases
- [x] Every snapshot of a server removed before it is retired: `antigrafa snapshots --all
      --delete`, checked at the end
- [x] Web interface: a Snapshots page, to list them, delete those ticked, or all of this server's

## Containers file by file

A container on ZFS was backed up as one `tar` stream cut in fixed chunks: a file that
grows shifts everything after it, and the node reads the whole container every time. With
`container_format = "files"`, each file is cut on its own and the node reads only the
files that changed.

- [x] Step 1: format and restore. A catalog of the entries (chunked, dynamic index
      `.didx`); small files in packs, large ones in 4 MiB chunks aligned to the file;
      restore rebuilds a tar (pax, xattrs, ACLs, sparse files, hard links) for the same
      `tar -x`
- [x] Step 2: the script on the node walks the snapshot (`lstat`, one file system) and
      opens only the files whose inode, size, mtime or ctime changed
- [x] Step 3: `container_format` option; `list`, `verify`, `restore` (`--path` for one file
      or directory) and `restore-guest` read both formats; full read every
      `container_full_read_days` (30) or on demand. Checked on a real Proxmox node: a
      container of about 50,000 entries read whole the first time, 1 file the next one;
      restored to a new container, identical file by file
- [ ] Step 4: the changed paths from `zfs diff` (no walk of the whole tree, useful beyond a
      few hundred thousand files)
  - [ ] Keep the last snapshot of the dataset as the base of the next backup, as
        `incremental` does for zvols (costs space on the source pool)
  - [ ] `zfs diff -FH base@ new@`: read and send only the paths it lists; copy every other
        entry from the previous catalog
  - [ ] Renamed files recognized by their inode: nothing read again
  - [ ] Back to the full walk at the slightest anomaly: base missing or not the one of
        the previous backup, `zfs diff` error, unexpected line; the reason in the log
  - [ ] Tests: the real `zfs diff` output parsed (renames, deletions, odd names); check
        on a real node that the catalog equals the one from a full walk
- [x] A new connection when the read collapses (`stream_min_mib_s`): the script started
      again after the last path received whole; unchanged files count as received, so a
      scan that sends little is not taken for a collapsed one
- [x] "files" format by default (`container_format = "tar"` to keep the archive); the
      first backup after "tar" ones reads every file once
- [ ] Web interface: restore one file or directory of a container

## Parallel backups

Several backups at once, whoever starts them (the scheduler, the web page, the command
line), within limits shared by every run of the machine.

- [x] Step 1: run slots instead of one run lock: `[tuning] max_parallel_jobs` (1 by
      default, up to 32) backups and restores at once; the next waits for a free slot.
      A deletion, a prune or a garbage collection takes every slot at once or none: it
      waits until nothing runs (`delete`, `prune` and `gc` wait instead of refusing), and
      backups keep starting meanwhile. `max_parallel_per_host` counts the guests read on a
      node by every backup together; `max_parallel_guests` stays per backup. A guest that
      another backup is busy with goes to the end of the line: the job backs up its other
      guests first. The scheduler starts its jobs in parallel (a prune or gc job does not
      count in the limit)
- [x] Step 2: web interface: several runs at once (backups, restores), each followed and
      cancelled on its own; a deletion, a prune or a gc started from the page waits
      until nothing runs (shown as waiting, with what it waits for, cancellable) instead
      of being refused; so does a backup or a restore when no run slot is free. Each run's
      log has its own lines only, on the page and in the scheduler (they were mixed when
      two jobs ran at once). A deletion from the page that frees the space now waits for
      every backup too (it took only one slot). Two backups of a guest in the same second
      get two names (the second one second later) instead of failing. The runs that wait
      in a process (the page, the scheduler) start in the order they were started, as
      soon as a slot is freed (a newer run no longer overtakes an older one); a job
      already running or waiting cannot be run again from the page
- [x] Step 3: queue management. One queue shared by every process (`queue.json` in the
      scheduler's directory): the scheduler's jobs, the runs of the web page and the
      commands that wait, first come first started. Only the first one tries, so a
      deletion, a prune or a gc that waits keeps the backups queued after it from starting:
      it runs as soon as the backups in progress end, then the backups go on. The Jobs and
      Restore pages list the queue (what, started by, waiting since); each run can be moved
      up or down, or cancelled before it starts, wherever it was started (a command stops
      with a message; a scheduled job is recorded as cancelled and counts as started). The
      entry of a process that died leaves the queue by itself
- [x] One write controller per target shared by the backups of a process: the parallel
      writes and the compression level of a target adapt to every backup that writes to
      it (two backups to the same NFS share slowed down together, each thinking it had
      the share to itself); each backup still reports what it wrote itself. Backups in
      two processes (a command beside the scheduler) still adapt on their own
- [x] `restore-guest` (command line and web page) waits for a backup of the guest it
      replaces (its log says so; it can be cancelled meanwhile), and a backup of that
      guest waits for the restore
- [ ] Measure on a real cluster: two jobs at once on different nodes, then on one node
      with `max_parallel_per_host = 1`

## Source load: measure what the guests feel

Today the read throttle (`SourceThrottle`) follows one number: the node's iowait (`wait`
from `/nodes/<node>/status`, the "IO delay" graph in Proxmox). It has blind spots:

- Diluted on large nodes: on 64 cores, a VM fully stalled on its disk adds about 1.5%
  iowait, far below `host_iowait_high` (10%), so the reads never slow down
- One number for every disk: reading a quiet pool is slowed down when another pool is
  busy, and the other way around
- Ceph RBD and network storage: the load is on the storage servers, the node's iowait
  sees only part of it
- `ionice -c 2 -n 7` only works with the BFQ scheduler; with `none` or `mq-deadline`
  (default for NVMe and SSD) the low priority has no effect

Replace or complement the iowait with:

- [ ] **I/O pressure (PSI)** of the node (`/proc/pressure/io`, read over SSH): the share
      of time tasks are stalled on I/O, not diluted by the number of cores. First step:
      small change, available on every recent Proxmox kernel
- [ ] **Latency of the disk being read** (`await` from `/proc/diskstats`, for the
      device or pool behind the snapshot): slow down only when the disks shared with the
      guests suffer
- [ ] **Wait of the guests' `kvm` processes** (delay accounting, `delayacct_blkio_ticks`):
      measures directly whether the VMs wait on their disks, the real "zero impact" test
- [ ] Report which signal triggered each slowdown in the log and the web page
- [ ] Check the I/O scheduler of the disks read; warn when `ionice` has no effect

## Diagnostics: show where a slow backup waits

A backup can be slow while the node, the Antigrafa machine and the destination are all
idle. Seen on 2026-11-26: a VM read at ~430 KiB/s because ~18% of the packets from its
node arrived out of order (`rcv_ooopack` in `ss -ti`), so TCP kept slowing down. Finding
it took `ps`, `zpool iostat`, `iostat` and `ss` on three machines.

- [ ] Per disk, time spent in each stage: waiting for data from the node, checking the
      destination (`store.has`), waiting for a write slot, writing; in the report and
      on the web page, with the stage that limits the rate
- [ ] Network rate and health of each SSH stream (from `ss -ti` on the Antigrafa
      machine): received rate, RTT compared to its minimum, out-of-order and duplicate
      packets
- [ ] Warning when the network looks like the cause: low rate while the node and the
      destination are idle, high out-of-order or retransmission rate (e.g. a bond in
      `balance-rr`, a LACP mismatch, a faulty port)
- [ ] `antigrafa diagnose <node>`: measure the raw rates (disk read on the node, network
      to the Antigrafa machine, write to the target) to compare with a backup

## Replication between two servers

A second Antigrafa server, on another site, keeps a copy of the backups of the first one.
Chunks are named by their content, so only those the second server lacks are sent.

Choices:

- **The second server pulls.** The first one has no access to it: if it is compromised,
  it cannot delete the copies.
- **Over SSH, with a key limited to one command** (`command=` in `authorized_keys`). That
  command only serves reads: no shell, no write to the backups. No new port to open.
- **Each server has its own retention.** A backup deleted on the first server stays on the
  second one until the second one's own rules delete it.
- **A folder of its own for the copies**, in a target of the second server, marked as the
  replica of the first (its machine id). The second server's own backups stay apart: no
  name can collide, but the two folders share no chunk.

Steps:

- [ ] Step 1: serve. A command on the first server lists its finished backups and sends
      the manifest, the indexes and the chunks asked for. Meanwhile a deletion, a prune or
      a garbage collection waits, as it does for a backup, but backups keep running
- [ ] Step 2: copy. `antigrafa replicate [--dry-run]` on the second server, for every
      backup or only some sources and guests. Per backup: the missing chunks, then the
      indexes, the manifest last, so that a copy cut short never passes for a backup. Each
      chunk is checked against its name before it is written. Started again, it only sends
      what is still missing
- [ ] Step 3: configuration and schedule. A section for the server to copy from (address,
      key, target, sources and guests) and a `replicate` job type, with a bandwidth limit
- [ ] Step 4: the copies are backups like any other on the second server: `list`,
      `verify`, `restore` and `restore-guest`, with their own `prune`, `gc` and retention
      lock. A backup the second server's rules deleted is not copied again
- [ ] Step 5: web interface: follow and cancel a replication, the last copy of each guest,
      and a warning when the copies are late
- [ ] Step 6: test between two real servers: connection cut during a copy, a garbage
      collection asked on the first server meanwhile, then a guest restored from the
      second server with the first one off

To decide: whether the first copy can be made from a disk carried to the second site, when
the link is too slow for it.

## Features

- [x] Chunks hashed on the source host (`remote_hash`): only changed chunks cross the network
- [x] Storage snapshots (`snapshot_mode = "storage"`): guests with a disk on a storage
      without snapshots (flagged `backup=0`) can be backed up
- [x] VMs backed up by QEMU (`snapshot_mode = "qemu"`, image fleecing): no storage
      snapshot, no downtime, any storage (iSCSI, LVM thick, raw and qcow2 files)
- [ ] `"qemu"` mode: keep a QEMU dirty bitmap between backups and read only the
      changed blocks (as PBS does, while the VM is not restarted)
- [ ] `"qemu"` mode: stop the backup when `fleecing_dir` runs low on space, before the
      VM's writes fail
- [ ] `"qemu"` mode: containers on storages without snapshots (copy, then a short
      suspend, like vzdump's `suspend` mode)
- [x] `snapshot_mode` per guest (`[source.<name>.guests.<id>]`), and `"auto"`: the best
      way for each guest (Proxmox snapshot, storage snapshot, then QEMU)
- [x] Every mode: the guest locked in Proxmox during its backup (`lock: backup`, like
      vzdump), so that a disk cannot be moved, rolled back or deleted meanwhile
- [x] Repair: `verify` puts a damaged chunk in quarantine and the next backup sends it
      again, even when it did not change on the source (`remote_hash`, incremental reads,
      containers file by file). The small files of a container go into a new chunk: the
      older backups that use the damaged one stay damaged
- [x] Retention (prune) and garbage collection of orphaned chunks (`prune` and `gc` jobs)
- [ ] Content-defined chunking (CDC) for container tar archives (or the "files" format
      below: each file cut on its own, so a change shifts nothing outside it)
- [x] Containers on ZFS backed up file by file (`container_format = "files"`), see
      [Containers file by file](#containers-file-by-file)
- [ ] qcow2 (through `qemu-nbd` on the snapshot)
- [ ] Automatic abort when the snapshot grows too large on the source storage
- [x] Web interface (HTTPS, login): start, follow and cancel backups
- [x] Web interface: list the backups and restore a guest (new, replace, or disks only)
- [x] Recurring backups: `[job.<name>]` sections (cron, every, at), the `scheduler`
      service, `job list` / `job run`, one run at a time with the web interface
- [x] Web interface: the jobs (next run, last result, scheduler state) and "run now"
- [ ] Web interface: limit login attempts, keep the run history across restarts, edit
      the jobs from the page
- [ ] Notifications (a job that fails), client-side encryption
- [x] Direct restore to Proxmox (`restore-guest`): VM disks to ZFS, LVM-thin, LVM and
      directory storages, containers to ZFS
- [ ] Restore: containers to LVM, LVM-thin and directory storages (file system created,
      then extracted), VM disks to Ceph RBD
- [ ] Restore checked against a real Proxmox VE (optional test, like `test_zfs_live.py`)
- [ ] Replication between two Antigrafa servers, see
      [Replication between two servers](#replication-between-two-servers)

## Validation

- [x] Test against a real Proxmox cluster (ZFS)
- [ ] Test against a real Proxmox cluster (Ceph RBD, LVM-thin)
- [ ] Confirm the minimum API token permissions
