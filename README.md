# Antigrafa

[![Version](https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2FGasPar-Sec%2Fantigrafa%2Fmain%2Fpyproject.toml&query=%24.project.version&label=version&prefix=v)](pyproject.toml)
[![License](https://img.shields.io/github/license/GasPar-Sec/antigrafa)](LICENSE)

Antigrafa backs up the virtual machines (VMs) and containers of a cluster.
It runs on its own Linux machine, not on the servers it backs up.
It copies the disks slowly enough that **the VMs never slow down**.

| Platform | Status |
|---|---|
| [Proxmox VE](src/antigrafa/platforms/proxmox/README.md) | supported |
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

## Usage

**Web page**: open `https://<machine>:8443/`.

| Tab | What you do there |
|---|---|
| Backup | start a backup, run a job now, follow what is running |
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
```

`delete`, `prune` and `gc` accept `--dry-run`: they show what they would do, and change nothing.
Before the command, `-v` shows more details and `-q` only warnings and errors (`antigrafa -v backup ...`).

**Good to know**

- Deleting a backup does not free disk space by itself: backups share pieces of data.
  The space comes back after a gc, or at once with `delete --gc`.
- Logs: `/var/log/antigrafa/antigrafa.log`, or `journalctl -u antigrafa-scheduler`.

## Development

```sh
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
```

| Topic | Where |
|---|---|
| Add a platform | [platforms/README.md](src/antigrafa/platforms/README.md) |
| Code analysis | [tools/sonarqube/README.md](tools/sonarqube/README.md) |
| Known limits and plans | [ROADMAP.md](ROADMAP.md) |
