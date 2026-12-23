# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Say why the main window cannot open; Qt itself just aborts.

This module needs no PySide6, except where Qt is being started.
"""

import contextlib
import os
import sys

from kp_sync.log import error
from kp_sync.ui.base import UIUnavailable
from kp_sync.ui.qt import other_ui, start_problem


def show_failure(problem: str) -> None:
    """Log ``problem``, and show it unless a terminal does.

    From a menu or at login nobody reads stderr: zenity, kdialog or, as
    the last resort, a notification then shows it.
    """
    message = f"The kp-sync window cannot open. {problem}"
    error(message)
    if sys.stderr.isatty() or not (
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    ):
        return
    found = other_ui()
    if found is not None:
        try:
            found[1].warn(message)
            return
        except UIUnavailable as exc:
            error(str(exc))
    from kp_sync.daemon.apps import NotificationError, notify_user

    try:
        notify_user(message)
    except NotificationError as exc:
        error(str(exc))


@contextlib.contextmanager
def explained():
    """Explain Qt's fatal message while the application starts.

    Qt aborts the process once the message handler returns, so the
    process ends in the handler instead, with status 1.
    """
    from PySide6.QtCore import QtMsgType, qInstallMessageHandler

    def handle(kind, _context, text):
        print(text, file=sys.stderr, flush=True)
        if kind != QtMsgType.QtFatalMsg:
            return
        try:
            show_failure(start_problem(os.environ) or text.strip())
        finally:
            os._exit(1)

    previous = qInstallMessageHandler(handle)
    try:
        yield
    finally:
        qInstallMessageHandler(previous)
