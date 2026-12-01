# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The identity of this machine's hub (PLAN 19, "Hub identity").

A hub is identified by the machine and its path, not by a name: the
hostname can change or be shared. ``host`` is only the readable alias.
"""

import hashlib
import hmac
import os
import re
from pathlib import Path

from kp_sync.config import Config

MACHINE_ID = Path("/etc/machine-id")
HUB_ID = re.compile(r"hub:[0-9a-f]{16}")


def machine_id() -> str | None:
    """Return this machine's ID, or ``None`` without a valid one."""
    try:
        text = MACHINE_ID.read_text(encoding="ascii").strip()
    except (OSError, UnicodeError):
        return None
    if not re.fullmatch(r"[0-9a-f]{32}", text) or not text.strip("0"):
        return None
    return text


def legacy_hub_identity(config: Config) -> str:
    """Return the identity used before PLAN 19, named by the host."""
    return f"hub:{config.host}"


def hub_identity(config: Config) -> str:
    """Return the identity of this machine's hub.

    The machine ID is only the key of a hash, so it is never published
    (machine-id(5) asks for that). Without one the identity is the
    host's name, as before PLAN 19.
    """
    digest = _digest(
        b"kp-sync hub\0" + os.fsencode(os.path.abspath(config.hub))
    )
    return f"hub:{digest}" if digest else legacy_hub_identity(config)


def machine_slot(config: Config) -> str:
    """Name this machine, whatever its hub: the host without an ID."""
    return _digest(b"kp-sync machine") or config.host


def copy_label(config: Config, identity: str) -> str:
    """Name a copy for the user: this machine's hub by its alias."""
    if identity == hub_identity(config):
        return legacy_hub_identity(config)
    return identity


def _digest(text: bytes) -> str | None:
    machine = machine_id()
    if machine is None:
        return None
    return hmac.new(bytes.fromhex(machine), text, hashlib.sha256).hexdigest()[
        :16
    ]
