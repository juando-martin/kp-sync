# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Delayed, non-cancelling waiting window for desktop syncs.

The window is zenity's, or with the ``qt`` backend the Qt one of the
``gui-dialog`` helper: either way a separate process that the daemon
starts and ends and never waits on.
"""

import json
import os
import shutil
import subprocess
import threading
from contextlib import contextmanager

from kp_sync.log import error, logged
from kp_sync.ui.gui import zenity_text

TEXT = (
    "Synchronizing KeePass copies\n"
    "Hiding this window will not stop Synchronization"
)


class SyncProgress:
    """Manage a delayed progress dialog that does not cancel sync work.

    It appears after its configured delay and closes on context exit.
    """

    def __init__(
        self,
        *,
        enabled: bool,
        delay: float = 2,
        database_info: str = "",
        backend: str = "zenity",
    ) -> None:
        """Configure whether and when to display progress.

        Args:
            enabled: Whether a desktop progress window may be shown.
            delay: Seconds to wait before starting the dialog.
            database_info: Optional profile and database description.
            backend: ``zenity``, or ``qt`` for the helper's window.
        """
        self.enabled = enabled
        self.delay = delay
        self.database_info = database_info.replace("\n", " ").strip()
        self.backend = backend
        self.lock = threading.Lock()
        self.timer = None
        self.process = None

    def __enter__(self):
        """Arm the delayed dialog and return this progress manager."""
        if self.enabled:
            with self.lock:
                self.timer = threading.Timer(self.delay, self._show)
                self.timer.daemon = True
                self.timer.start()
        return self

    def _command(self, text: str) -> tuple[list[str], bytes | None]:
        """The window's argument vector and what goes on its stdin."""
        if self.backend == "qt":
            from kp_sync.ui.qt import helper_command

            request = {
                "operation": "progress",
                "prompt": text,
                "parent": os.getpid(),
            }
            return helper_command(), (json.dumps(request) + "\n").encode()
        return [
            "zenity",
            "--progress",
            "--pulsate",
            "--cancel-label=Hide",
            "--title=KeePass synchronization",
            "--width=420",
            f"--text={zenity_text(text)}",
        ], None

    def _watch(self, checks: int = 10) -> None:
        """Look again in a second whether Qt could start (lock held)."""
        self.timer = threading.Timer(1, self._check, args=(checks,))
        self.timer.daemon = True
        self.timer.start()

    def _check(self, checks):
        """Replace a Qt window that could not start with zenity's."""
        from kp_sync.ui.qt import did_not_start

        with self.lock:
            if self.timer is None or self.process is None:
                return
            status = self.process.poll()
            if status is None and checks > 1:
                self._watch(checks - 1)
            if not did_not_start(status) or not shutil.which("zenity"):
                return
            self.process = None
            self.backend = "zenity"
        self._show()

    def _show(self):
        with self.lock:
            if self.timer is None:
                return
            try:
                text = TEXT
                if self.database_info:
                    text += f"\n{self.database_info}"
                argv, request = self._command(text)
                self.process = logged(subprocess.Popen, hide_text=True)(
                    argv,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                if request is not None and self.process.stdin is not None:
                    # The helper reads its request to the end of input.
                    self.process.stdin.write(request)
                    self.process.stdin.close()
                if self.backend == "qt":
                    self._watch()
            except OSError as exc:
                error(f"sync progress dialog failed: {exc}")

    def __exit__(self, *_):
        """Cancel the timer and close a running dialog."""
        with self.lock:
            if self.timer is not None:
                self.timer.cancel()
                self.timer = None
            if self.process is not None:
                process, self.process = self.process, None
                status = process.poll()
                if status is None:
                    self._signal(process.terminate)
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        self._signal(process.kill)
                        process.wait()
                elif status not in {0, 1}:
                    error(f"sync progress dialog exited with status {status}")
                if process.stdin is not None:
                    process.stdin.close()

    @staticmethod
    def _signal(method):
        try:
            method()
        except ProcessLookupError:
            pass

    @contextmanager
    def paused(self):
        """Hide progress while a decision dialog is active."""
        self.__exit__()
        try:
            yield
        finally:
            self.__enter__()
