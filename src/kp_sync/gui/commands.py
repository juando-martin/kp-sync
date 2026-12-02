# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""kp-sync's own commands, run for the window's wizards; no Qt.

The wizards run the same commands a terminal user runs, as this
installation (``python -m kp_sync``) with this profile's arguments, so
they take the same locks, make the same checks and refuse the same way.
Previews use the commands' ``--json`` output. Nothing secret is passed:
no command here needs a password, and standard input is closed.
"""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

#: Seconds a command may take (drive-setup waits for udevmon's attach).
TIMEOUT = 600


class CommandError(RuntimeError):
    """The command refused or failed; its message says why."""


@dataclass(frozen=True)
class Outcome:
    """A finished command: its exit status and what it printed."""

    returncode: int
    output: str
    stdout: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def profile_args(config) -> list[str]:
    """``--profile`` or ``--config``, as udevmon's actions name it."""
    from kp_sync.drive_setup import _profile_args

    return _profile_args(config)


def argv(config, *arguments: str) -> list[str]:
    """This installation's kp-sync, the profile and ``arguments``."""
    return [sys.executable, "-m", "kp_sync", *profile_args(config), *arguments]


def run(
    config,
    *arguments: str,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    timeout: float = TIMEOUT,
) -> Outcome:
    """Run one command and collect its output (stdout, then stderr).

    Raises:
        CommandError: The command could not be started or timed out.
    """
    command = argv(config, *arguments)
    try:
        result = runner(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise CommandError(
            f"kp-sync {arguments[0]} did not finish in {int(timeout)} s"
        ) from exc
    except OSError as exc:
        raise CommandError(f"cannot run kp-sync: {exc}") from exc
    output = "\n".join(
        part.strip() for part in (result.stdout, result.stderr) if part
    ).strip()
    return Outcome(result.returncode, output, result.stdout or "")


def _json(outcome: Outcome, what: str, *, accept=(0,)) -> dict:
    if outcome.returncode not in accept:
        raise CommandError(outcome.output or f"{what} failed")
    try:
        data = json.loads(outcome.stdout)
    except ValueError as exc:
        raise CommandError(f"{what} gave no readable answer") from exc
    if not isinstance(data, dict):
        raise CommandError(f"{what} gave no readable answer")
    return data


def removable_drives(*, runner=subprocess.run) -> list[dict]:
    """Writable removable drives mounted now: identity and mountpoint.

    Read-only queries (``lsblk``, ``findmnt``), as the shutdown rescue
    uses to find a drive.

    Raises:
        CommandError: The system could not be asked.
    """
    from kp_sync.daemon.rescue import RescueError, removable_mounts

    try:
        drives = removable_mounts(runner=runner)
    except (RescueError, OSError) as exc:
        raise CommandError(f"cannot list the drives: {exc}") from exc
    return [
        {"identity": drive.identity, "mountpoint": str(drive.mountpoint)}
        for drive in drives
    ]


def drive_setup_preview(
    config, mountpoint: str | Path, name: str, *, rclone=False, runner=None
) -> dict:
    """``drive-setup --dry-run --json``: what setting it up will do."""
    arguments = ["drive-setup", "--dry-run", "--json"]
    if rclone:
        arguments.append("--rclone")
    outcome = run(
        config,
        *arguments,
        "--",
        str(mountpoint),
        name,
        **_runner(runner),
    )
    return _json(outcome, "drive-setup")


def drive_setup(
    config, mountpoint: str | Path, name: str, *, rclone=False, runner=None
) -> Outcome:
    """``drive-setup``: register the drive with udevmon and fill it."""
    arguments = ["drive-setup"]
    if rclone:
        arguments.append("--rclone")
    return run(
        config, *arguments, "--", str(mountpoint), name, **_runner(runner)
    )


def retire_preview(
    config, drive: str, *, keep_device=False, runner=None
) -> dict:
    """``drive-retire --json``: what decommissioning will do.

    A preview with blockers (exit status 1) is still returned; its
    ``blockers`` say why it cannot be applied.
    """
    arguments = ["drive-retire", "--json"]
    if keep_device:
        arguments.append("--keep-device")
    outcome = run(config, *arguments, "--", drive, **_runner(runner))
    return _json(outcome, "drive-retire", accept=(0, 1))


def retire(
    config, drive: str, identity: str, *, keep_device=False, runner=None
) -> Outcome:
    """``drive-retire --confirm IDENTITY``: the identity the preview
    showed, so a different drive is never decommissioned."""
    arguments = ["drive-retire", "--confirm", identity]
    if keep_device:
        arguments.append("--keep-device")
    return run(config, *arguments, "--", drive, **_runner(runner))


def _runner(runner) -> dict:
    return {} if runner is None else {"runner": runner}


def sessions(config, run_directory, *, runner=subprocess.run, now=None):
    """Named SSH sessions and the sessions running now; read-only.

    Returns ``{"configured": [...], "live": [...]}``. Each configured
    entry has ``name``, ``target``, ``mode`` and ``state`` (its systemd
    unit's state, or ``unknown``); each live one ``id``, ``host``,
    ``user``, ``mode``, ``expires`` (Unix seconds), ``owner_alive``
    and ``expired``. Invalid records are left out.
    """
    import time

    from kp_sync.services import ServiceError, _state, service_unit
    from kp_sync.sessions.records import SessionStore

    configured = []
    for name, settings in sorted(config.ssh_sessions.items()):
        try:
            state = _state(
                service_unit(config, "ssh-session", name), runner=runner
            )
        except ServiceError:
            state = "unknown"
        configured.append(
            {
                "name": name,
                "target": settings["target"],
                "mode": settings.get("mode") or "ro",
                "state": state,
            }
        )
    now = time.time() if now is None else now
    live = [
        {
            "id": record.id,
            "host": record.host,
            "user": record.user,
            "mode": record.mode,
            "expires": record.expires,
            "owner_alive": record.owner_alive(),
            "expired": record.expires <= now,
        }
        for record in SessionStore(run_directory).records(
            on_error=lambda *_: None
        )
    ]
    return {"configured": configured, "live": live}


def start_session(config, name: str, *, runner=None) -> Outcome:
    """``service start ssh-session NAME``: the named session's unit.

    Its ssh login runs without a terminal: keys, an agent or the
    desktop's askpass helper; the window never asks for a password.
    """
    return run(
        config,
        "service",
        "start",
        "ssh-session",
        "--",
        name,
        **_runner(runner),
    )


def stop_session(config, name: str, *, runner=None) -> Outcome:
    """``service stop ssh-session NAME``; the owner post-syncs."""
    return run(
        config, "service", "stop", "ssh-session", "--", name, **_runner(runner)
    )


def end_session(config, session_id: str, *, runner=None) -> Outcome:
    """``end-session ID``: the session ends now and loses its key."""
    return run(config, "end-session", "--", session_id, **_runner(runner))


def retire_session_preview(config, *, runner=None) -> dict:
    """``retire-session --json``: old session records in the history.

    ``candidates`` lists each ``identity`` with ``eligible`` and
    ``reason``; ``shared_stores`` how each store was read.
    """
    outcome = run(config, "retire-session", "--json", **_runner(runner))
    return _json(outcome, "retire-session")


def retire_session(config, identity: str, *, runner=None) -> Outcome:
    """``retire-session --identity ID --confirm ID``, one exact record.

    Exit status 3: retired here, not yet published everywhere.
    """
    return run(
        config,
        "retire-session",
        f"--identity={identity}",
        f"--confirm={identity}",
        **_runner(runner),
    )
