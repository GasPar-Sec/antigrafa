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
- [ ] `delete` warns that after deleting the latest backup of a guest "a container is read
      whole once": true for a ZFS `incremental` disk, not for a container in the "files"
      format (only the files changed since the older backup are read)
- [x] The directory of a guest (`<source>/<vm|ct>/<id>/`) stays, empty, once all its
      backups are deleted (the garbage collection removes it)
- [x] The directory of a backup killed during its run (no manifest) is neither listed nor
      deleted, and keeps its partial indexes (the garbage collection removes it)
- [ ] Keep the original error when snapshot deletion also fails (the deletion error
      replaces it today)
- [ ] Clean error messages in `restore`/`verify`; remove the partial output file of a
      failed `restore`

## Reliability (I/O errors)

- [ ] Quarantine corrupted chunks: `verify` renames them to `.bad`, and a backup rewrites
      an existing chunk that is empty or has an invalid header
- [ ] Per-disk timeout and stall detection: kill the read, delete the snapshot and stop the
      batch (a `hard` NFS mount can otherwise hang forever)
- [ ] Stop the whole batch on the first destination error (`ENOSPC`, `EIO`, `ESTALE`)
      instead of snapshotting the remaining guests
- [ ] Bounded retries for transient errors (SSH, Proxmox API)

## Configurable chunk size

The size is currently a single global setting (`chunk_size_mib`, 4 MiB). Each index
already records its own chunk size, so restoring works with mixed sizes. However, chunks
of different sizes never deduplicate against each other.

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
- [ ] LVM-thin: changed blocks from `thin_delta`
- [x] Fall back to a full read when the base snapshot is missing or does not match the
      previous backup
- [ ] A command to remove the bases of a guest, before a Proxmox rollback to an older
      snapshot (refused while a base exists)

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

## Deleting backups, retention and garbage collection

Nothing is ever deleted today: the target only grows. A backup deleted is its directory,
never a chunk: chunks are shared by every backup of the target, and only a garbage
collection, which reads every backup left, may tell that one is no longer used.

- [x] Step 1: `antigrafa delete` (backups named, or `--guest` with `--source` and
      `--before`; `--dry-run`, asks first unless `--yes`), under the run lock; the
      directory moved into `.trash` at once, so an interrupted deletion never leaves half
      a backup. `antigrafa protect` / `unprotect`: a protected backup is never deleted
- [x] A UUID for each backup, in its manifest, never the same as another backup of the
      target; an older backup without one gets it written when the web interface starts
      (until then, one derived from its name). `delete`, `protect`, `verify`, `restore`,
      `restore-guest` and the web restore take the name or the UUID
- [x] Step 2: retention per backup job (`keep_last`, `keep_days`, `keep_daily`,
      `keep_weekly`, `keep_monthly`, `keep_yearly`, the rules of Proxmox Backup Server),
      never the last backup of a guest nor a protected one; a `prune` job type in the
      scheduler, `antigrafa prune [--job] [--target] [--dry-run]` (shows what each rule
      keeps, asks before deleting). `prune_after` on a backup job was removed later: a
      backup job only backs up, a prune job deletes (a configuration that still has it is
      refused, with what replaced it)
- [x] One folder per Antigrafa machine in a target (its own chunks and backups), so that
      two machines never share or collect each other's chunks: `[instance] name` (default:
      the short host name), the folder marked with the machine's id (kept in the
      scheduler's directory) and refused to another machine; a target of the older layout
      moved into it by the first run that writes
- [x] Step 3: garbage collection under the run lock: mark the chunks of every backup left
      (the catalogs of the "files" format decoded), then remove the others; any index that
      cannot be read stops it before the first removal. Also the trash, the backups a
      stopped run left unfinished, the empty guest folders, the temporary files of
      interrupted writes. A `gc` job type, `antigrafa gc [--target] [--dry-run]`. No grace
      period: `antigrafa backup`, `restore` and `restore-guest` take the run lock (they
      wait their turn); `verify` does not
- [x] Step 4: web interface: a Backups page (every backup of a destination, protected or
      not, readable or not; protect, unprotect, delete after a confirmation that says
      what changes for the next backups; refused while anything runs); the retention of
      each backup job in the jobs table; the `prune` and `gc` jobs run now from the page,
      followed in the run panel of the Jobs page with their report and last result
- [x] Step 5: run the garbage collection now (command line and web): `antigrafa gc
      [--target] [--dry-run]` (since step 3); on the Backups page, for the destination
      shown, "Count what it would free" (a dry run) and "Run the garbage collection",
      without a gc job, under the run lock, followed and cancellable in the run panel of
      the Jobs page
- [x] Step 6: apply the retention now, after a preview (command line and web):
      `antigrafa prune [--job] [--target] [--dry-run]` (since step 2: the plan, then a
      confirmation); on the Backups page, for the destination shown, a preview per guest
      (each backup kept with why, each deleted), then "Apply the retention": under the
      run lock, planned again, it deletes only the backups of the preview (one due since
      then waits until the next time), followed in the run panel of the Jobs page
- [x] Step 7: free the space when deleting (`delete --gc`, a box on the web page, off by
      default): only the chunks of the deleted backups are candidates (read before they
      go), kept when any other backup still uses them (every backup left is read, as
      the garbage collection does; one that cannot be read: no chunk removed). On the
      web page it runs in the background, followed and cancellable like a backup
- [x] A progress bar for the garbage collection (and for the space freed by a
      deletion): the backups read, then the chunk folders swept (or the chunks of the
      deleted backups checked), announced from the start so the percentage spans both
      phases; on the terminal, in the run panel and on the home page, also for the gc
      jobs of the scheduler
- [x] Retention lock (compliance), per target: `retention_lock_days` (e.g. 180 for a
      rule "no backup deleted before 180 days"). A backup younger than that is never
      deleted, whatever asks: `delete`, `prune`, the web page, `unprotect` changes
      nothing. The lock is written in the target itself, not only in the configuration:
      it can be raised, never lowered nor removed, so editing `antigrafa.toml` does not
      lift it. The age comes from the backup time in its name, not from file dates.
      Shown by `list` (locked until …) and the web page; `delete --dry-run` and the
      retention preview say which backups the lock keeps. Limit to document: it binds
      Antigrafa, not someone with root on the storage; true immutability needs the
      storage (ZFS snapshot holds, an immutable NAS share, S3 Object Lock). Done: written
      in this machine's folder (`.retention-lock.json`, with its history) by the next run
      that writes; one that cannot be read deletes nothing and is never rewritten; a
      backup the rules would delete is kept "locked until ..." and still counts for them
- [x] The garbage collection report says how long each phase took ("Took 1m 05s on nas:
      N backup(s) read in 50s, M chunk folder(s) swept in 15s"), on the terminal, in the
      gc jobs' log and on the web page; the last one of each target is kept
      (`gc-last.json` in the scheduler's folder) and shown on the Manage page
- [x] Manage page: a Retention column says, for each backup, why the retention keeps it
      (with the date its `keep_days` rule ends) or that the next retention deletes it,
      and when the next retention runs (the next prune job)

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
- [ ] Step 3: queue management. A deletion, a prune or a gc that waits keeps new backups
      from starting: it runs as soon as the backups in progress end, then the backups go
      on (today backups keep starting meanwhile, so with jobs that overlap it may wait
      forever). The runs not started yet (the scheduler's queue, the runs waiting on the
      web page) are listed in their order, and that order can be changed from the page:
      move a run up or down, or cancel it before it starts
- [ ] One write controller per target shared by the backups of a process (today each
      backup adapts its writes and compression on its own: two backups to the same NFS
      target each think they have it to themselves)
- [ ] `restore-guest` waits for a backup of the guest it replaces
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
- [ ] Repair: `verify` removes a damaged chunk and the next backup sends it again (with
      `remote_hash`, a chunk unchanged on the source is never sent again, so a chunk
      damaged at the destination stays damaged until then)
- [x] Retention (prune) and garbage collection of orphaned chunks, see
      [Deleting backups](#deleting-backups-retention-and-garbage-collection)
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
- [ ] Replication between 2 antigrafa servers

## Validation

- [x] Test against a real Proxmox cluster (ZFS)
- [ ] Test against a real Proxmox cluster (Ceph RBD, LVM-thin)
- [ ] Confirm the minimum API token permissions
