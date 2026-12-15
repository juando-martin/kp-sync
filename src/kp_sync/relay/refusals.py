# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Addresses a relay refused recently (PLAN 40).

The relay program on the intermediary reports a client outside
``allowed_hosts`` (at most once a minute per address); the laptop keeps
the last few per relay in the profile's runtime directory, so the
Relays page can list them and offer to allow one. Runtime only: gone at
logout, like the journal lines that also record them.
"""

from __future__ import annotations

import ipaddress
import json
import os
import stat
import time
from datetime import datetime, timezone
from pathlib import Path

from kp_sync.paths import atomic_write, ensure_private_directory

#: Addresses kept per relay, newest first.
KEEP = 20
#: Seconds a refusal stays listed.
MAX_AGE = 7 * 24 * 3600


def _path(run_dir, relay: str) -> Path:
    return Path(run_dir) / "relay" / f"refusals-{relay}.json"


def _address(peer) -> str | None:
    """The peer as a plain IP address, or None if it is not one."""
    try:
        return str(ipaddress.ip_address(str(peer)))
    except ValueError:
        return None


def _load(path: Path) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", encoding="utf-8") as source:
            metadata = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.getuid()
                or stat.S_IMODE(metadata.st_mode) & 0o077
            ):
                return {}
            data = json.load(source)
    except (OSError, UnicodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _valid(entries: dict, now: float) -> dict:
    kept = {}
    for peer, entry in entries.items():
        if (
            _address(peer) == peer
            and isinstance(entry, dict)
            and isinstance(entry.get("last"), (int, float))
            and isinstance(entry.get("count"), int)
            and now - entry["last"] < MAX_AGE
        ):
            kept[peer] = {"last": entry["last"], "count": entry["count"]}
    return kept


def record(run_dir, relay: str, peer, *, now=None) -> None:
    """Remember that ``relay`` refused ``peer`` (an IP address)."""
    address = _address(peer)
    if address is None:
        return
    now = time.time() if now is None else now
    path = _path(run_dir, relay)
    ensure_private_directory(path.parent)
    entries = _valid(_load(path), now)
    entry = entries.get(address, {"count": 0})
    entries[address] = {"last": now, "count": entry["count"] + 1}
    newest = sorted(entries.items(), key=lambda item: -item[1]["last"])
    atomic_write(path, json.dumps(dict(newest[:KEEP]), sort_keys=True) + "\n")


def recent(run_dir, relay: str, *, now=None) -> list[dict]:
    """``relay``'s recent refusals, newest first: ``peer``, ``last``
    (ISO time, UTC) and ``count``."""
    now = time.time() if now is None else now
    entries = _valid(_load(_path(run_dir, relay)), now)
    return [
        {
            "peer": peer,
            "last": datetime.fromtimestamp(
                entry["last"], timezone.utc
            ).isoformat(timespec="seconds"),
            "count": entry["count"],
        }
        for peer, entry in sorted(
            entries.items(), key=lambda item: -item[1]["last"]
        )
    ]
