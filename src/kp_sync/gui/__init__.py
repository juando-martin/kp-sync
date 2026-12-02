# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Qt client of kp-sync (optional ``gui`` extra).

Importing this package does not import Qt: only
:mod:`kp_sync.gui.app`, :mod:`kp_sync.gui.dialog`,
:mod:`kp_sync.gui.review` and :mod:`kp_sync.gui.style` need PySide6,
and only in the processes that show windows. :mod:`kp_sync.gui.protocol`
holds the Qt-free request and answer checks the daemon side shares;
:mod:`kp_sync.gui.model` the Qt-free reading of what the window shows.
"""
