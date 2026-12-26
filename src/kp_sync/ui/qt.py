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
import re
import shutil
import signal
import subprocess
import sys

from kp_sync.gui.protocol import (
    EXIT_UNAVAILABLE,
    RequestError,
    check_review_answer,
    conflict_rows,
)
from kp_sync.log import info
from kp_sync.ui.base import UI, UIUnavailable
from kp_sync.ui.gui import (
    CustomCommandUI,
    DialogNotStarted,
    KDialogUI,
    ZenityUI,
)

#: Seconds the helper gets past its own timeout to answer ``null``.
GRACE = 5

#: Signals by which someone ends the helper, as at logout. Any other
#: one is a crash.
_ENDED = {signal.SIGHUP, signal.SIGINT, signal.SIGKILL, signal.SIGTERM}

#: A library the dynamic loader misses, for an import of PySide6 or,
#: with ``QT_DEBUG_PLUGINS``, for the plugin of a display.
_MISSING = re.compile(
    r"(?:^ERROR: .*?|libq(?:xcb|wayland)[\w-]*\.so: )"
    r"(lib[\w.+-]+): cannot open shared object file",
    re.MULTILINE,
)


def did_not_start(status: int | None) -> bool:
    """Whether the helper's status means that Qt could not start."""
    if status is None:
        return False
    return status == EXIT_UNAVAILABLE or (status < 0 and -status not in _ENDED)


def failure_cause(stderr: str | None) -> str:
    """Why Qt did not start, from the helper's stderr; may be empty.

    Only fixed phrases and a library's name are taken from it, so no
    database content can reach the log.
    """
    text = stderr or ""
    if "could not connect to display" in text:
        # Qt then suggests libxcb-cursor0 as well.
        return "it cannot open the display"
    missing = list(dict.fromkeys(_MISSING.findall(text)))
    if missing:
        cause = f"the system library {', '.join(missing)} is missing"
        if "libxcb-cursor.so.0" in missing:
            cause += " (package libxcb-cursor0 on Debian and Ubuntu)"
        return cause
    if "xcb-cursor0" in text:
        return (
            "a system library is missing, probably libxcb-cursor0; "
            "kp-sync doctor names it"
        )
    return ""


def start_failure(status: int, stderr: str | None) -> str:
    """One line on a helper for which :func:`did_not_start` holds."""
    how = f"signal {-status}" if status < 0 else f"status {status}"
    cause = failure_cause(stderr)
    return f"Qt cannot start ({how})" + (f": {cause}" if cause else "")


def helper_command() -> list[str]:
    """The helper's argument vector (no secret ever goes here)."""
    # -P: "-m" alone would import from the current directory first.
    return [sys.executable, "-P", "-m", "kp_sync", "gui-dialog"]


def start_problem(environ, runner=subprocess.run) -> str | None:
    """Try to start Qt in the helper, without a window.

    Returns:
        Why it cannot, naming a missing library, or ``None``.
    """
    try:
        result = runner(
            [*helper_command(), "--check"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=20,
            check=False,
            # Qt then names the library that a plugin misses.
            env={**environ, "QT_DEBUG_PLUGINS": "1"},
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"Qt cannot be checked: {exc.__class__.__name__}"
    if result.returncode == 0:
        return None
    return start_failure(result.returncode, result.stderr)


def other_ui(timeout: int = 600) -> tuple[str, UI] | None:
    """The installed program that asks when Qt cannot, with its name."""
    for name, kind in (("zenity", ZenityUI), ("kdialog", KDialogUI)):
        if shutil.which(name):
            return name, kind(timeout=timeout)
    return None


class QtUI(CustomCommandUI):
    """Desktop backend showing Qt windows from a helper process."""

    # The helper answers null; Python's status 1 is an error in it.
    cancelled = None

    def __init__(self, *, timeout: int = 600, command=None) -> None:
        """Create the backend.

        Args:
            timeout: Seconds before a window defers by itself.
            command: Helper argument vector; tests replace it.
        """
        super().__init__(command or helper_command(), timeout=timeout)

    def _wait(self) -> float:
        return self.timeout + GRACE

    def _failure(self, result):
        if did_not_start(result.returncode):
            return DialogNotStarted(
                start_failure(result.returncode, result.stderr)
            )
        return UIUnavailable(
            f"the Qt helper exited with status {result.returncode}"
        )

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
        try:
            answer = self._request(
                "review", conflicts=rows, expected=(dict, type(None))
            )
        except DialogNotStarted as exc:
            raise DialogNotStarted(
                f"{exc}; kp-sync resolve in a terminal reviews there instead"
            ) from exc
        try:
            return check_review_answer(rows, answer)
        except RequestError as exc:
            raise UIUnavailable(
                f"conflict review returned an invalid answer: {exc}"
            ) from exc


class AutoQtUI(QtUI):
    """``auto`` with PySide6: Qt, else zenity or kdialog.

    PySide6 can be installed where Qt cannot start, as without a system
    library it needs. The question is then asked by the other program,
    and so are this object's later ones. The conflict review has no
    other window, so it defers.
    """

    def __init__(self, *, timeout: int = 600, command=None) -> None:
        """Create the backend; the arguments are those of ``QtUI``."""
        super().__init__(timeout=timeout, command=command)
        self.other: UI | None = None

    def _ask(self, method, *args, **kwargs):
        if self.other is None:
            try:
                return getattr(super(), method)(*args, **kwargs)
            except DialogNotStarted as exc:
                found = other_ui(self.timeout)
                if found is None:
                    raise
                name, self.other = found
                info(f"{exc}; using {name} instead")
        return getattr(self.other, method)(*args, **kwargs)

    def confirm(self, prompt, *, default=False):
        return self._ask("confirm", prompt, default=default)

    def choose(self, prompt, options):
        return self._ask("choose", prompt, list(options))

    def password(self, prompt, *, slot=None):
        return self._ask("password", prompt, slot=slot)

    def file_path(self, prompt):
        return self._ask("file_path", prompt)

    def warn(self, message: str) -> None:
        """Show a warning; the answer is only that it was closed."""
        self._ask("warn", message)
