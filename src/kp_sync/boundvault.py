# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Use boundvault through its command line and ``--json`` output.

boundvault seals key drives and, when one arrives or leaves, runs the
action that the drive names as this computer registered it. kp-sync
registers its own action, never writes boundvault's files, and learns
what is installed from the feature names of ``boundvault version
--json``. See "Key drives through boundvault" in the endpoints design
chapter.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from pathlib import Path
from typing import Callable

from kp_sync.log import info, logged

#: The name that a sealed drive gives to kp-sync's action unless the
#: user chose another. A profile's own is the one that runs it.
ACTION = "kp-sync"
#: boundvault's rule for the names of drives, bundles and actions.
NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?\Z")
NAME_RULE = (
    "1 to 32 lowercase letters, digits and hyphens, with no hyphen at "
    "either end"
)
SETUP_FEATURES = (
    "actions",
    "action-reason",
    "action-command",
    "inspect-json",
    "exit-statuses",
    "start-wait",
    "start-json",
    "status-json",
    "source-show",
    "source-apply",
    "seal-json",
)
#: ``seal`` waits up to 10 minutes for each of two passphrase windows
#: (an encrypted source folder's and the signing key's).
SEAL_TIMEOUT = 25 * 60
#: ``start --wait`` waits 3 minutes for the drive's service. The time to
#: ask for the host key's passphrase comes on top: up to 10 minutes, and
#: again for a second key.
START_TIMEOUT = 25 * 60


class BoundvaultError(RuntimeError):
    """boundvault refused or could not be used.

    ``result`` is its own word for it, such as ``not-sealed``.
    """

    def __init__(self, message: str, result: str = "failed"):
        """Keep boundvault's ``result`` beside the message."""
        super().__init__(message)
        self.result = result


class NotInstalled(BoundvaultError):
    """The ``boundvault`` command cannot be run."""


class Boundvault:
    """The installed ``boundvault`` command, run through ``runner``."""

    def __init__(
        self,
        runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    ):
        self.runner = logged(runner)
        self._features: frozenset[str] | None = None

    def run(
        self,
        *words: str,
        input: str = "",
        timeout: float = 60,
        secret: bytes | None = None,
    ) -> subprocess.CompletedProcess:
        """Run ``boundvault WORDS``; ``NotInstalled`` if it cannot.

        Its standard input is never the terminal's. ``secret`` goes
        there as bytes, such as a key file, instead of ``input``.
        """
        try:
            if secret is not None:
                done = self.runner(
                    ["boundvault", *words],
                    input=secret,
                    capture_output=True,
                    timeout=timeout,
                )
                return subprocess.CompletedProcess(
                    done.args,
                    done.returncode,
                    (done.stdout or b"").decode("utf-8", "replace"),
                    (done.stderr or b"").decode("utf-8", "replace"),
                )
            return self.runner(
                ["boundvault", *words],
                input=input,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except FileNotFoundError as exc:
            raise NotInstalled("boundvault is not installed") from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise BoundvaultError(f"cannot run boundvault: {exc}") from exc

    def json(self, *words: str, accept=(), **options):
        """Run a ``--json`` command and return its answer.

        Raises:
            BoundvaultError: Unless it succeeded, or its ``result`` is
                one of ``accept``.
        """
        done = self.run(*words, **options)
        try:
            data = json.loads(done.stdout or "")
        except json.JSONDecodeError:
            data = None
        result = data.get("result") if isinstance(data, dict) else None
        if done.returncode == 0 and data is not None:
            return data
        if result in accept:
            return data
        said = data.get("error") if isinstance(data, dict) else None
        said = said or (done.stderr or "").strip()
        raise BoundvaultError(
            f"boundvault {words[0]}: "
            + (str(said) if said else f"exit status {done.returncode}"),
            result if isinstance(result, str) else "failed",
        )

    def features(self) -> frozenset[str]:
        """The installed boundvault's feature names."""
        if self._features is None:
            data = self.json("version", "--json")
            names = data.get("features") if isinstance(data, dict) else None
            if not isinstance(names, list):
                raise BoundvaultError("boundvault version: unusable answer")
            self._features = frozenset(n for n in names if isinstance(n, str))
        return self._features

    def require(self, *names: str) -> None:
        """Raise ``BoundvaultError`` naming every missing feature."""
        missing = [name for name in names if name not in self.features()]
        if missing:
            raise BoundvaultError(
                "the installed boundvault lacks feature(s) "
                + ", ".join(missing)
                + "; upgrade it"
            )

    def actions(self) -> dict[str, dict]:
        """The registered actions by name."""
        data = self.json("action", "list", "--json")
        if not isinstance(data, list):
            raise BoundvaultError("boundvault action list: unusable answer")
        return {
            entry["name"]: entry
            for entry in data
            if isinstance(entry, dict) and isinstance(entry.get("name"), str)
        }

    def register(self, name: str, action: dict) -> None:
        """Register an action, or replace it."""
        done = self.run("action", "add", name, input=json.dumps(action))
        if done.returncode:
            raise BoundvaultError(
                "boundvault action add: "
                + ((done.stderr or "").strip() or f"status {done.returncode}")
            )

    def source_show(
        self, mountpoint: Path | None = None, *, timeout: float = 60
    ) -> dict:
        """What drives are sealed from; which one is mounted there."""
        words = ["source", "show", "--json"]
        if mountpoint is not None:
            words += ["--drive", str(mountpoint)]
        return self.json(*words, timeout=timeout)

    def source_apply(self, steps: list[dict], *, dry_run: bool) -> dict:
        """List a drive, choose what it carries: all steps or none."""
        words = ["source", "apply", "--json"]
        if dry_run:
            words.append("--dry-run")
        return self.json(*words, input=json.dumps(steps))

    def seal(self, mountpoint: Path, *, terminal: bool = False) -> None:
        """Seal the drive; its passphrase window can take minutes.

        With ``--json`` boundvault asks only in a window, which needs an
        askpass program and a desktop.

        Args:
            mountpoint: Where the drive is mounted.
            terminal: Someone is at this process's terminal: if the
                window gave no passphrase, boundvault asks there.
        """
        command = ["seal", str(mountpoint)]
        try:
            self.json(command[0], "--json", command[1], timeout=SEAL_TIMEOUT)
            return
        except BoundvaultError as exc:
            if exc.result != "no-passphrase":
                raise
            if not terminal:
                raise BoundvaultError(
                    f"{exc}; to type it in a terminal, run there "
                    + shlex.join(["boundvault", *command]),
                    exc.result,
                ) from exc
            info(f"{exc}; asking on this terminal instead")
        try:
            done = self.runner(["boundvault", *command], check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            raise BoundvaultError(f"cannot run boundvault: {exc}") from exc
        if done.returncode != 0:
            # It has said why on the terminal.
            raise BoundvaultError(
                f"boundvault seal: exit status {done.returncode}"
            )

    def inspect(self, mountpoint: Path) -> dict:
        """What a trusted drive has for this computer."""
        return self.json(
            "inspect",
            "--json",
            str(mountpoint),
            accept=(
                "incomplete",
                "not-for-this-computer",
                "key-not-available",
            ),
        )

    def known(self, identity: str) -> bool:
        """Whether boundvault has a record of serving the drive."""
        drives = self.json("status", "--json").get("drives") or ()
        return any(drive.get("id") == identity for drive in drives)

    def start(self, mountpoint: Path) -> dict:
        """Serve the drive and wait for its actions."""
        return self.json(
            "start",
            "--wait",
            "--json",
            str(mountpoint),
            timeout=START_TIMEOUT,
            accept=(
                "incomplete",
                "action-failed",
                "not-for-this-computer",
                "key-not-available",
            ),
        )


def unopened(found: dict) -> str | None:
    """Why it is not known all that a drive has for this computer.

    An empty or missing list (``locked``, ``files``) proves nothing
    then: no bundle is opened while the host key is locked or missing.

    Args:
        found: What ``inspect`` says, or ``status`` of one drive.
    """
    said = found.get("error") or found.get("problem")
    if said:
        return str(said)
    for bundle in found.get("bundles") or ():
        # One that is published "partly" was opened.
        if bundle.get("problem") and bundle.get("state") not in (
            "other-computer",
            "partly",
        ):
            return f"bundle {bundle.get('name')}: {bundle['problem']}"
    return None


def undecided(status: dict) -> str | None:
    """Why ``status`` cannot tell yet what the served drives bring."""
    served = [
        drive
        for drive in status.get("drives") or ()
        if drive.get("running") is not False
    ]
    for drive in served:
        problem = unopened(drive)
        if problem:
            return problem
    # Without a signer its service has not opened it yet.
    if any("signer" in d and d["signer"] is None for d in served):
        if status.get("key") == "locked":
            return "this computer's key is locked: run 'boundvault unlock'"
        return "boundvault is still opening the drive"
    return None


def quoted(value: str) -> str:
    """A string as TOML (and JSON) writes it."""
    return json.dumps(value, ensure_ascii=False)


def table(values: dict) -> str:
    """A registration as boundvault reads it on standard input."""
    return json.dumps(values, ensure_ascii=False)


def registration(program: str, selection: list[str]) -> dict:
    """kp-sync's action, for the profile that ``selection`` names.

    No mode: the profile's ``[drives] mode`` says it.
    """
    words = [program, *selection, "drive-sync"]
    event = ["--drive-id", "{drive_id}", "--reason", "{reason}"]
    return {
        "arrived": [*words, "up", *event, "{mountpoint}"],
        "withdrawing": [*words, "down", *event],
        "timeout": 120,
    }


def update(current: dict, wanted: dict) -> dict | None:
    """What to register over ``current``, or ``None`` if nothing.

    Its commands must be those of ``wanted``; a time limit that the user
    changed is kept.
    """
    if not current.get("problem") and all(
        current.get(event) == wanted[event]
        for event in ("arrived", "withdrawing")
    ):
        return None
    return {**wanted, "timeout": current.get("timeout", wanted["timeout"])}
