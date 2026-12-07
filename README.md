# Antigrafa

[![Version](https://img.shields.io/badge/dynamic/toml?url=https%3A%2F%2Fraw.githubusercontent.com%2FGasPar-Sec%2Fantigrafa%2Fmain%2Fpyproject.toml&query=%24.project.version&label=version&prefix=v)](pyproject.toml)
[![License](https://img.shields.io/github/license/GasPar-Sec/antigrafa)](LICENSE)

Antigrafa backs up virtual machines (VMs) and containers. It runs on its own machine,
not on the servers it backs up. It first freezes the disks with a snapshot, then copies
them slowly enough that **the VMs never slow down**.

| Platform | Status |
|---|---|
| [Proxmox VE](src/antigrafa/platforms/proxmox/README.md) | supported |
| VMware, Hyper-V | planned |

## Installation

On Linux, with Python 3.11 or newer:

```sh
sudo deploy/install.sh
```

The script installs Antigrafa, creates an SSH key and a default configuration, then prints
the next steps. Follow~ them, then start the services:

```sh
sudo systemctl start antigrafa-scheduler antigrafa-web
```

## Configuration

Edit `/etc/antigrafa/antigrafa.toml`. Every option is explained in the file itself
(a copy of [antigrafa.example.toml](antigrafa.example.toml)).

| Section | What it sets |
|---|---|
| `[source.<name>]` | what to back up (a cluster) |
| `[target.<name>]` | where backups go (a folder, an NFS share) |
| `[job.<name>]` | backups that run on a schedule, what each keeps (`keep_daily`...), prunes, garbage collections |

## Usage

```sh
antigrafa guests                        # list the VMs and containers
antigrafa backup --all --target nas     # back up everything now
antigrafa list --target nas             # list the backups
antigrafa verify --target nas           # check the backups can be read
antigrafa restore-guest --target nas <backup>   # <backup>: its name or its UUID, shown by 'list'
antigrafa delete --target nas <backup>  # delete a backup (asks first; --dry-run to see)
antigrafa delete --guest 101 --before 2026-11-01   # older backups of a guest
antigrafa delete --gc <backup>          # and free their space at once
antigrafa protect <backup>              # never delete it (unprotect: allow it again)
antigrafa prune --dry-run               # what the retention of the jobs would delete, and why
antigrafa gc --dry-run                  # the space the garbage collection would free
antigrafa job list                      # scheduled backups, prunes and garbage collections
```

A deleted backup frees no space by itself: its chunks may be shared with other backups.
`antigrafa gc` (or a job with `type = "gc"`, or the Manage page) removes those no backup uses any more;
`delete --gc` (or "and free their space" on the Manage page) removes those of the backups it deletes
that no other backup uses.
Each Antigrafa machine has its own folder in a target, so two machines never share chunks.
`retention_lock_days` on a target (e.g. 180) keeps every backup younger than that, whatever asks;
written in the target, it can be raised, never lowered (`list` shows "locked until ...").

- `-v`: more details, `-q`: errors only, `--help`: all the options of a command.
- Web page: create a user with `antigrafa web adduser admin`, then open `https://<machine>:8443/`.
  Backup: start backups, run the jobs now (prune and gc too). Restore: restore a guest.
  Manage: protect, unprotect and delete backups (and free their space), apply the retention
  after a preview, free the space (garbage collection, or its count).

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
