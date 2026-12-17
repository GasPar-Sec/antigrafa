# Antigrafa

[![Version](https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2FGasPar-Sec%2Fantigrafa%2Fmain%2Fpyproject.toml&query=%24.project.version&label=version&prefix=v)](pyproject.toml)
[![License](https://img.shields.io/github/license/GasPar-Sec/antigrafa)](LICENSE)

Antigrafa backs up the virtual machines (VMs) and containers of a cluster.
It runs on its own Linux machine, not on the servers it backs up.
It copies the disks slowly enough that **the VMs never slow down**.

| Platform | Status |
|---|---|
| [Proxmox VE](src/antigrafa/platforms/proxmox/README.md) | supported |
| Incus | planned, see the [roadmap](ROADMAP.md#incus-platform) |
| VMware, Hyper-V | planned |

## Contents

- [Words to know](#words-to-know)
- [Installation](#installation)
- [Configuration](#configuration)
- [Usage](#usage)
- [Development](#development)

## Words to know

| Word | Meaning |
|---|---|
| Guest | a VM or a container |
| Source | the cluster to back up |
| Target | where backups are stored: a local folder or an NFS share |
| Snapshot | a frozen copy of a disk, so it can be read while the guest keeps running |
| Job | a task that runs by itself on a schedule: a backup, a prune or a gc |
| Retention | the rules that say which backups to keep (`keep_daily`...) |
| Prune | deletes the backups the retention no longer keeps |
| Garbage collection (gc) | frees the disk space of deleted backups |

## Installation

You need a Linux machine with systemd and Python 3.11 or newer.

1. Copy this repository to the machine, then run:

   ```sh
   sudo deploy/install.sh
   ```

   It installs Antigrafa, an SSH key and the file `/etc/antigrafa/antigrafa.toml`.
2. Prepare the cluster: follow the guide of your platform ([Proxmox VE](src/antigrafa/platforms/proxmox/README.md)).
3. Edit the configuration (see [Configuration](#configuration)).
4. Create a user for the web page: `antigrafa web adduser admin`.
5. Start the services:

   ```sh
   sudo systemctl start antigrafa-scheduler antigrafa-web
   ```

6. Check: `antigrafa guests` lists the VMs, `antigrafa job list` lists the jobs.

To upgrade, run `install.sh` again: the configuration and the backups are kept.

## Configuration

Edit `/etc/antigrafa/antigrafa.toml`. Every option is explained in the file itself
(a copy of [antigrafa.example.toml](antigrafa.example.toml)).

| Section | What it sets |
|---|---|
| `[source.<name>]` | the cluster to back up |
| `[target.<name>]` | where to store the backups |
| `[web]` | the web page (port 8443 by default) |
| `[job.<name>]` | backups, prunes and gc that run on a schedule, and what to keep |

### Chunk size

Disks are cut into pieces ("chunks"), and a chunk already in the target is not stored again.
4 MiB, the default, suits most setups.

| | Smaller chunks | Larger chunks |
|---|---|---|
| Space used | less: a small change stores a small chunk | more: a small change stores a large chunk |
| Files in the target | more: `verify` and `gc` take longer | fewer |
| Index of each backup | larger, also sent to the node and held in memory | smaller |
| Slow or distant target (NFS over a WAN) | slower: each file costs a round trip | faster |

For 1 TiB of disk:

| Chunk size | Chunks | Index |
|---|---|---|
| 64 KiB | 16.8 million | 512 MiB |
| 1 MiB | 1 million | 32 MiB |
| 4 MiB | 262 144 | 8 MiB |
| 64 MiB | 16 384 | 512 KiB |

Where to set it, the first one found is used:

1. `chunk_size = "1MiB"` in `[source.<name>.guests.<id>]`: one guest, in every target;
2. `chunk_size = "1MiB"` in `[target.<name>]`: every backup written there;
3. `chunk_size_mib = 4` in `[tuning]`: the rest.

**Changing it costs a full backup**: the next backup of each guest sends its whole disks and
shares nothing with the older ones, which stay readable. The log warns about it. For a
container stored file by file, only the files read again are concerned.

## Usage

**Web page**: open `https://<machine>:8443/`.

| Tab | What you do there |
|---|---|
| Jobs | start a backup, run a job now, follow what is running |
| Restore | put a guest back on the cluster |
| Manage | protect or delete backups, apply the retention, free the space |

**Command line**: `antigrafa <command> --help` shows every option.

```sh
antigrafa guests                           # list the VMs and containers
antigrafa backup --all --target nas        # back up everything now
antigrafa list --target nas                # list the backups
antigrafa verify --target nas              # check the backups can be read
antigrafa restore-guest --target nas <backup>   # restore (<backup>: name or UUID from 'list')
antigrafa delete --target nas <backup>     # delete a backup (asks first)
antigrafa prune --dry-run                  # what the retention would delete, and why
antigrafa gc --dry-run                     # how much space a gc would free
antigrafa snapshots                        # snapshots Antigrafa keeps on the nodes
```

`delete`, `prune`, `gc` and `snapshots --delete` accept `--dry-run`: they show what they would do, and change nothing.
Before the command, `-v` shows more details and `-q` only warnings and errors (`antigrafa -v backup ...`).

**Good to know**

- Deleting a backup does not free disk space by itself: backups share pieces of data.
  The space comes back after a gc, or at once with `delete --gc`.
- The home page shows the deduplication of each target: the total size of its backups, divided by
  the space they take on disk (compression included). 10× means 10 TiB of backups stored in 1 TiB.
  It is measured once a day; the Reload button measures it now.
- In the web interface, click the header of a column to sort a table. Click again to reverse the
  order, and a third time to get the first order back.
- `verify` moves a damaged chunk to a quarantine folder (`.chunks/bad` in the target). The next
  backup of the guest stores it again if the guest still has that data, which also repairs the older
  backups that use it, except for small files of a container. Run `verify` again after it.
- To speed up the next backup, Antigrafa keeps the last snapshot of each ZFS or LVM-thin disk
  on its node. Proxmox does not show it, and it grows with time. After you stop backing up a
  guest, remove it with `antigrafa snapshots --guest <id> --delete`, or on the Snapshots page.
- Several Antigrafa servers can back up the same guests: each snapshot has the id of its server
  in its name, and a server only deletes its own. If you clone a server, delete the file
  `machine-id` (in `[scheduler] data_dir`) on the clone before its first backup.
- Before you retire a server, stop its scheduler, then run `antigrafa snapshots --all --delete`.
  It deletes every snapshot of this server on every source, and checks that none is left.
- Logs: `/var/log/antigrafa/antigrafa.log`, or `journalctl -u antigrafa-scheduler`.

## Development

Antigrafa is developed in a private GitLab.
This GitHub repository is updated only when a stable version is ready,
so issues and changes may take a while to appear here.

```sh
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
```

| Topic | Where |
|---|---|
| Add a platform | [platforms/README.md](src/antigrafa/platforms/README.md) |
| Code analysis | [tools/sonarqube/README.md](tools/sonarqube/README.md) |
| Known limits and plans | [ROADMAP.md](ROADMAP.md) |
