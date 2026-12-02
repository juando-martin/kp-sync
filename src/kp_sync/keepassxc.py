# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Read passwords through KeePassXC's browser-integration protocol.

Pairing, its private state and the lookup's rules; the protocol itself
is in :mod:`kp_sync.keepassxc_client`.
"""

import base64
import contextlib
import errno
import json
import os
import stat
from pathlib import Path

from kp_sync.config import Config
from kp_sync.credentials import copy_slot
from kp_sync.host_identity import machine_slot
from kp_sync.lock import file_lock
from kp_sync.log import info
from kp_sync.paths import atomic_write, ensure_private_directory
from kp_sync.pending import _read_private_json


class ConnectorError(RuntimeError):
    """Raised for invalid protocol data without secret payloads."""


def association_directory(config: Config) -> Path:
    """Return the machine/profile-specific pairing directory."""
    root = Path(
        os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))
    )
    if not root.is_absolute():
        raise ConnectorError("XDG_STATE_HOME must be absolute")
    return (
        root
        / "kp-sync"
        / copy_slot(machine_slot(config))
        / (f"profile-{config.profile}" if config.profile else "default")
    )


def _private_directory(config: Config) -> Path:
    directory = association_directory(config)
    for path in (directory.parent.parent, directory.parent):
        ensure_private_directory(path)
    earlier = directory.parent.parent / copy_slot(config.host) / directory.name
    if not os.path.lexists(directory) and os.path.lexists(earlier):
        # Named by the host before PLAN 19: keep the pairing.
        ensure_private_directory(earlier)
        with contextlib.suppress(FileNotFoundError, FileExistsError):
            os.rename(earlier, directory)
    ensure_private_directory(directory)
    return directory


def disconnect(config: Config) -> None:
    """Delete local pairing without revoking remote authorization."""
    directory = _private_directory(config)
    with file_lock(directory / "association.lock", 0):
        path = directory / "association.json"
        if os.path.lexists(path):
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                metadata = os.fstat(fd)
                if (
                    not stat.S_ISREG(metadata.st_mode)
                    or metadata.st_uid != os.getuid()
                    or metadata.st_mode & 0o077
                ):
                    raise ConnectorError("unsafe pairing file")
            finally:
                os.close(fd)
            path.unlink()
            fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)


def retrieve(config: Config, warn) -> str | None:
    """Retrieve one entry in an interactive, unlocked credential step.

    Uses a fresh connection per operation. Only association metadata is
    persisted; no password is cached. Warnings omit secret payloads.
    """
    settings = config.credentials.get("keepassxc")
    if not settings:
        return None
    try:
        from nacl.exceptions import CryptoError

        from kp_sync.keepassxc_client import (
            Client,
            KeePassXCError,
            BrowserProtocolError,
        )
    except ImportError:
        warn("KeePassXC lookup unavailable: install the keepassxc extra.")
        return None
    client = None
    try:
        directory = _private_directory(config)
        with file_lock(directory / "association.lock", 0):
            client = Client(min(config.ui["dialog_timeout"], 60))
            client.connect()
            database = client.database_hash()
            state_path = directory / "association.json"
            if os.path.lexists(state_path):
                saved = _read_private_json(state_path)
                if (
                    not isinstance(saved, dict)
                    or saved.get("version") != 1
                    or not isinstance(saved.get("id"), str)
                    or not saved["id"]
                    or not isinstance(saved.get("key"), str)
                    or not isinstance(saved.get("database"), str)
                ):
                    raise ConnectorError("invalid pairing state")
                if database != saved["database"]:
                    warn(
                        "KeePassXC lookup skipped: select the paired "
                        "database, or disconnect to pair another."
                    )
                    return None
                identity = saved["id"]
                key = base64.b64decode(saved["key"], validate=True)
                if len(key) != 32:
                    raise ConnectorError("invalid pairing state")
                client.test_associate(identity, key)
            else:
                identity, key = client.associate()
                atomic_write(
                    state_path,
                    json.dumps(
                        {
                            "version": 1,
                            "database": database,
                            "id": identity,
                            "key": base64.b64encode(key).decode("ascii"),
                        }
                    ),
                )
            entries = client.get_logins(settings["url"], identity, key)
            if not entries:
                return None
            if any(
                not isinstance(entry, dict)
                or not isinstance(entry.get("password"), str)
                for entry in entries
            ):
                raise ConnectorError("invalid credential reply")
            if len(entries) != 1:
                warn(
                    "Multiple KeePassXC entries match the configured URL; "
                    "none was selected. Make the URL unique."
                )
                return None
            return entries[0]["password"] or None
    except KeePassXCError as exc:
        if exc.code in {1, 6, 11, 15, 19}:
            info("KeePassXC lookup unavailable, denied, or has no match")
        elif exc.code == 8:
            warn(
                "KeePassXC association rejected; use keepassxc-disconnect "
                "before explicitly pairing again."
            )
        else:
            warn("KeePassXC lookup failed: protocol request rejected.")
    except OSError as exc:
        if exc.errno in {errno.ENOENT, errno.ECONNREFUSED}:
            info("KeePassXC browser integration is not available")
        else:
            warn("KeePassXC lookup failed: connection, timeout or state I/O.")
    except (
        ConnectorError,
        BrowserProtocolError,
        CryptoError,
        ValueError,
        TypeError,
        KeyError,
        OverflowError,
        RuntimeError,
    ):
        warn("KeePassXC lookup failed: invalid protocol or pairing state.")
    finally:
        if client is not None:
            client.close()
    return None
