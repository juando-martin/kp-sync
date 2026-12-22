# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Qt backend: questions and conflict review through ``gui-dialog``.

The calling process (the daemon, or an in-process command) never
imports Qt. Each question starts ``python -m kp_sync gui-dialog`` with
the same interpreter, sends the request on its stdin and reads the
answer from its stdout, as the custom-command backend does; protected
values and passwords travel only through those pipes.
"""

import importlib.util
import sys

from kp_sync.gui.protocol import (
    RequestError,
    check_review_answer,
    conflict_rows,
)
from kp_sync.ui.base import UIUnavailable
from kp_sync.ui.gui import CustomCommandUI

#: Seconds the helper gets past its own timeout to answer ``null``.
GRACE = 5


def helper_command() -> list[str]:
    """The helper's argument vector (no secret ever goes here)."""
    # -P: "-m" alone would import from the current directory first.
    return [sys.executable, "-P", "-m", "kp_sync", "gui-dialog"]


class QtUI(CustomCommandUI):
    """Desktop backend showing Qt windows from a helper process."""

    def __init__(self, *, timeout: int = 600, command=None) -> None:
        """Create the backend.

        Args:
            timeout: Seconds before a window defers by itself.
            command: Helper argument vector; tests replace it.
        """
        super().__init__(command or helper_command(), timeout=timeout)

    def _wait(self) -> float:
        return self.timeout + GRACE

    def _request(self, operation, *, expected, **fields):
        if importlib.util.find_spec("PySide6") is None:
            raise UIUnavailable(
                "PySide6 is not installed: install the gui extra "
                "(pip install 'kp-sync[gui]') or choose another [ui].gui"
            )
        return super()._request(
            operation, expected=expected, timeout=self.timeout, **fields
        )

    def warn(self, message: str) -> None:
        """Show a warning; the answer is only that it was closed."""
        self._request("warn", prompt=message, expected=(type(None),))

    def review(
        self, conflicts: list[dict[str, object]]
    ) -> dict[str, str] | None:
        """Show the Qt review window.

        Returns:
            A side for every conflict, or ``None`` to defer.

        Raises:
            UIUnavailable: If the helper fails or answers anything but
                a side for every conflict or ``null``.
        """
        try:
            rows = conflict_rows(conflicts)
        except RequestError as exc:
            raise UIUnavailable(f"cannot review conflicts: {exc}") from exc
        answer = self._request(
            "review", conflicts=rows, expected=(dict, type(None))
        )
        try:
            return check_review_answer(rows, answer)
        except RequestError as exc:
            raise UIUnavailable(
                f"conflict review returned an invalid answer: {exc}"
            ) from exc
