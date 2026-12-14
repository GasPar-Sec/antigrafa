"""The names of the snapshots Antigrafa makes: whose they are, and when they were taken.

``antigrafa_<id>_<date>``: ``<id>`` is the start of the UUID of the server that made it
(its ``machine-id``, see ``operations.machine_id``). Several servers can back up the same
guests: each one only ever deletes the snapshots with its own id. Proxmox allows 40
characters in a snapshot name, too few for a whole UUID: its first 12 hexadecimal digits
are all random (48 bits), and the name takes 38.

Older versions wrote ``antigrafa_<date>``, which does not tell whose the snapshot is.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone

SNAP_PREFIX = "antigrafa_"  # of every server
ID_LENGTH = 12
TIME_FORMAT = "%Y%m%dT%H%M%S"
_REST = rf"(?:([0-9a-f]{{{ID_LENGTH}}})_)?(\d{{8}}T\d{{6}})"
_NAME = re.compile(re.escape(SNAP_PREFIX) + _REST)


def server_id(machine_id: str) -> str:
    """What the snapshots of this server have in their names."""
    return uuid.UUID(machine_id).hex[:ID_LENGTH]


def own_prefix(machine_id: str | None) -> str:
    """How the names of this server's snapshots start. None: a repository nobody claimed
    (tests); a backup always claims its target first."""
    return f"{SNAP_PREFIX}{server_id(machine_id)}_" if machine_id else SNAP_PREFIX


def parse(name: str) -> tuple[str, datetime] | None:
    """(server id, time taken) of a snapshot of Antigrafa, the id "" in an older name; None:
    not a name Antigrafa writes."""
    m = _NAME.fullmatch(name)
    if m is None:
        return None
    try:
        return m.group(1) or "", datetime.strptime(m.group(2), TIME_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:  # digits that are no date
        return None
