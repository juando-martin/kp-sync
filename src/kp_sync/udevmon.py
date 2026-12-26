# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Use udevmon through its command line and ``--json`` output.

kp-sync keeps its own udevmon devices and actions in one drop-in,
``config.d/50-kp-sync.toml``. It never reads udevmon's files or imports
its modules: listings come from ``--json`` commands, changes go through
``udevmon apply`` and the installed udevmon's capabilities from the
feature names of ``udevmon version --json`` (udevmon 0.9.0 or later).
See "How kp-sync uses udevmon" in the endpoints design chapter.
"""

from __future__ import annotations

import json
import re
import subprocess
from typing import Callable

from kp_sync.log import logged

DROP_IN = "50-kp-sync"
#: The drop-in's owner line names this program, so udevmon's own editor
#: (its GUI) shows kp-sync's entries read-only. Optional: an udevmon
#: without the feature works as before, without the line.
OWNER = "kp-sync"
OWNER_FEATURE = "dropin-owner"
#: Named in the message when ``udevmon version --json`` itself fails.
MIN_VERSION = (0, 9, 0)

LIST_FEATURES = ("list-json",)
SETUP_FEATURES = (
    "list-json",
    "identify",
    "apply",
    "reload-result",
    "trigger-json",
    "trigger-exit-codes",
    "trigger-output",
    "action-program",
)
RETIRE_FEATURES = ("list-json", "edit-dry-run")
DOCTOR_FEATURES = ("list-json", "check-json", "status", "action-program")

# ``udevmon trigger`` exit statuses (udevmon 0.9.0, feature
# ``trigger-exit-codes``).
TRIGGER_MESSAGES = {
    3: "udevmon is not running; start it (udevmon service install --now, "
    "or systemctl --user start udevmon)",
    4: "the running udevmon has not loaded the device, so its reload "
    "failed; udevmon reload shows why",
    5: "the running udevmon uses another configuration file",
    6: "udevmon refused to run the device's actions",
    7: "udevmon gave no usable answer, normally because an older udevmon "
    "daemon is still running; restart udevmon with the key drives "
    "unplugged",
}
OUTPUT_LINES = 10


def dropin_owner(report: dict) -> str | None:
    """The owner ``check --json`` gives kp-sync's drop-in (``None``:
    none, the file is missing, or udevmon does not say)."""
    for entry in report.get("files") or ():
        if isinstance(entry, dict) and entry.get("dropin") == DROP_IN:
            owner = entry.get("owner")
            return owner if isinstance(owner, str) else None
    return None


def dropin_exists(report: dict) -> bool:
    """Whether ``check --json`` read kp-sync's drop-in."""
    return any(
        isinstance(entry, dict) and entry.get("dropin") == DROP_IN
        for entry in report.get("files") or ()
    )


class UdevmonError(RuntimeError):
    """udevmon cannot be used as kp-sync needs; nothing was changed."""


class NotInstalled(UdevmonError):
    """The ``udevmon`` command cannot be run."""


def _version_text(version: tuple[int, ...]) -> str:
    return ".".join(map(str, version))


class Udevmon:
    """The installed ``udevmon`` command, run through ``runner``."""

    def __init__(
        self,
        runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    ):
        self.runner = logged(runner)
        self._features: frozenset[str] | None = None
        self.version: str | None = None

    def run(
        self, *words: str, input: str | None = None, timeout: float = 60
    ) -> subprocess.CompletedProcess:
        """Run ``udevmon WORDS``; ``NotInstalled`` if it cannot."""
        try:
            return self.runner(
                ["udevmon", *words],
                input=input,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except FileNotFoundError as exc:
            raise NotInstalled("udevmon is not installed") from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise UdevmonError(f"cannot run udevmon: {exc}") from exc

    def json(self, *words: str, statuses=(0,), timeout: float = 60):
        """Run a ``--json`` command and return its parsed output."""
        result = self.run(*words, "--json", timeout=timeout)
        try:
            data = json.loads(result.stdout or "")
        except json.JSONDecodeError:
            data = None
        if result.returncode not in statuses or data is None:
            raise UdevmonError(
                f"udevmon {' '.join(words)} failed (status "
                f"{result.returncode})"
                + (f": {detail}" if (detail := _detail(result)) else "")
            )
        return data

    def features(self) -> frozenset[str]:
        """The installed udevmon's feature names.

        Raises:
            NotInstalled: When the command cannot be run.
            UdevmonError: When it is older than 0.9.0 (no
                ``version --json``) or answers unreadably.
        """
        if self._features is not None:
            return self._features
        result = self.run("version", "--json", timeout=30)
        try:
            data = json.loads(result.stdout or "")
            features = data["features"]
            if result.returncode != 0 or not isinstance(features, list):
                raise ValueError(features)
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            found = self._plain_version()
            raise UdevmonError(
                f"udevmon {_version_text(MIN_VERSION)} or later is needed"
                + (f" (found {found})" if found else "")
            ) from None
        self.version = data.get("version")
        self._features = frozenset(
            name for name in features if isinstance(name, str)
        )
        return self._features

    def _plain_version(self) -> str | None:
        try:
            result = self.run("--version", timeout=30)
        except UdevmonError:
            return None
        match = re.search(r"(\d+)\.(\d+)\.(\d+)", result.stdout or "")
        if result.returncode != 0 or match is None:
            return None
        return match.group(0)

    def require(self, *names: str) -> None:
        """Raise ``UdevmonError`` naming every missing feature."""
        missing = [name for name in names if name not in self.features()]
        if missing:
            raise UdevmonError(
                "the installed udevmon"
                + (f" {self.version}" if self.version else "")
                + " lacks feature(s) "
                + ", ".join(missing)
                + f"; udevmon {_version_text(MIN_VERSION)} or later is needed"
            )

    def devices(self, *, timeout: float = 60) -> list[dict]:
        """``devices list --json``: every device, in reading order."""
        return _entries(
            self.json("devices", "list", timeout=timeout), "devices list"
        )

    def actions(self) -> list[dict]:
        """``actions list --json``: every action, defaults filled in."""
        return _entries(self.json("actions", "list"), "actions list")

    def identify(self, mountpoint: str) -> dict:
        """``devices identify MOUNTPOINT --json`` (udisks' identity)."""
        result = self.run("devices", "identify", mountpoint, "--json")
        try:
            data = json.loads(result.stdout or "")
        except json.JSONDecodeError:
            data = None
        if result.returncode != 0 or not isinstance(data, dict):
            raise UdevmonError(
                f"udevmon cannot identify the drive at {mountpoint}"
                + (f": {detail}" if (detail := _detail(result)) else "")
            )
        return data

    def check(self) -> dict:
        """``check --json``; exit 1 means configuration errors."""
        return self.json("check", statuses=(0, 1))

    def own_step(self) -> list[str] | None:
        """The ``apply`` step that marks kp-sync's drop-in as its own,
        or ``None`` when udevmon cannot or it is marked already."""
        if OWNER_FEATURE not in self.features():
            return None
        if "check-json" in self.features():
            try:
                if dropin_owner(self.check()) == OWNER:
                    return None
            except UdevmonError:
                pass  # asked anyway: the step changes nothing then
        return ["files", "own", DROP_IN, OWNER]

    def status(self) -> dict:
        """``status --json``; exit 3 no daemon, 7 no usable answer."""
        return self.json("status", statuses=(0, 3, 7))

    def apply(self, steps: list[list[str]], *, dry_run: bool = False) -> str:
        """Run editing commands as one ``udevmon apply``; its output.

        Raises:
            UdevmonError: When a step fails; nothing was written.
        """
        result = self.run(
            "apply",
            *(["--dry-run"] if dry_run else []),
            input=json.dumps(steps),
            timeout=180,
        )
        if result.returncode != 0:
            raise UdevmonError(
                f"udevmon apply failed (status {result.returncode})"
                + (f": {detail}" if (detail := _detail(result)) else "")
                + "; nothing was changed"
            )
        return (result.stdout or "").rstrip("\n")

    def dry_run(self, *words: str) -> str:
        """Run one editing command with ``--dry-run``; its diff."""
        result = self.run(*words, "--dry-run")
        if result.returncode != 0:
            raise UdevmonError(
                f"udevmon {' '.join(words[:2])} --dry-run failed (status "
                f"{result.returncode})"
                + (f": {detail}" if (detail := _detail(result)) else "")
            )
        return (result.stdout or "").rstrip("\n")

    def trigger(self, device: str) -> dict:
        """``trigger DEVICE --wait --json``, whatever its status."""
        result = self.run("trigger", device, "--wait", "--json", timeout=180)
        try:
            data = json.loads(result.stdout or "")
        except json.JSONDecodeError:
            data = None
        if not isinstance(data, dict):
            data = {"message": _detail(result)}
        data["exit_status"] = result.returncode
        return data


def _detail(result: subprocess.CompletedProcess) -> str:
    return (result.stderr or result.stdout or "").strip()


def _entries(data, what: str) -> list[dict]:
    if not isinstance(data, list):
        raise UdevmonError(f"udevmon {what} --json gave no list")
    return [entry for entry in data if isinstance(entry, dict)]


def trigger_problem(result: dict) -> str | None:
    """Explain a ``trigger --wait --json`` result; None if it worked."""
    status = result.get("exit_status")
    if status == 0:
        return None
    message = result.get("message")
    if status == 1:
        failed = [
            entry
            for entry in result.get("statuses") or []
            if isinstance(entry, dict) and entry.get("status") != 0
        ]
        parts = [describe_result(entry) for entry in failed]
        return "an action failed: " + (
            "; ".join(parts) if parts else "no details"
        )
    known = TRIGGER_MESSAGES.get(status)
    if known is None:
        known = f"udevmon trigger failed (status {status})"
    # For 3 and 7 udevmon's own message only repeats ours.
    if message and status not in (3, 7):
        known += f"; udevmon says: {message}"
    return known


def describe_result(entry: dict) -> str:
    """One action result: name, status or failure, last output lines."""
    text = f"{entry.get('action')!r} "
    if entry.get("failure"):
        text += str(entry["failure"])
    else:
        text += f"exited with status {entry.get('status')}"
    output = [
        str(line) for line in entry.get("output") or [] if str(line).strip()
    ]
    if output:
        text += "; its last output: " + " | ".join(output[-OUTPUT_LINES:])
    return text
