# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Named SSH sessions in the profile: add, remove, check; no Qt.

The window's sessions page writes ``[ssh_sessions.NAME]`` tables with
:func:`kp_sync.config_edit.edit_config` (validated, comments kept, the
file untouched on any refusal), then lets the daemon pick the change
up with :func:`kp_sync.daemon_restart.restart_when_idle`.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from kp_sync.config import ConfigError

#: The names ``[ssh_sessions.NAME]`` accepts (as ``load_config``).
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}\Z")


class SessionSetupError(RuntimeError):
    """The change was refused; the profile is unchanged."""


@dataclass(frozen=True)
class NamedSession:
    """One ``[ssh_sessions.NAME]`` table."""

    name: str
    target: str
    mode: str = "ro"
    mount_dir: str | None = None
    unconfined: bool = False

    def check(self) -> None:
        """Refuse a name, target or mode the profile would not take.

        Raises:
            SessionSetupError: Says what is wrong.
        """
        from kp_sync.sessions.records import SessionError
        from kp_sync.sessions.session import parse_target

        if not NAME.fullmatch(self.name):
            raise SessionSetupError(
                "the name must start with a letter or digit and use only "
                "letters, digits, - and _ (48 at most)"
            )
        try:
            parse_target(self.target)
        except SessionError as exc:
            raise SessionSetupError(str(exc)) from exc
        if self.mode not in {"ro", "rw"}:
            raise SessionSetupError("the mode must be ro or rw")
        if not isinstance(self.unconfined, bool):
            raise SessionSetupError("unconfined must be true or false")
        if self.mount_dir is not None and (
            not self.mount_dir
            or any(char in self.mount_dir for char in "\x00\n\r")
        ):
            raise SessionSetupError("the remote folder is not a valid path")


def config_path(config) -> Path:
    """The profile's file, as it was read."""
    from kp_sync.config_edit import profile_path

    if config.source is not None:
        return Path(config.source)
    if config.profile:
        return profile_path(config.profile)
    raise SessionSetupError("this configuration has no file to change")


def _edit(config, change, *, edit=None):
    from kp_sync.config_edit import edit_config

    try:
        return (edit or edit_config)(
            config_path(config), change, profile=config.profile
        )
    except ConfigError as exc:
        raise SessionSetupError(str(exc)) from exc


def add_session(config, session: NamedSession, *, edit=None):
    """Add ``[ssh_sessions.NAME]``; turn sessions on when they are off.

    Returns:
        The configuration as written.

    Raises:
        SessionSetupError: A session with that name exists, the
            answers are invalid, or the file could not be changed.
    """
    session.check()

    def change(document):
        import tomlkit

        sessions = document.get("ssh_sessions")
        if sessions is not None and session.name in sessions:
            raise SessionSetupError(
                f"a session named {session.name} exists already"
            )
        if sessions is None:
            sessions = tomlkit.table(is_super_table=True)
            document["ssh_sessions"] = sessions
        table = tomlkit.table()
        _fill(table, session)
        sessions[session.name] = table
        settings = document.get("sessions")
        if settings is None:
            settings = tomlkit.table()
            document["sessions"] = settings
        if settings.get("enabled") is not True:
            settings["enabled"] = True

    return _edit(config, change, edit=edit)


def _fill(table, session: NamedSession) -> None:
    # In place, so the comments of the keys that stay are kept.
    wanted = {"target": session.target, "mode": session.mode}
    if session.mount_dir:
        wanted["mount_dir"] = session.mount_dir
    if session.unconfined:
        wanted["unconfined"] = True
    for key in [key for key in table if key not in wanted]:
        del table[key]
    for key, value in wanted.items():
        current = table.get(key)
        if hasattr(current, "unwrap"):
            current = current.unwrap()
        if key not in table or current != value:
            table[key] = value


def written_sessions(config) -> dict[str, dict]:
    """Each ``[ssh_sessions.NAME]`` table as the file has it."""
    import tomllib

    try:
        with open(config_path(config), "rb") as stream:
            data = tomllib.load(stream)
    except (OSError, ValueError) as exc:
        raise SessionSetupError(f"cannot read the profile: {exc}") from exc
    return {
        name: dict(table)
        for name, table in (data.get("ssh_sessions") or {}).items()
        if isinstance(table, dict)
    }


def edit_session(
    config, name: str, original: dict, session: NamedSession, *, edit=None
):
    """Change ``[ssh_sessions.NAME]``, found by its name and
    ``original`` (the table as the file had it when the window opened):
    one changed or removed meanwhile is refused. ``session.name`` other
    than ``name`` renames it (the caller refuses that while it runs).

    Raises:
        SessionSetupError: It changed, the new name is taken, the
            answers are invalid, or the file could not be changed.
    """
    session.check()

    def change(document):
        import tomlkit

        sessions = document.get("ssh_sessions")
        if sessions is None or name not in sessions:
            raise SessionSetupError(
                f"there is no session named {name} any more"
            )
        current = sessions[name]
        plain = current.unwrap() if hasattr(current, "unwrap") else current
        if dict(plain) != original:
            raise SessionSetupError(
                f"the session {name} changed in the file since this window "
                "opened; nothing written"
            )
        if session.name != name:
            if session.name in sessions:
                raise SessionSetupError(
                    f"a session named {session.name} exists already"
                )
            table = tomlkit.table()
            _fill(table, session)
            del sessions[name]
            sessions[session.name] = table
        else:
            _fill(current, session)

    return _edit(config, change, edit=edit)


def remove_session(config, name: str, *, edit=None):
    """Remove ``[ssh_sessions.NAME]``; the other settings stay.

    Raises:
        SessionSetupError: There is no such session, or the file could
            not be changed.
    """

    def change(document):
        sessions = document.get("ssh_sessions")
        if sessions is None or name not in sessions:
            raise SessionSetupError(f"there is no session named {name}")
        del sessions[name]
        if not sessions:
            del document["ssh_sessions"]

    return _edit(config, change, edit=edit)


def check_login(
    target: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    timeout: float = 30,
) -> tuple[bool, str]:
    """Whether ssh logs in to ``target`` without typing anything.

    A named session's ssh runs with no terminal, so its login must
    work with keys, an agent or the desktop's askpass helper. This
    runs ``ssh -o BatchMode=yes`` with the remote command ``true``.

    Returns:
        ``(True, message)`` or ``(False, ssh's explanation)``.
    """
    from kp_sync.sessions.records import SessionError
    from kp_sync.sessions.session import parse_target

    try:
        user, host, _path = parse_target(target)
    except SessionError as exc:
        return False, str(exc)
    destination = f"{user}@{host}" if user else host
    try:
        result = runner(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=10",
                "-T",
                "--",
                destination,
                "true",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"ssh to {destination} did not answer in time"
    except OSError as exc:
        return False, f"cannot run ssh: {exc}"
    if result.returncode == 0:
        return True, f"ssh logs in to {destination} without a password."
    detail = (result.stderr or "").strip().splitlines()
    return False, (
        f"ssh cannot log in to {destination} without typing"
        + (f": {detail[-1]}" if detail else "")
        + ". Add your key there (ssh-copy-id) or load it in an agent."
    )


def daemon_after_change(
    config, run_directory=None, *, refusals=None
) -> str | None:
    """What the daemon does with a changed profile, before restarting.

    Returns:
        ``None`` when the daemon runs and is idle (the window then asks
        **Restart now**), else the sentence to show: a stopped daemon
        reads the change at its next start (it is never started here),
        a busy one when it restarts or exits when idle.
    """
    from kp_sync.daemon_restart import restart_refusals

    directory = None if run_directory is None else Path(run_directory)
    reasons = (refusals or restart_refusals)(config, directory)
    if reasons is None:
        return NOT_RUNNING
    if reasons:
        return _busy(reasons)
    return None


def restart_daemon(config, run_directory=None, *, restart=None) -> str:
    """Restart the idle daemon (checked again); what happened."""
    from kp_sync.daemon_restart import restart_when_idle
    from kp_sync.services import ServiceError

    directory = None if run_directory is None else Path(run_directory)
    try:
        outcome, reasons = (restart or restart_when_idle)(config, directory)
    except (ServiceError, OSError) as exc:
        return (
            f"The daemon could not be restarted ({exc}); the change "
            "applies when it next starts."
        )
    if outcome == "restarted":
        return "The daemon restarted with the change."
    if outcome == "not running":
        return NOT_RUNNING
    return _busy(reasons)


NOT_RUNNING = "The daemon reads the change when it next starts."
LATER = (
    "The daemon keeps the old settings until it restarts or exits when "
    "idle."
)


def _busy(reasons) -> str:
    return (
        "The daemon is busy ("
        + "; ".join(reasons)
        + "); the change applies when it restarts or exits when idle."
    )
