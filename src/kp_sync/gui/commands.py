# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""kp-sync's own commands, run for the window's wizards; no Qt.

The wizards run the same commands a terminal user runs, as this
installation (``python -m kp_sync``) with this profile's arguments, so
they take the same locks, make the same checks and refuse the same way.
Previews use the commands' ``--json`` output. Nothing secret is passed:
no command here needs a password, and standard input is closed. The
exception is ``create_database_here``, which works in process: the
password it is given goes to ``keepassxc-cli`` on standard input only.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

#: Seconds a command may take (drive-setup waits for udevmon's attach).
TIMEOUT = 600
#: The time limit of commands that change something. Killed halfway they
#: would leave it unfinished, or a change that took effect would be
#: reported as failed.
NO_LIMIT = None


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
    return [
        sys.executable,
        "-P",
        "-m",
        "kp_sync",
        *profile_args(config),
        *arguments,
    ]


def run(
    config,
    *arguments: str,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    timeout: float | None = TIMEOUT,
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
            errors="replace",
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
        # An error before the report (exit 1 as for a refusal) is on
        # stderr: show it rather than hide it.
        raise CommandError(
            outcome.output or f"{what} gave no readable answer"
        ) from exc
    if not isinstance(data, dict):
        raise CommandError(outcome.output or f"{what} gave no readable answer")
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
    config,
    mountpoint: str | Path,
    name: str,
    *,
    rclone=False,
    key_file=False,
    runner=None,
) -> dict:
    """``drive-setup --dry-run --json``: what setting it up will do."""
    arguments = ["drive-setup", "--dry-run", "--json"]
    if rclone:
        arguments.append("--rclone")
    if key_file:
        arguments.append("--key-file")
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
    config,
    mountpoint: str | Path,
    name: str,
    *,
    rclone=False,
    key_file=False,
    runner=None,
) -> Outcome:
    """``drive-setup``: register the drive with udevmon and fill it."""
    arguments = ["drive-setup"]
    if rclone:
        arguments.append("--rclone")
    if key_file:
        arguments.append("--key-file")
    return run(
        config,
        *arguments,
        "--",
        str(mountpoint),
        name,
        timeout=NO_LIMIT,
        **_runner(runner),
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
    config,
    drive: str,
    identity: str,
    *,
    keep_device=False,
    bundles: dict[str, bool] | None = None,
    runner=None,
) -> Outcome:
    """``drive-retire --confirm IDENTITY``: the identity the preview
    showed, so a different drive is never decommissioned.

    ``bundles`` says of each boundvault bundle whether to take it off
    the drive.
    """
    arguments = ["drive-retire", "--confirm", identity]
    for name, drop in (bundles or {}).items():
        arguments += ["--drop-bundle" if drop else "--keep-bundle", name]
    if keep_device:
        arguments.append("--keep-device")
    return run(
        config,
        *arguments,
        "--",
        drive,
        timeout=NO_LIMIT,
        **_runner(runner),
    )


def retire_copy_preview(config, identity: str, *, runner=None) -> dict:
    """``retire-copy --json``: what retiring a machine or cloud copy
    does (PLAN 32). A blocked preview (status 1) is returned too."""
    outcome = run(
        config,
        "retire-copy",
        "--json",
        "--",
        identity,
        **_runner(runner),
    )
    return _json(outcome, "retire-copy", accept=(0, 1))


def retire_copy(config, identity: str, *, runner=None) -> Outcome:
    """``retire-copy --confirm=IDENTITY IDENTITY``: the identity the
    preview showed, so another copy is never retired. Exit status 3:
    retired here, not yet published everywhere. No kill timeout:
    killed between the runtime commit and publication, the window
    would report a failure for a retirement that took effect."""
    return run(
        config,
        "retire-copy",
        f"--confirm={identity}",
        "--",
        identity,
        timeout=None,
        **_runner(runner),
    )


def _runner(runner) -> dict:
    return {} if runner is None else {"runner": runner}


def sessions(config, run_directory, *, runner=subprocess.run, now=None):
    """Named SSH sessions and the sessions running now; read-only.

    Returns ``{"configured": [...], "live": [...]}``. Each configured
    entry has ``name``, ``target``, ``mode``, ``state`` (its systemd
    unit's state, or ``unknown``) and ``written`` (its table as the
    file has it); each live one ``id``, ``host``,
    ``user``, ``mode``, ``expires`` (Unix seconds), ``owner_alive``
    and ``expired``. Invalid records are left out.
    """
    import time

    from kp_sync.gui.session_setup import SessionSetupError, written_sessions
    from kp_sync.services import ServiceError, _state, service_unit
    from kp_sync.sessions.records import SessionStore

    try:
        written = written_sessions(config)
    except SessionSetupError:
        written = {}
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
                "written": written.get(name, {}),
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


def session_self_test(config, *, runner=None) -> dict:
    """``doctor --self-test --json``: a confined localhost SFTP check.

    A failed diagnostic still has useful JSON results to show.
    """
    outcome = run(config, "doctor", "--self-test", "--json", **_runner(runner))
    return _json(outcome, "doctor --self-test", accept=(0, 1))


def end_session(config, session_id: str, *, runner=None) -> Outcome:
    """``end-session ID``: the session ends now and loses its key."""
    return run(
        config,
        "end-session",
        "--",
        session_id,
        timeout=NO_LIMIT,
        **_runner(runner),
    )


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
        timeout=NO_LIMIT,
        **_runner(runner),
    )


def doctor(config, *, history=False, runner=None) -> dict:
    """``doctor --json``: diagnostics, optionally reading stores."""
    arguments = ["doctor", "--json"]
    if history:
        arguments.append("--history")
    outcome = run(config, *arguments, **_runner(runner))
    return _json(outcome, "doctor", accept=(0, 1))


def doctor_fix_arguments(name: str) -> list[str] | None:
    """The exact local command for a doctor check, when it is known."""
    if name.startswith("unit-enabled:"):
        return ["service", "enable", "daemon"]
    if name.startswith("unit:"):
        return ["service", "install", "daemon"]
    return None


def doctor_fix(config, name: str, *, runner=None) -> Outcome:
    """Run one known, local doctor fix."""
    arguments = doctor_fix_arguments(name)
    if arguments is None:
        raise CommandError(f"no automatic fix is available for {name}")
    outcome = run(config, *arguments, **_runner(runner))
    if not outcome.ok:
        raise CommandError(outcome.output or f"kp-sync {arguments[0]} failed")
    return outcome


def history(config, *, runner=None) -> dict:
    """``history --json``: retained versions and runtime backups."""
    outcome = run(config, "history", "--json", **_runner(runner))
    return _json(outcome, "history")


def restore_preview(
    config, source: str, value: str, mode: str = "merge", *, runner=None
) -> Outcome:
    """Preview restoring one version, backup or file."""
    arguments = _restore_arguments(source, value, mode)
    outcome = run(config, *arguments, "--dry-run", **_runner(runner))
    if not outcome.ok:
        raise CommandError(outcome.output or "restore preview failed")
    return outcome


def restore(
    config, source: str, value: str, mode: str = "merge", *, runner=None
) -> Outcome:
    """Restore through the daemon's GUI interaction path.

    No time limit: a restore may wait on the user's answer, and killing
    the client would not stop the daemon's run.
    """
    arguments = _restore_arguments(source, value, mode)
    return run(
        config, "--ui", "gui", *arguments, timeout=None, **_runner(runner)
    )


def _restore_arguments(source: str, value: str, mode: str) -> list[str]:
    if source not in {"version", "backup", "file"}:
        raise CommandError(f"unknown restore source {source}")
    if mode not in {"merge", "replace"}:
        raise CommandError(f"unknown restore mode {mode}")
    return ["restore", f"--{source}", value, f"--{mode}"]


def cleanup_preview(config, *, runner=None) -> dict:
    """``cleanup --json``: every attached store and runtime cache."""
    outcome = run(config, "cleanup", "--json", **_runner(runner))
    return _json(outcome, "cleanup", accept=(0, 1))


def cleanup_apply(config, scope: str, *, runner=None) -> dict:
    """Apply cleanup to exactly one explicitly named scope."""
    arguments = ["cleanup", "--json"]
    if scope == "runtime":
        arguments += ["--runtime"]
    elif scope:
        arguments += ["--store", scope, "--confirm-writers-paused"]
    else:
        raise CommandError("cleanup requires an explicit scope")
    outcome = run(
        config, *arguments, "--apply", timeout=NO_LIMIT, **_runner(runner)
    )
    return _json(outcome, "cleanup", accept=(0, 1))


def repair_history_preview(config, *, runner=None) -> dict:
    """``repair-history --json``: missing bases and possible sources."""
    outcome = run(config, "repair-history", "--json", **_runner(runner))
    return _json(outcome, "repair-history", accept=(0, 1))


def repair_history_apply(config, *, runner=None) -> dict:
    """Apply repair after shared-writer pause confirmation."""
    outcome = run(
        config,
        "repair-history",
        "--json",
        "--apply",
        "--confirm-writers-paused",
        timeout=NO_LIMIT,
        **_runner(runner),
    )
    return _json(outcome, "repair-history", accept=(0, 1))


def upgrade_check(config, *, runner=None) -> dict:
    """``upgrade --check --json``: versions, extras and refusals."""
    outcome = run(config, "upgrade", "--check", "--json", **_runner(runner))
    return _json(outcome, "upgrade --check", accept=(0, 1))


def upgrade_apply(
    config, version: str, sha256: str | None = None, *, runner=None
) -> Outcome:
    """Install exactly the confirmed release, with no terminal question.

    No time limit: killed halfway (SIGKILL), ``upgrade`` could not
    restart the units it stopped.
    """
    arguments = ["upgrade", "--yes", version]
    if sha256:
        arguments += ["--sha256", sha256]
    return run(config, *arguments, timeout=None, **_runner(runner))


def restart_window(config, *, execve=None) -> None:
    """Replace this process with the newly installed GUI."""
    import os

    command = argv(config, "gui")
    (execve or os.execve)(command[0], command, os.environ.copy())


# New database (the window's "New database" wizard).


@dataclass(frozen=True)
class NewDatabase:
    """The answers of the new database wizard.

    ``hub`` is a persistent hub path, or ``None`` for one in RAM;
    ``key_file`` is ``None`` for a database without one (PLAN 26).
    """

    profile: str
    remote: str
    key_file: str | None
    drive_dir: str
    history_dir: str = "kp-sync"
    hub: str | None = None
    rclone_config: str | None = None
    desktop: bool = False

    def setup_arguments(self, *, dry_run: bool) -> list[str]:
        """``kp-sync setup`` for these answers (``--yes`` to apply)."""
        arguments = ["setup"]
        arguments += ["--dry-run"] if dry_run else ["--yes"]
        arguments += (
            ["--hub", self.hub] if self.hub is not None else ["--runtime-hub"]
        )
        arguments += (
            ["--key-file", self.key_file]
            if self.key_file is not None
            else ["--no-key-file"]
        )
        arguments += [
            "--remote",
            self.remote,
            "--drive-dir",
            self.drive_dir,
            "--history-dir",
            self.history_dir,
        ]
        if self.rclone_config:
            arguments += ["--rclone-config", self.rclone_config]
        if not self.desktop:
            arguments.append("--no-desktop")
        return arguments + ["--", self.profile]

    def save_path(self, environ=None) -> Path:
        """Where the new database is saved (in KeePassXC, or here).

        The persistent hub itself; with a hub in RAM, a private folder
        in runtime storage, from where it is uploaded to the cloud.
        """
        if self.hub is not None:
            return Path(self.hub).expanduser()
        import os

        environ = os.environ if environ is None else environ
        runtime = environ.get("XDG_RUNTIME_DIR")
        if not runtime:
            raise CommandError("XDG_RUNTIME_DIR is not set")
        return Path(runtime) / f"kp-sync-new-{self.profile}" / "pass.kdbx"


def run_kp_sync(
    *arguments: str,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    timeout: float | None = TIMEOUT,
) -> Outcome:
    """Run this installation's kp-sync with no profile chosen."""

    class _NoProfile:
        profile = None
        source = None

    return run(_NoProfile(), *arguments, runner=runner, timeout=timeout)


def profile_exists(profile: str, *, home: Path | None = None) -> bool:
    """Whether ``~/.config/kp-sync/PROFILE.toml`` exists."""
    home = Path.home() if home is None else home
    return (home / ".config" / "kp-sync" / f"{profile}.toml").exists()


def _rclone(
    answers: NewDatabase, *words: str, runner=subprocess.run, timeout=120
):
    from kp_sync.rclone_env import rclone_environment

    command, options = ["rclone"], {}
    if answers.rclone_config:
        command += ["--config", str(Path(answers.rclone_config).expanduser())]
        options["env"] = rclone_environment(answers.rclone_config)
    try:
        return runner(
            [*command, *words],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
            check=False,
            **options,
        )
    except subprocess.TimeoutExpired as exc:
        raise CommandError(f"rclone {words[0]} did not finish") from exc
    except OSError as exc:
        raise CommandError(f"cannot run rclone: {exc}") from exc


def cloud_folder_state(answers: NewDatabase, *, runner=subprocess.run) -> str:
    """``missing``, ``empty`` or ``used``: the cloud folder now.

    A folder that holds anything may belong to another database, so
    the wizard never uses it.

    Raises:
        CommandError: rclone could not tell (no such remote, offline).
    """
    result = _rclone(
        answers,
        "lsjson",
        "--max-depth",
        "1",
        "--",
        answers.remote,
        runner=runner,
    )
    if result.returncode == 3:  # rclone: directory not found
        return "missing"
    if result.returncode != 0:
        raise CommandError(
            "cannot read the cloud folder: "
            + ((result.stderr or "").strip() or f"rclone {result.returncode}")
        )
    try:
        listed = json.loads(result.stdout or "[]")
    except ValueError as exc:
        raise CommandError("rclone listed the folder unreadably") from exc
    return "empty" if listed == [] else "used"


def is_database(path: str | Path) -> bool:
    """Whether ``path`` is a complete KDBX file (no password needed)."""
    from kp_sync.kdbx import KdbxError, inspect_kdbx

    try:
        inspect_kdbx(path)
    except (KdbxError, OSError, ValueError):
        return False
    return True


def can_lock_key_file(*, runner=subprocess.run) -> bool:
    """Whether a new key file can be kept encrypted on this computer."""
    from kp_sync import locked_key
    from kp_sync.boundvault import Boundvault, BoundvaultError

    tool = Boundvault(runner)
    if not locked_key.available(tool):
        return False
    try:
        return bool(locked_key.unlocking_keys(tool.source_show()))
    except (BoundvaultError, KeyError, TypeError):
        return False


def create_locked_key(
    profile: str,
    mountpoint: str,
    backup: str,
    unlocking_key: str | None = None,
    *,
    runner=subprocess.run,
) -> tuple[Path, str]:
    """Make a key file that is kept encrypted here, with its backup.

    Returns:
        Where it is while the drive is plugged in, and what to know.

    Raises:
        CommandError: Refused or failed; nothing was left behind, or
            the message says what was.
    """
    from kp_sync import locked_key
    from kp_sync.boundvault import Boundvault

    if not backup.strip():
        raise CommandError("the key file needs a backup: say where")
    tool = Boundvault(runner)
    lines: list[str] = []
    try:
        place = locked_key.find_place(
            tool,
            profile,
            locked_key.default_file(profile),
            unlocking_key=unlocking_key or None,
        )
        path = locked_key.create(
            tool,
            place,
            Path(mountpoint),
            Path(backup.strip()).expanduser().absolute(),
            out=lines.append,
        )
    except locked_key.LockedKeyError as exc:
        raise CommandError(str(exc)) from exc
    lines.append(locked_key.keepassxc_note(path))
    return path, "\n".join(lines)


def create_database_here(
    path: str | Path,
    password: str,
    key_file: str | Path | None,
    *,
    name: str,
) -> None:
    """Create a new, empty database at ``path`` (PLAN 28).

    pykeepass writes it (KDBX 4, Argon2d, as KeePassXC's own New
    database; named ``name``, with a random root group UUID and dated
    now, not as pykeepass's template) to a private temporary file
    beside ``path``; it is taken
    only once ``keepassxc-cli`` opens it with ``password`` (given on its
    standard input, never its command line) and ``key_file``, and is
    moved into place by a rename that never replaces a file. The
    password is not cached: the first sync asks for it again.

    Raises:
        CommandError: ``path`` exists or appears meanwhile, its folder
            or the key file is missing, the password is empty or has a
            line break, KeePassXC cannot open the result, or the
            filesystem has no no-replace rename: nothing is left behind
            then. Or the folder could not be synced once the database
            was in place: the message says it was created.
    """
    import datetime
    import os
    import secrets
    import uuid

    from pykeepass import create_database

    from kp_sync.endpoints.base import EndpointChanged, EndpointError
    from kp_sync.endpoints.file import _fsync_directory, _rename_noreplace
    from kp_sync.verify import VerificationError, verify_candidate

    path = Path(path).expanduser()
    if not password:
        raise CommandError("the database needs a password")
    if "\n" in password or "\r" in password:
        raise CommandError("a password cannot contain a line break")
    key = Path(key_file).expanduser() if key_file is not None else None
    if key is not None and not key.is_file():
        raise CommandError(
            f"the key file {key} does not exist: create or choose it first"
        )
    if os.path.lexists(path):
        raise CommandError(f"{path} exists already; it is left alone")
    if not path.parent.is_dir():
        raise CommandError(f"the folder {path.parent} does not exist")
    temporary = path.parent / (
        f".{path.name}.kp-sync-create-{secrets.token_hex(8)}"
    )
    # Built in memory (pykeepass given a path writes a fixed NAME.tmp
    # with the default mode first), then written to a file private
    # from the start.
    database = create_database(
        io.BytesIO(),
        password=password,
        keyfile=str(key) if key is not None else None,
    )
    database.database_name = name
    # pykeepass copies a fixed blank template: without this every
    # database made here would share one root group UUID, which is how
    # kp-sync tells databases apart ("Database identity").
    database.root_group.uuid = uuid.uuid4()
    # The template's dates (2020) too: KeePassXC shows the root group's
    # creation time as the database's.
    now = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)
    root = database.root_group
    root.ctime = root.mtime = root.atime = now
    stamp = database._encode_time(now)
    for element in database.kdbx.body.payload.xml.find("Meta"):
        if element.tag.endswith("Changed"):
            element.text = stamp
    times = root._element.find("Times/LocationChanged")
    if times is not None:
        times.text = stamp
    content = io.BytesIO()
    database.save(content)
    del database
    try:
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
        )
    except OSError as exc:
        raise CommandError(f"cannot create {path}: {exc}") from exc
    try:
        with os.fdopen(descriptor, "wb") as written:
            written.write(content.getvalue())
            written.flush()
            os.fsync(written.fileno())
        try:
            verify_candidate(
                temporary,
                password=password,
                key_file=key,
                require_keepassxc=True,
            )
        except VerificationError as exc:
            raise CommandError(
                f"KeePassXC could not open the new database: {exc}"
            ) from exc
        try:
            _rename_noreplace(temporary, path)
        except (EndpointChanged, FileExistsError) as exc:
            if not os.path.lexists(path):
                # ENOENT: the temporary file went, not a file appearing.
                raise CommandError(
                    f"the new database's temporary file beside {path} "
                    "disappeared; nothing was created"
                ) from exc
            raise CommandError(
                f"{path} appeared meanwhile; it is left alone"
            ) from exc
        except EndpointError as exc:
            # A filesystem without no-replace renames: never fall back
            # to a rename that could replace a file.
            raise CommandError(f"cannot create {path} there: {exc}") from exc
        try:
            _fsync_directory(path.parent)
        except OSError as exc:
            # In place already: say so, never "cannot create".
            raise CommandError(
                f"Created {path}, but its folder could not be synced "
                f"({exc}): it may not survive a crash"
            ) from exc
    except OSError as exc:
        raise CommandError(f"cannot create {path}: {exc}") from exc
    finally:
        temporary.unlink(missing_ok=True)


def place_database(
    answers: NewDatabase, saved: Path, *, runner=subprocess.run
) -> list[str]:
    """Create the cloud folder; with a hub in RAM, upload the file.

    Refuses a cloud folder that holds anything. Returns what was done.

    Raises:
        CommandError: The folder is in use, or rclone failed.
    """
    done = []
    state = cloud_folder_state(answers, runner=runner)
    if state == "used":
        raise CommandError(
            f"the cloud folder {answers.remote} is not empty; it may hold "
            "another database, so it is left alone"
        )
    if state == "missing":
        result = _rclone(answers, "mkdir", "--", answers.remote, runner=runner)
        if result.returncode != 0:
            raise CommandError(
                f"cannot create {answers.remote}: "
                + ((result.stderr or "").strip() or "rclone failed")
            )
        done.append(f"Created the cloud folder {answers.remote}.")
    if answers.hub is None:
        if not is_database(saved):
            raise CommandError(f"{saved} is not a complete database")
        target = answers.remote.rstrip("/") + "/pass.kdbx"
        result = _rclone(
            answers,
            "copyto",
            "--",
            str(saved),
            target,
            runner=runner,
            timeout=600,
        )
        if result.returncode != 0:
            raise CommandError(
                f"cannot upload the database to {target}: "
                + ((result.stderr or "").strip() or "rclone failed")
            )
        done.append(f"Uploaded the new database to {target}.")
    return done


def open_keepassxc(*, popen=subprocess.Popen) -> None:
    """Start KeePassXC (an open one comes to the front)."""
    try:
        popen(
            ["keepassxc"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError as exc:
        raise CommandError(f"cannot start KeePassXC: {exc}") from exc


def new_database_plan(answers) -> str:
    """The plan: the cloud folder check, then ``setup --dry-run``."""
    state = cloud_folder_state(answers)
    if state == "used":
        raise CommandError(
            f"the cloud folder {answers.remote} is not empty; it may hold "
            "another database. Choose a new folder."
        )
    outcome = run_kp_sync(*answers.setup_arguments(dry_run=True))
    if not outcome.ok:
        raise CommandError(outcome.output or "kp-sync setup refused")
    folder = (
        "The cloud folder {remote} does not exist; it is created."
        if state == "missing"
        else "The cloud folder {remote} exists and is empty."
    ).format(remote=answers.remote)
    return folder + "\n\n" + outcome.output


def _join_refusal(answers: NewDatabase) -> None:
    if profile_exists(answers.profile):
        import shlex

        # A setup that stopped partway (a pending first sync, a unit
        # step) leaves the profile: setup finishes it, reusing it.
        raise CommandError(
            f"Profile {answers.profile!r} exists already. If an earlier "
            "setup stopped partway, finish it in a terminal with: "
            + shlex.join(["kp-sync", *answers.setup_arguments(dry_run=False)])
        )


def join_database_plan(answers: NewDatabase, *, folder=None) -> str:
    """Preview `setup` for a database that already exists elsewhere.

    The cloud folder must exist and hold something (the database and
    its history): a mistyped remote is refused before any setup.
    """
    _join_refusal(answers)
    state = (folder or cloud_folder_state)(answers)
    if state != "used":
        raise CommandError(
            f"The cloud folder {answers.remote} "
            + ("does not exist" if state == "missing" else "is empty")
            + ": there is no database to join. Check the remote and path."
        )
    outcome = run_kp_sync(*answers.setup_arguments(dry_run=True))
    if not outcome.ok:
        raise CommandError(outcome.output or "kp-sync setup refused")
    return outcome.output


def join_database_apply(answers: NewDatabase) -> Outcome:
    """Set up this machine to join the existing database.

    No time limit: its first sync may wait on the password or a
    decision, and killed halfway it would leave the setup unfinished.
    """
    _join_refusal(answers)
    outcome = run_kp_sync(
        *answers.setup_arguments(dry_run=False), timeout=None
    )
    if not outcome.ok:
        raise CommandError(outcome.output or "kp-sync setup failed")
    return outcome


def new_database_apply(answers, saved, *, cleanup=True) -> tuple[bool, str]:
    """Place it, ``setup --yes``, then ``history --record-database``."""
    lines = place_database(answers, Path(saved))
    # Both may wait for the password or an answer.
    outcome = run_kp_sync(
        *answers.setup_arguments(dry_run=False), timeout=NO_LIMIT
    )
    lines.append(outcome.output)
    if not outcome.ok:
        return False, "\n".join(lines)
    recorded = run_kp_sync(
        "--profile",
        answers.profile,
        "history",
        "--record-database",
        timeout=NO_LIMIT,
    )
    lines.append(recorded.output)
    if cleanup and answers.hub is None and recorded.ok:
        # The staged file in RAM was uploaded and is now synchronized.
        Path(saved).unlink(missing_ok=True)
        if Path(saved).parent.name == f"kp-sync-new-{answers.profile}":
            try:
                Path(saved).parent.rmdir()
            except OSError:
                pass
    if recorded.ok:
        lines.append(
            f"Open the new database with kp-sync --profile {answers.profile} "
            "run (or its menu entry), so that its edits are synchronized."
        )
    return recorded.ok, "\n".join(lines)


#: Lines of the daemon's journal the window shows.
LOG_LINES = 300


def daemon_state(config, run_directory, *, runner=subprocess.run) -> dict:
    """The daemon's units and whether it runs; read-only.

    Returns ``running`` (it holds its lock), ``service`` and ``socket``
    (unit names), ``state`` (the service's ``is-active``),
    ``activation`` (the socket's ``is-enabled``: whether a request
    starts it) and ``error`` (why the units could not be read, or
    ``None``; ``--config`` profiles have no units).
    """
    from kp_sync.gui.model import daemon_running
    from kp_sync.integration import unit_names
    from kp_sync.services import ServiceError, _daemon_unit

    result = {
        "running": daemon_running(run_directory),
        "service": None,
        "socket": None,
        "state": "unknown",
        "activation": "unknown",
        "error": None,
    }
    try:
        result["service"] = _daemon_unit(config)
    except ServiceError as exc:
        result["error"] = str(exc)
        return result
    result["socket"] = unit_names(config)["socket"]
    for key, verb, unit in (
        ("state", "is-active", result["service"]),
        ("activation", "is-enabled", result["socket"]),
    ):
        try:
            done = runner(
                ["systemctl", "--user", verb, "--", unit],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=30,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            result["error"] = f"cannot ask systemd: {exc}"
            return result
        result[key] = done.stdout.strip() or "unknown"
    return result


def daemon_service(config, action: str, *, runner=subprocess.run) -> Outcome:
    """``kp-sync service ACTION daemon``.

    ``start``, ``stop``, ``restart``; ``enable`` and ``disable`` (its
    triggers: socket, hub watch, timer) with ``--now``, so turning off
    also stops it and turning on starts the triggers.
    """
    if action in {"start", "stop", "restart"}:
        outcome = run(config, "service", action, "daemon", runner=runner)
    elif action in {"enable", "disable"}:
        outcome = run(
            config, "service", action, "daemon", "--now", runner=runner
        )
    elif action in {"install", "uninstall"}:
        outcome = run(config, "service", action, "daemon", runner=runner)
    else:
        raise ValueError(f"not a daemon action: {action}")
    if not outcome.ok:
        raise CommandError(outcome.output or f"service {action} failed")
    return outcome


def debug_sync(config, run_directory, *, client=None) -> dict:
    """Run one daemon sync with its forwarded DEBUG lines captured."""
    from kp_sync.daemon.client import Client

    lines: list[str] = []
    asked = client or Client(config, directory=run_directory)
    result = asked.request(
        "sync",
        wait=True,
        ui="gui",
        debug=True,
        forward=lines.append,
    )
    return {"result": result, "lines": lines}


def daemon_log(
    config, *, lines: int = LOG_LINES, runner=subprocess.run
) -> str:
    """The latest messages of the daemon and its sync service.

    From the user journal (``journalctl --user``); kp-sync never logs a
    password, so they are shown as they are.

    Raises:
        CommandError: journalctl is missing or failed.
    """
    from kp_sync.integration import unit_names
    from kp_sync.services import ServiceError, _daemon_unit

    try:
        service = _daemon_unit(config)
    except ServiceError as exc:
        raise CommandError(str(exc)) from exc
    return _journal(
        [service, unit_names(config)["sync_service"]], lines, runner
    )


def relay_log(
    config, name: str, *, lines: int = LOG_LINES, runner=subprocess.run
) -> str:
    """The latest messages of relay ``name``'s unit.

    Raises:
        CommandError: No such relay, or journalctl is missing or failed.
    """
    from kp_sync.services import ServiceError, service_unit

    try:
        unit = service_unit(config, "relay", name)
    except ServiceError as exc:
        raise CommandError(str(exc)) from exc
    return _journal([unit], lines, runner)


def _journal(units, lines: int, runner) -> str:
    command = [
        "journalctl",
        "--user",
        "--no-pager",
        "--quiet",
        "--output=short-iso",
        f"--lines={int(lines)}",
        *(f"--unit={unit}" for unit in units),
    ]
    try:
        result = runner(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CommandError(f"cannot read the journal: {exc}") from exc
    if result.returncode != 0:
        raise CommandError(
            (result.stderr or "").strip()
            or f"journalctl failed ({result.returncode})"
        )
    return result.stdout


def relay_service(config, action: str, name: str, *, runner=None) -> Outcome:
    """``service start|stop relay NAME``."""
    if action not in {"start", "stop"}:
        raise ValueError(f"unknown relay action: {action}")
    return run(
        config, "service", action, "relay", "--", name, **_runner(runner)
    )


def relay_check(config, name: str, *, runner=None) -> Outcome:
    """``relay check NAME``: contacts the intermediary over ssh."""
    return run(config, "relay", "check", "--", name, **_runner(runner))


def relay_cert(
    config,
    name: str,
    *,
    hostname: str | None = None,
    days: int | None = None,
    files: tuple[str, str] | None = None,
    force: bool = False,
    runner=None,
) -> Outcome:
    """``relay cert NAME``: create one for ``hostname`` or import
    ``files`` (certificate, key)."""
    if (hostname is None) == (files is None):
        raise ValueError("give a host name or the files to import")
    arguments = ["relay", "cert"]
    if files is not None:
        arguments += ["--import", *map(str, files)]
    else:
        arguments += ["--hostname", hostname]
        if days is not None:
            arguments += ["--days", str(int(days))]
    if force:
        arguments.append("--force")
    return run(config, *arguments, "--", name, **_runner(runner))


def keepassxc_status(config) -> dict:
    """Local pairing state; never contacts KeePassXC."""
    from kp_sync.keepassxc import pairing_status

    return pairing_status(config)


def keepassxc_test(config) -> dict:
    """Test lookup and hub opening without exposing the password."""
    from kp_sync.keepassxc import test_lookup

    return test_lookup(config)


def keepassxc_disconnect(config, *, runner=None) -> Outcome:
    """``keepassxc-disconnect``: remove local pairing metadata."""
    outcome = run(config, "keepassxc-disconnect", **_runner(runner))
    if not outcome.ok:
        raise CommandError(outcome.output or "keepassxc-disconnect failed")
    return outcome


def profiles(*, home: Path | None = None) -> list[str | None]:
    """Profiles in ``~/.config/kp-sync``: ``None`` for the default one.

    ``config.toml`` is the default profile (no ``--profile``), never a
    profile named "config": ``--profile config`` would run another
    profile (hub, keyring key, units) on the default one's file.
    """
    from kp_sync.config import _PROFILE_RE

    base = (home or Path.home()) / ".config" / "kp-sync"
    default: list[str | None] = (
        [None] if (base / "config.toml").is_file() else []
    )
    return default + sorted(
        path.stem
        for path in base.glob("*.toml")
        if _PROFILE_RE.fullmatch(path.stem) and path.stem != "config"
    )


def open_profile(
    profile: str | None, *, popen=subprocess.Popen, environment=None
) -> None:
    """Start another profile's GUI detached, in this installation.

    ``None`` is the default profile.
    """
    from kp_sync.config import _PROFILE_RE

    if profile is not None and (
        profile == "config" or not _PROFILE_RE.fullmatch(profile)
    ):
        raise CommandError(f"invalid profile name {profile!r}")
    try:
        popen(
            argv_for_profile(profile, "gui"),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            env=environment,
        )
    except OSError as exc:
        raise CommandError(
            f"cannot start profile {profile or 'default'}: {exc}"
        ) from exc


def argv_for_profile(profile: str | None, *arguments: str) -> list[str]:
    """This installation's kp-sync for a selected profile (None: the
    default one)."""
    selected = [] if profile is None else ["--profile", profile]
    return [sys.executable, "-P", "-m", "kp_sync", *selected, *arguments]
