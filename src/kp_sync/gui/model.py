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
        password: Whether the profile's password is cached in the
            kernel keyring (None: unknown); the password itself is
            never read.
    """

    status: dict[str, Any]
    daemon: bool
    error: str | None = None
    password: bool | None = None


def read_snapshot(
    config: Config,
    run_directory: str | Path,
    *,
    client=None,
    credentials=None,
) -> Snapshot:
    """Read the status as ``kp-sync status --json`` does.

    Args:
        config: The profile's configuration.
        run_directory: The profile's runtime directory.
        client: The daemon client to ask (tests pass one); by default
            a ``Client`` for ``run_directory``. It is never allowed to
            start a daemon.
        credentials: The ``CredentialProvider`` to ask whether a
            password is cached (tests pass one with a fake keyring).

    Returns:
        The daemon's answer when it runs, else the cached status.
    """
    from dataclasses import replace

    snapshot = _read_status(config, Path(run_directory), client)
    return replace(snapshot, password=_password_cached(config, credentials))


def _password_cached(config: Config, credentials) -> bool | None:
    from kp_sync.credentials import CredentialError, CredentialProvider

    try:
        return (credentials or CredentialProvider(config)).is_cached()
    except (CredentialError, OSError, ImportError):
        return None


def _read_status(config: Config, directory: Path, client) -> Snapshot:
    from kp_sync.daemon.client import Client, ClientError, DaemonUnavailable
    from kp_sync.daemon.protocol import ProtocolError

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


LEASE_TEXT = {
    "app": "application",
    "drive": "drive",
    "session": "session",
    "client": "client",
    "access": "kp-access",
    "pending": "pending decision",
}


def describe_event(
    previous: dict[str, Any] | None, event: dict[str, Any]
) -> list[str]:
    """Activity lines for an event, given the last one of its kind.

    The first event of a kind is the current state, not a change: it
    gives no line. Lines name leases by kind and name; events carry no
    database content.

    Args:
        previous: The last event of the same kind, or None.
        event: The event (``event`` is ``sync``, ``leases`` or
            ``decisions``).
    """
    kind = event.get("event")
    if previous is None:
        return []
    lines = []
    if kind == "sync":
        if event.get("syncing") and not previous.get("syncing"):
            lines.append("Synchronization started")
        last = event.get("last") or {}
        if last and last != previous.get("last"):
            note = " (dry run)" if last.get("dry_run") else ""
            if last.get("failed"):
                lines.append(f"Synchronization failed{note}")
            else:
                action = last.get("action") or "finished"
                lines.append(f"Synchronization finished: {action}{note}")
    elif kind == "leases":

        def names(item):
            return {
                (lease.get("name"), lease.get("kind"))
                for lease in (item.get("leases") or ())
                if isinstance(lease, dict)
            }

        def text(name, lease_kind, what):
            shown = str(name).removeprefix(f"{lease_kind}:")
            return f"{LEASE_TEXT.get(lease_kind, lease_kind)} {shown} {what}"

        before, after = names(previous), names(event)
        for name, lease_kind in sorted(after - before, key=str):
            lines.append(text(name, lease_kind, "started"))
        for name, lease_kind in sorted(before - after, key=str):
            lines.append(text(name, lease_kind, "ended"))
    elif kind == "decisions":
        count = event.get("count")
        if count != previous.get("count"):
            if count is None:
                lines.append("The pending decisions cannot be read")
            elif count == 0:
                lines.append("No decision is waiting")
            elif count == 1:
                lines.append("1 decision is waiting")
            else:
                lines.append(f"{count} decisions are waiting")
    return lines


def guide_url() -> str | None:
    """The "Setting up another machine" guide, from the package's
    ``Source`` URL (``None`` when the metadata has none)."""
    from importlib import metadata

    try:
        urls = metadata.metadata("kp-sync").get_all("Project-URL") or []
    except metadata.PackageNotFoundError:
        return None
    for entry in urls:
        label, _, url = entry.partition(",")
        if label.strip() == "Source" and url.strip().startswith("https://"):
            return (
                url.strip().rstrip("/")
                + "/blob/main/examples/README.md#setting-up-another-machine"
            )
    return None


def another_machine_text(profile: str | None, url: str | None) -> str:
    """The steps, as text to read and copy; it runs nothing."""
    host = "HOST"
    lines = [
        "On the other machine, with its owner's approval there; nothing "
        "here moves or overwrites a database:",
        "",
        "1. Install kp-sync from PyPI with the release's own tool (the "
        'guide\'s "Updating a machine from PyPI"), with the gui extra '
        "for this window.",
        f"2. See the plan: kp-sync setup {host} --dry-run",
        "   (--drive MOUNT=NAME for each plugged key drive, --alias kps)",
        f"3. Apply it: kp-sync setup {host}",
        "   It writes the profile from your answers, installs the "
        "daemon and syncs, stopping at the first step that fails.",
        "4. Install udevmon 0.9.0 or later yourself and start it, then "
        f"check everything: kp-sync --profile {host} doctor",
        "",
        "The other machine joins through the cloud and the key drives; "
        "this machine needs no change.",
    ]
    if profile:
        lines += [
            "",
            f"Profiles are named after their host; this one is {profile}.",
        ]
    if url:
        lines += ["", f"The full guide: {url}"]
    return "\n".join(lines)
