# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Select the appropriate UI backend for a request."""

import importlib.util
import os
import sys
from typing import Sequence

from kp_sync.ui.base import UI
from kp_sync.ui.gui import CustomCommandUI, KDialogUI, ZenityUI
from kp_sync.ui.none import NoneUI
from kp_sync.ui.tty import TTYUI


def gui_backend(gui: str | Sequence[str]) -> str | Sequence[str]:
    """Resolve ``[ui].gui``'s default, ``auto``.

    ``auto`` is ``qt`` when PySide6 is installed and ``zenity``
    otherwise; looking PySide6 up does not import Qt. Whether Qt can
    start shows only at the first window (``AutoQtUI``). Any other value
    is returned unchanged.
    """
    if gui == "auto":
        return "qt" if importlib.util.find_spec("PySide6") else "zenity"
    return gui


def progress_backend(gui: str | Sequence[str]) -> str | None:
    """The waiting window's program for ``[ui].gui``, or ``None``.

    ``qt`` (also ``auto`` with PySide6) gets the Qt helper's window;
    ``qt`` without PySide6 and ``zenity`` get zenity's; kdialog and
    custom commands get none.
    """
    backend = gui_backend(gui)
    if backend == "qt":
        return "qt" if importlib.util.find_spec("PySide6") else "zenity"
    return "zenity" if backend == "zenity" else None


def create_ui(
    mode: str,
    *,
    timeout: int = 600,
    gui: str | Sequence[str] = "auto",
) -> UI:
    """Create an interaction backend from the requested mode.

    Args:
        mode: ``auto``, ``tty``, ``gui``, or ``none``.
        timeout: Maximum wait for an interactive response, in seconds.
        gui: Built-in GUI name (``auto``, ``zenity``, ``kdialog``,
            ``qt``) or custom command argument vector.

    Returns:
        Backend implementing the ``UI`` interaction contract.

    Raises:
        UIUnavailable: If the interactive backend cannot be created.
    """
    selected = mode
    if mode == "auto":
        if sys.stdin.isatty():
            selected = "tty"
        elif os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
            selected = "gui"
        else:
            selected = "none"
    if selected == "tty":
        return TTYUI(timeout=timeout)
    if selected == "gui":
        automatic = gui == "auto"
        gui = gui_backend(gui)
        if gui == "zenity":
            return ZenityUI(timeout=timeout)
        if gui == "kdialog":
            return KDialogUI(timeout=timeout)
        if gui == "qt":
            from kp_sync.ui.qt import AutoQtUI, QtUI

            return (AutoQtUI if automatic else QtUI)(timeout=timeout)
        command = [gui] if isinstance(gui, str) else gui
        return CustomCommandUI(command, timeout=timeout)
    return NoneUI()
