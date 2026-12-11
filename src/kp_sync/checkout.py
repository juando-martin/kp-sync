# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Whether this kp-sync runs from a source checkout (no Qt, no I/O
beyond a few ``stat`` calls).

A checkout run must never be mistaken for, or hand work to, the
installed release of the same version: the window names the checkout's
revision, and a client started from a checkout starts its own daemon
instead of the installed release's systemd unit.
"""

from __future__ import annotations

from pathlib import Path

import kp_sync


def checkout_root(package_file: str | None = None) -> Path | None:
    """The source checkout this ``kp_sync`` is imported from (``src/``
    layout, with ``.git``), or ``None`` for an installed package."""
    package = Path(package_file or kp_sync.__file__).resolve().parent
    root = package.parent.parent
    if (
        package.parent.name == "src"
        and (root / "pyproject.toml").is_file()
        and (root / ".git").exists()
    ):
        return root
    return None
