# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""What the main window shows, without Qt.

Reads only cached, local state: the running daemon's ``status`` answer
(never starting a daemon), or the same cached status ``kp-sync status``
reads when no daemon runs. Nothing here contacts an endpoint, asks for
a password or writes a file, so the window can refresh it at any time.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kp_sync.config import Config

# Tray states, most urgent first (see ``tray_state``).
SYNCING = "syncing"
ERROR = "error"
DECISION = "decision"
UNSYNCED = "unsynced"
OFFLINE = "offline"
SYNCED = "synced"

STATE_TEXT = {
    SYNCING: "Synchronizing",
    ERROR: "The last synchronization failed",
    DECISION: "A decision is waiting",
    UNSYNCED: "This machine's copy has changes not synchronized yet",
    OFFLINE: "The cloud could not be reached",
    SYNCED: "Synchronized",
}


@dataclass(frozen=True)
class Snapshot:
    """One reading of the profile's state.

    Attributes:
        status: The ``status --json`` mapping, or ``{}`` when it could
            not be read.
        daemon: Whether the answer came from a running daemon.
        error: Why the status could not be read, if it could not.
    """

    status: dict[str, Any]
    daemon: bool
    error: str | None = None


def read_snapshot(
    config: Config, run_directory: str | Path, *, client=None
) -> Snapshot:
    """Read the status as ``kp-sync status --json`` does.

    Args:
        config: The profile's configuration.
        run_directory: The profile's runtime directory.
        client: The daemon client to ask (tests pass one); by default
            a ``Client`` for ``run_directory``. It is never allowed to
            start a daemon.

    Returns:
        The daemon's answer when it runs, else the cached status.
    """
    from kp_sync.daemon.client import Client, ClientError, DaemonUnavailable
    from kp_sync.daemon.protocol import ProtocolError

    directory = Path(run_directory)
    if (directory / "control.sock").exists():
        try:
            asked = client or Client(config, directory=directory)
            return Snapshot(asked.request("status", activate=False), True)
        except DaemonUnavailable:
            pass
        except (ClientError, ProtocolError, OSError, EOFError) as exc:
            return Snapshot({}, True, f"the daemon did not answer: {exc}")
    from kp_sync.engine import SyncEngine, SyncError
    from kp_sync.pending import PendingError
    from kp_sync.state import StateError
    from kp_sync.ui.none import NoneUI

    try:
        result = SyncEngine(
            config, (), run_directory=directory, ui=NoneUI()
        ).status()
    except (OSError, SyncError, StateError, PendingError, ValueError) as exc:
        return Snapshot({}, False, f"cannot read the cached status: {exc}")
    return Snapshot(result.to_dict(), False)


def tray_state(snapshot: Snapshot, sync: dict[str, Any] | None = None) -> str:
    """The tray's state, most urgent first.

    Args:
        snapshot: The latest status reading.
        sync: The latest ``sync`` event's fields, when subscribed; it
            is fresher than the snapshot about a running sync.

    Returns:
        One of ``SYNCING``, ``ERROR``, ``DECISION``, ``UNSYNCED``,
        ``OFFLINE`` or ``SYNCED``.
    """
    status = snapshot.status
    if (sync or {}).get("syncing") or status.get("syncing"):
        return SYNCING
    last = (sync or {}).get("last") or {}
    if snapshot.error or last.get("failed"):
        return ERROR
    summary = status.get("summary") or {}
    if summary.get("pending_decisions") or status.get("decisions"):
        return DECISION
    if summary.get("hub_unsynced"):
        return UNSYNCED
    missing = set(status.get("missing") or ())
    if missing & set(status.get("cloud") or {}):
        return OFFLINE
    return SYNCED


def copies(status: dict[str, Any]) -> list[dict[str, Any]]:
    """Persistent copies (not sessions), sorted by kind and name."""
    rows = [
        {**copy, "identity": identity}
        for identity, copy in (status.get("copies") or {}).items()
        if copy.get("kind") != "session"
    ]
    return sorted(
        rows, key=lambda row: (str(row.get("kind")), str(row.get("name")))
    )


def machines(status: dict[str, Any]) -> list[dict[str, Any]]:
    """Hubs recorded in the shared history: one row per machine."""
    return [row for row in copies(status) if row.get("kind") == "hub"]


def drives(status: dict[str, Any]) -> list[dict[str, Any]]:
    """Pendrives: those recorded in the history and attached ones.

    Each row has ``attached`` (the daemon holds a drive lease for it)
    besides the copy's fields; an attached drive with no record yet is
    listed with only its identity.
    """
    attached = {
        name
        for name, lease in (status.get("leases") or {}).items()
        if isinstance(lease, dict) and lease.get("kind") == "drive"
    }
    rows = []
    seen = set()
    for row in copies(status):
        if row.get("kind") != "drive":
            continue
        technical = row["identity"].removeprefix("drive:")
        seen.add(technical)
        rows.append({**row, "attached": _attached(technical, attached)})
    for name in sorted(attached):
        technical = name.removeprefix("drive:")
        if technical not in seen:
            rows.append(
                {
                    "identity": f"drive:{technical}",
                    "name": technical,
                    "kind": "drive",
                    "state": "not synchronized yet",
                    "attached": True,
                }
            )
    return rows


def _attached(technical: str, leases: set[str]) -> bool:
    return technical in leases or f"drive:{technical}" in leases


def decisions(status: dict[str, Any]) -> list[tuple[str, str]]:
    """Pending decisions as (key, reason), oldest key order kept."""
    return [
        (str(key), str((value or {}).get("reason", "")))
        for key, value in (status.get("decisions") or {}).items()
    ]
