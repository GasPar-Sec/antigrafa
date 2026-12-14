# Antigrafa for Proxmox VE

Back to the [main README](../../../../README.md).

Antigrafa talks to Proxmox in two ways:

| Way | Used for | Port |
|---|---|---|
| API, with a token | list the guests, take snapshots | 8006 |
| SSH, as root | read the disks, restore | 22 |

The Antigrafa machine must reach every node on both ports.

## Installation

Install Antigrafa first ([main README](../../../../README.md#installation)).

**1. On one Proxmox node**, as root, create a user, an API token and its rights:

```sh
pveum user add antigrafa@pve
pveum user token add antigrafa@pve backup      # prints the secret ONCE: copy it now
pveum role add AntigrafaBackup --privs "VM.Audit VM.Snapshot Sys.Audit Datastore.Audit"
pveum acl modify / --roles AntigrafaBackup --tokens 'antigrafa@pve!backup'
```

The token can only read information and take snapshots. One node is enough: the cluster shares it.

**2. On the Antigrafa machine**, as root, save the token secret and the cluster's certificate:

```sh
install -m 0640 -o root -g antigrafa /dev/null /etc/antigrafa/token
nano /etc/antigrafa/token                       # paste the secret, save
scp root@<node>:/etc/pve/pve-root-ca.pem /etc/antigrafa/pve-root-ca.pem
```

**3. On every node**, add the Antigrafa public key to `/root/.ssh/authorized_keys`.
The key is in `/etc/antigrafa/id_ed25519.pub` on the Antigrafa machine.

Then test the connection to each node from the Antigrafa machine:

```sh
runuser -u antigrafa -- ssh -i /etc/antigrafa/id_ed25519 root@<node> true
```

No output and no error: it works.

Every guest is read on the node it runs on, whatever node `url` names. A node Antigrafa
cannot reach (its name does not resolve, no address in `[source.<name>.nodes.<node>]`,
or the key is missing) fails its guests before any snapshot, with the address it tried.

## Configuration

Fill in the `[source.cluster1]` section of `/etc/antigrafa/antigrafa.toml`
(explained in [antigrafa.example.toml](../../../../antigrafa.example.toml)):

| Option | What to put |
|---|---|
| `url` | `https://<any node>:8006` |
| `token_id` | `antigrafa@pve!backup` |
| `[source.cluster1.nodes.<node>]` | the SSH address of each node, if its name does not resolve |

Check: `antigrafa guests` lists the VMs and containers of the cluster.

## Usage

Put a backup back into Proxmox:

```sh
antigrafa restore-guest --target nas cluster1/vm/100/2026-11-17T22-30-00Z
```

By default, the guest goes back with its original id, on its original node and storage.
`antigrafa restore-guest --help` lists the options to change that.
