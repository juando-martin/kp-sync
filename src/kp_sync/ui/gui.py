# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Zenity, kdialog, and custom-command interaction backends."""

import json
import re
import subprocess
from pathlib import Path
from typing import Iterable, Sequence

from kp_sync.log import logged
from kp_sync.ui.base import UI, UIUnavailable


class DialogNotStarted(UIUnavailable):
    """The dialog's program could not start, so nothing was asked."""


class _QtReviewMixin:
    """Conflict review for the other desktop backends: the Qt window."""

    def review(
        self, conflicts: list[dict[str, object]]
    ) -> dict[str, str] | None:
        """Show the Qt review window (the ``gui-dialog`` helper).

        Args:
            conflicts: Conflict IDs, labels, and side values.

        Returns:
            Mapping from conflict ID to side, or ``None`` if deferred.

        Raises:
            UIUnavailable: Without PySide6 (the gui extra), or when the
                helper fails; the decision is then deferred.
        """
        import importlib.util

        if importlib.util.find_spec("PySide6") is None:
            raise UIUnavailable(
                "the conflict review window needs PySide6 (the gui extra, "
                "pip install 'kp-sync[gui]'); kp-sync resolve in a "
                "terminal reviews there instead"
            )
        from kp_sync.ui.qt import QtUI

        return QtUI(timeout=self.timeout).review(conflicts)


def zenity_text(text: str) -> str:
    """Quote text for zenity's ``--text``, which reads Pango markup.

    Unquoted, a ``&`` or ``<`` leaves the window without its text. A
    backslash starts an escape sequence there.
    """
    return (
        text.replace("\\", "\\\\")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _run_dialog(
    argv: list[str],
    *,
    timeout: int,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str] | None:
    # Dialog text can quote database content; a custom command gets
    # its request on stdin, so its own arguments are safe to show.
    dialog = Path(argv[0]).name in ("zenity", "kdialog")
    try:
        result = logged(subprocess.run, hide_text=dialog)(
            argv,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        # Without the exception's text, which can quote an answer.
        kind = DialogNotStarted if isinstance(exc, OSError) else UIUnavailable
        raise kind(f"GUI dialog failed: {exc.__class__.__name__}") from None
    if (
        dialog
        and result.returncode == 1
        and re.search(r"open display", result.stderr or "", re.IGNORECASE)
    ):
        # GTK's status for "no display" is also zenity's for "No".
        raise UIUnavailable("GUI dialog failed: cannot open the display")
    return result


class ZenityUI(_QtReviewMixin, UI):
    """Desktop backend using Zenity, with the Qt conflict review."""

    def __init__(self, *, timeout: int = 600) -> None:
        """Set the maximum duration for each dialog."""
        self.timeout = timeout

    def confirm(self, prompt: str, *, default: bool = False) -> bool | None:
        result = _run_dialog(
            [
                "zenity",
                "--question",
                # The Enter key gives the safe answer.
                *(() if default else ("--default-cancel",)),
                "--text",
                zenity_text(prompt),
            ],
            timeout=self.timeout,
        )
        if result is None:
            return None
        if result.returncode == 0:
            return True
        if result.returncode in {1, 5}:
            return False if result.returncode == 1 else None
        raise UIUnavailable(
            f"GUI dialog exited with status {result.returncode}"
        )

    def warn(self, message: str) -> None:
        _run_dialog(
            ["zenity", "--warning", "--text", zenity_text(message)],
            timeout=self.timeout,
        )

    def choose(self, prompt: str, options: Iterable[str]) -> str | None:
        result = _run_dialog(
            [
                "zenity",
                "--list",
                "--text",
                zenity_text(prompt),
                "--column",
                "Choice",
                *options,
            ],
            timeout=self.timeout,
        )
        if result is None or result.returncode in {1, 5}:
            return None
        if result.returncode != 0:
            raise UIUnavailable(
                f"GUI dialog exited with status {result.returncode}"
            )
        output = result.stdout.rstrip("\r\n")
        return output or None

    def password(self, prompt: str, *, slot: str | None = None) -> str | None:
        # --password ignores --text, hiding which copy is asked about.
        # An entry's text is no markup, but "_" marks a shortcut in it.
        text = prompt.replace("\\", "\\\\").replace("_", "__")
        result = _run_dialog(
            [
                "zenity",
                "--entry",
                "--hide-text",
                "--title",
                "KeePass sync",
                "--text",
                text,
            ],
            timeout=self.timeout,
        )
        if result is None or result.returncode in {1, 5}:
            return None
        if result.returncode != 0:
            raise UIUnavailable(
                f"GUI dialog exited with status {result.returncode}"
            )
        output = result.stdout.rstrip("\r\n")
        return output or None

    def file_path(self, prompt: str) -> Path | None:
        result = _run_dialog(
            ["zenity", "--file-selection", "--title", prompt],
            timeout=self.timeout,
        )
        if result is None or result.returncode in {1, 5}:
            return None
        if result.returncode != 0:
            raise UIUnavailable(
                f"GUI dialog exited with status {result.returncode}"
            )
        output = result.stdout.rstrip("\r\n")
        return Path(output) if output else None


class KDialogUI(_QtReviewMixin, UI):
    """Desktop backend using KDialog, with the Qt conflict review."""

    def __init__(self, *, timeout: int = 600) -> None:
        """Set the maximum duration for each dialog."""
        self.timeout = timeout

    def warn(self, message: str) -> None:
        _run_dialog(
            ["kdialog", "--title", "KeePass sync", "--sorry", message],
            timeout=self.timeout,
        )

    def confirm(self, prompt: str, *, default: bool = False) -> bool | None:
        result = _run_dialog(
            ["kdialog", "--title", "KeePass sync", "--yesno", prompt],
            timeout=self.timeout,
        )
        if result is None or result.returncode == 2:
            return None
        if result.returncode == 0:
            return True
        if result.returncode == 1:
            return False
        raise UIUnavailable(
            f"GUI dialog exited with status {result.returncode}"
        )

    def choose(self, prompt: str, options: Iterable[str]) -> str | None:
        values = list(options)
        argv = ["kdialog", "--title", "KeePass sync", "--menu", prompt]
        for index, value in enumerate(values):
            argv.extend((str(index), value))
        result = _run_dialog(argv, timeout=self.timeout)
        if result is None or result.returncode == 1:
            return None
        if result.returncode != 0:
            raise UIUnavailable(
                f"GUI dialog exited with status {result.returncode}"
            )
        selected = result.stdout.rstrip("\r\n")
        try:
            return values[int(selected)]
        except (ValueError, IndexError) as exc:
            raise UIUnavailable(
                "kdialog returned an invalid menu choice"
            ) from exc

    def password(self, prompt: str, *, slot: str | None = None) -> str | None:
        result = _run_dialog(
            ["kdialog", "--title", "KeePass sync", "--password", prompt],
            timeout=self.timeout,
        )
        if result is None or result.returncode == 1:
            return None
        if result.returncode != 0:
            raise UIUnavailable(
                f"GUI dialog exited with status {result.returncode}"
            )
        output = result.stdout.rstrip("\r\n")
        return output or None

    def file_path(self, prompt: str) -> Path | None:
        result = _run_dialog(
            ["kdialog", "--title", prompt, "--getopenfilename"],
            timeout=self.timeout,
        )
        if result is None or result.returncode == 1:
            return None
        if result.returncode != 0:
            raise UIUnavailable(
                f"GUI dialog exited with status {result.returncode}"
            )
        output = result.stdout.rstrip("\r\n")
        return Path(output) if output else None


class CustomCommandUI(_QtReviewMixin, UI):
    """Desktop backend using the configured JSON command protocol.

    Receives one JSON request on stdin. Passwords return through stdout,
    never argv or the environment.
    """

    #: The exit status that means a cancelled question.
    cancelled: int | None = 1

    def __init__(self, command: Sequence[str], *, timeout: int = 600) -> None:
        """Create a backend from a nonempty argument vector.

        Args:
            command: Executable and fixed arguments; no shell is used.
            timeout: Maximum seconds to wait for each command.

        Raises:
            ValueError: If ``command`` or an argument is empty.
        """
        if not command or any(not part for part in command):
            raise ValueError(
                "custom GUI command must be a non-empty argument list"
            )
        self.command = list(command)
        self.timeout = timeout

    def confirm(self, prompt: str, *, default: bool = False) -> bool | None:
        value = self._request(
            "confirm",
            prompt=prompt,
            default=default,
            expected=(bool, type(None)),
        )
        if value is None or isinstance(value, bool):
            return value
        raise UIUnavailable(
            "custom GUI command returned an invalid confirmation"
        )

    def choose(self, prompt: str, options: Iterable[str]) -> str | None:
        values = list(options)
        result = self._request(
            "choose", prompt=prompt, options=values, expected=(str, type(None))
        )
        if result is None:
            return None
        if not isinstance(result, str) or result not in values:
            raise UIUnavailable(
                "custom GUI command returned an unknown choice"
            )
        return result

    def password(self, prompt: str, *, slot: str | None = None) -> str | None:
        value = self._request(
            "password", prompt=prompt, expected=(str, type(None))
        )
        if value is None:
            return None
        if not isinstance(value, str):
            raise UIUnavailable(
                "custom GUI command returned an invalid password"
            )
        return value or None

    def file_path(self, prompt: str) -> Path | None:
        value = self._request(
            "file_path", prompt=prompt, expected=(str, type(None))
        )
        if value is not None and not isinstance(value, str):
            raise UIUnavailable(
                "custom GUI command returned an invalid file path"
            )
        return Path(value) if value else None

    def _failure(self, result) -> UIUnavailable:
        """The error for a command that ended without an answer."""
        return UIUnavailable(
            f"custom GUI command exited with status {result.returncode}"
        )

    def _wait(self) -> float:
        """Seconds to wait for the command before killing it."""
        return self.timeout

    def _request(
        self, operation: str, *, expected: tuple[type, ...], **fields: object
    ) -> object:
        request = (
            json.dumps({"operation": operation, **fields}, ensure_ascii=True)
            + "\n"
        )
        result = _run_dialog(
            self.command, timeout=self._wait(), input_text=request
        )
        if result is None or result.returncode == self.cancelled:
            return None
        if result.returncode != 0:
            raise self._failure(result)
        try:
            value = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise UIUnavailable(
                "custom GUI command returned invalid JSON"
            ) from exc
        if type(value) not in expected:
            raise UIUnavailable(
                "custom GUI command returned an invalid response type"
            )
        return value
