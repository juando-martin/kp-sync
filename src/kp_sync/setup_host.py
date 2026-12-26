# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Set up this machine for a profile (``kp-sync setup HOST``).

The command writes the host-named profile and then runs the steps of
"Setting up another machine" (``examples/README.md``), each as the
existing command it names, so every step behaves and reports exactly as
when typed. It never installs packages, edits shell files, creates or
moves a database, or starts an application itself. See the ``setup``
row of the commands table in the configuration design chapter.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from kp_sync import boundvault, drive_key, locked_key
from kp_sync.completion import alias_script
from kp_sync.config import ConfigError, load_config
from kp_sync.paths import ensure_private_directory

_PROFILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*\Z")
_FOLDER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
DEFAULT_KEY_FILE = "~/data/Personal/pass.keyx"


class SetupError(RuntimeError):
    """The setup cannot start; nothing was changed."""


@dataclass
class Answers:
    """What the new profile says."""

    host: str
    hub: str | None  # None: the runtime hub
    key_file: str | None  # None: no key file (key_file = false)
    remote: str
    rclone_config: str | None = None
    drive_dir: str = "kp"
    history_dir: str = "kp-sync"


# What a sync's exit statuses mean for the setup (cli: 3 a pending
# decision, 4 copies not reachable now).
PENDING, UNREACHABLE = 3, 4


@dataclass(frozen=True)
class Step:
    """One step: a description and the kp-sync arguments it runs.

    ``notes`` maps exit statuses that do not stop the setup to what is
    said about them.
    """

    label: str
    argv: tuple[str, ...] | None  # None: write the profile
    notes: tuple[tuple[int, str], ...] = ()


def _string(value: str) -> str:
    # JSON strings are valid TOML basic strings.
    return json.dumps(value, ensure_ascii=False)


def profile_text(answers: Answers) -> str:
    """The TOML of a new profile, in the layout of the examples."""
    lines = [
        f"# Profile {answers.host}, written by kp-sync setup. Edit it",
        "# freely; kp-sync setup leaves an existing profile unchanged.",
        "# The name shown for this machine (an alias, change it freely).",
        f"host = {_string(answers.host)}",
    ]
    if answers.hub is not None:
        lines += [
            f"hub = {_string(answers.hub)}",
            "hub_persistent = true",
            "require_encrypted = true",
        ]
    else:
        lines.append("# The hub is in RAM: $XDG_RUNTIME_DIR/PROFILE/pass.kdbx")
    lines += [
        (
            f"key_file = {_string(answers.key_file)}"
            if answers.key_file is not None
            else "key_file = false  # the password alone opens it"
        ),
        "",
        "[[endpoints]]",
        'name = "cloud"',
        'type = "rclone"',
        f"remote = {_string(answers.remote)}",
    ]
    if answers.rclone_config:
        lines.append(f"rclone_config = {_string(answers.rclone_config)}")
    lines += [
        "",
        "[[endpoints]]",
        'name = "pendrive"',
        'type = "file"',
        'source = "runtime"',
        "",
        "[drives]",
        f"directory = {_string(answers.drive_dir)}",
        "",
        "[baseline]",
        'stores = ["cloud", "pendrive"]',
        f"dir = {_string(answers.history_dir)}",
        "",
    ]
    return "\n".join(lines)


def check_answers(answers: Answers) -> None:
    """Refuse answers that would make an unusable profile."""
    if ":" not in answers.remote or answers.remote.startswith(":"):
        raise SetupError(
            f"the cloud remote {answers.remote!r} must be an rclone "
            "REMOTE:PATH, such as GoogleDrive:kp"
        )
    for label, value in (
        ("drive folder", answers.drive_dir),
        ("history folder", answers.history_dir),
    ):
        if not _FOLDER.fullmatch(value):
            raise SetupError(
                f"the {label} {value!r} must be one plain folder name"
            )
    if answers.hub is not None and not answers.hub.endswith(".kdbx"):
        raise SetupError(f"the hub {answers.hub!r} must be a .kdbx file path")


def _validated(text: str, environ: dict[str, str]) -> None:
    """Load ``text`` as a configuration, in private runtime storage."""
    runtime = Path(environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir())
    with tempfile.TemporaryDirectory(dir=runtime) as folder:
        path = Path(folder) / "profile.toml"
        path.write_text(text, encoding="utf-8")
        try:
            load_config(path, environ=environ)
        except ConfigError as exc:
            raise SetupError(f"the profile would be invalid: {exc}") from exc


def steps(
    host: str,
    *,
    write_profile: bool,
    drives: Sequence[tuple[str, str]] = (),
    alias: str | None = None,
    desktop: bool = True,
) -> list[Step]:
    """The steps, in order."""
    profile = ("--profile", host)
    found: list[Step] = []
    if write_profile:
        found.append(
            Step(f"write ~/.config/kp-sync/{host}.toml (mode 0600)", None)
        )
    found += [
        Step(
            "install the daemon units"
            + (" and desktop entries" if desktop else ""),
            profile
            + ("service", "install", "daemon")
            + (("--desktop",) if desktop else ()),
        ),
        Step(
            "enable and start them",
            profile + ("service", "enable", "daemon", "--now"),
        ),
        Step(
            "preview the first sync",
            profile + ("sync", "--dry-run"),
            (
                (PENDING, "the sync will need a decision"),
                (
                    UNREACHABLE,
                    "some copies are not reachable now (kp-sync never "
                    "creates the cloud folder: a new one needs `rclone "
                    "mkdir REMOTE:PATH` first)",
                ),
            ),
        ),
        Step(
            "run the first sync",
            profile + ("sync",),
            (
                (
                    UNREACHABLE,
                    "some copies are not reachable now; they are synced "
                    "when reached",
                ),
            ),
        ),
    ]
    for mount, name in drives:
        found.append(
            Step(
                f"set up the key drive at {mount} as {name}",
                profile + ("drive-setup", mount, name),
            )
        )
    if alias:
        found.append(
            Step(
                f"install Bash completion for kp-sync and {alias}",
                ("completion", "install", "--alias", alias),
            )
        )
    found.append(Step("check the installation", profile + ("doctor",)))
    return found


def _write_new(path: Path, text: str) -> None:
    """Write a new 0600 file; never replace one that appeared since."""
    ensure_private_directory(path.parent)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            os.fchmod(output.fileno(), 0o600)
            output.write(text)
            output.flush()
            os.fsync(output.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError as exc:
            raise SetupError(
                f"{path} appeared meanwhile; it was left as it is"
            ) from exc
    finally:
        os.unlink(temporary)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def parse_drive(spec: str) -> tuple[str, str]:
    """``MOUNT=NAME`` (split at the last ``=``)."""
    mount, separator, name = spec.rpartition("=")
    if not separator or not mount or not name:
        raise SetupError(f"--drive must be MOUNT=NAME, not {spec!r}")
    return mount, name


def _absolute(value: str | None) -> str | None:
    """A path for the profile, which is read from other directories.

    ``~`` is kept, since the configuration expands it.
    """
    if not value or value.startswith("~"):
        return value
    return os.path.abspath(value)


def setup(
    host: str,
    *,
    hub: str | None = None,
    runtime_hub: bool = False,
    key_file: str | None = None,
    no_key_file: bool = False,
    new_key_file: str | None = None,
    key_backup: str | None = None,
    unlocking_key: str | None = None,
    remote: str | None = None,
    rclone_config: str | None = None,
    drive_dir: str | None = None,
    history_dir: str | None = None,
    drives: Sequence[str] = (),
    alias: str | None = None,
    desktop: bool = True,
    dry_run: bool = False,
    yes: bool = False,
    interactive: bool = False,
    ask: Callable[[str], str] = input,
    out: Callable[[str], None] = print,
    run: Callable[[Sequence[str]], int] | None = None,
    environ: dict[str, str] | None = None,
    tool: boundvault.Boundvault | None = None,
) -> int:
    """Plan and (unless ``dry_run``) run the setup; the exit status.

    ``new_key_file`` is where the key drive is mounted that opens a new,
    encrypted key file, and ``key_backup`` where its backup is saved.

    ``interactive`` allows questions for missing answers and the
    confirmation; ``run`` runs one kp-sync command line (default: the
    command itself, in this process).

    Raises:
        SetupError: When the setup cannot start; nothing was changed.
    """
    env = dict(os.environ if environ is None else environ)
    if not _PROFILE.fullmatch(host):
        raise SetupError(f"invalid profile name: {host!r}")
    if alias is not None:
        try:
            alias_script(alias)
        except ValueError as exc:
            raise SetupError(str(exc)) from exc

    def answered(prompt: str) -> str:
        try:
            return ask(prompt)
        except EOFError as exc:
            raise SetupError("no answer; nothing was changed") from exc

    if hub is not None and runtime_hub:
        raise SetupError("give --hub or --runtime-hub, not both")
    if key_file is not None and no_key_file:
        raise SetupError("give --key-file or --no-key-file, not both")
    if new_key_file is not None and (key_file is not None or no_key_file):
        raise SetupError(
            "--new-key-file excludes --key-file and --no-key-file"
        )
    if new_key_file is None and (key_backup or unlocking_key):
        raise SetupError(
            "--key-backup and --unlocking-key are for --new-key-file"
        )
    tool = tool or boundvault.Boundvault()
    new_key = None
    drive_list = [parse_drive(spec) for spec in drives]
    home = Path(env.get("HOME") or Path.home()).expanduser()
    profiles = home / ".config" / "kp-sync"
    path = profiles / f"{host}.toml"
    exists = path.exists()
    text = None
    if exists:
        given = [
            option
            for option, value in (
                ("--hub", hub),
                ("--runtime-hub", runtime_hub or None),
                ("--key-file", key_file),
                ("--no-key-file", no_key_file or None),
                ("--new-key-file", new_key_file),
                ("--remote", remote),
                ("--rclone-config", rclone_config),
                ("--drive-dir", drive_dir),
                ("--history-dir", history_dir),
            )
            if value is not None
        ]
        out(f"Profile {host} exists ({path}); it is used as it is.")
        if given:
            out(
                "Ignored, since the profile exists: "
                + ", ".join(given)
                + " (edit the profile to change them)."
            )
    else:
        if (
            interactive
            and key_file is None
            and not no_key_file
            and new_key_file is None
            and locked_key.available(tool)
        ):
            new_key_file, key_backup = _ask_new_key(answered)
        if new_key_file is not None:
            new_key = _plan_new_key(
                tool, host, home, new_key_file, key_backup, unlocking_key
            )
            key_file = str(new_key.place.path)
        answers = _answers(
            host,
            hub=None if runtime_hub else hub,
            ask_hub=hub is None and not runtime_hub,
            key_file=key_file,
            no_key_file=no_key_file,
            remote=remote,
            rclone_config=rclone_config,
            drive_dir=drive_dir,
            history_dir=history_dir,
            interactive=interactive,
            ask=answered,
        )
        check_answers(answers)
        text = profile_text(answers)
        _validated(text, env)
        if (
            answers.key_file is not None
            and new_key is None
            and not Path(answers.key_file).expanduser().is_file()
        ):
            key_path = Path(answers.key_file).expanduser()
            out(
                f"Note: {drive_key.KeyFileAway(key_path)} for the first sync."
                if drive_key.comes_with_drive(key_path)
                else f"Note: the key file {answers.key_file} does not exist "
                "yet; the first sync needs it."
            )
    planned = steps(
        host,
        write_profile=not exists,
        drives=drive_list,
        alias=alias,
        desktop=desktop,
    )
    out(f"kp-sync setup {host} will:")
    if new_key is not None:
        out("  First make a new key file, for a new database:")
        for line in new_key.place.describe():
            out(f"    {line}")
        out(f"    Readable backup, read back and compared: {new_key.backup}")
        if new_key.note:
            out(f"    {new_key.note}")
    for number, step in enumerate(planned, 1):
        command = (
            "" if step.argv is None else f": kp-sync {shlex.join(step.argv)}"
        )
        out(f"  {number}. {step.label}{command}")
    if text is not None:
        out("The profile:")
        for line in text.rstrip("\n").splitlines():
            out(f"    {line}")
    if alias:
        out(
            f"Then add to ~/.bashrc yourself: alias {alias}='kp-sync "
            f"--profile {host}'"
        )
    if dry_run:
        out("Dry run: nothing was changed.")
        return 0
    if not yes:
        if not interactive:
            raise SetupError(
                "without a terminal, give --yes to confirm the plan above"
            )
        if answered("Proceed? [y/N] ").strip().lower() not in {"y", "yes"}:
            out("Nothing was changed.")
            return 1
    if new_key is not None:
        out("==> make the key file")
        try:
            locked_key.create(
                tool, new_key.place, new_key.mount, new_key.backup, out=out
            )
        except locked_key.LockedKeyError as exc:
            raise SetupError(f"{exc}; nothing else was changed") from exc
        out(
            "Create the database with it as its key file. "
            + locked_key.keepassxc_note(new_key.place.path)
        )
    if run is None:
        from kp_sync.cli import _submit_nested

        run = _submit_nested
    for number, step in enumerate(planned, 1):
        out(f"==> {number}/{len(planned)}: {step.label}")
        if step.argv is None:
            _write_new(path, text)
            status = 0
        else:
            try:
                status = run(list(step.argv))
            except SystemExit as exc:
                status = exc.code if isinstance(exc.code, int) else 1
        note = dict(step.notes).get(status)
        if status and note:
            out(f"    Note: {note}.")
            continue
        if status:
            remaining = [step.label for step in planned[number:]]
            if status == PENDING and step.argv and "sync" in step.argv:
                out(
                    "    A decision is pending: answer it with kp-sync "
                    f"--profile {host} resolve."
                )
            out(
                f"Step {number} ({step.label}) failed with status {status}."
                + (
                    " Not done yet: " + "; ".join(remaining) + "."
                    if remaining
                    else ""
                )
                + f" Fix it, then run kp-sync setup {host} again: it keeps "
                "the profile and repeats the other steps."
            )
            return status
    out(
        f"Done: this machine is set up for profile {host}."
        + (
            f" Add the alias line above to ~/.bashrc to use {alias}."
            if alias
            else ""
        )
    )
    return 0


@dataclass(frozen=True)
class _NewKey:
    place: locked_key.Place
    mount: Path
    backup: Path
    note: str | None = None


def _ask_new_key(ask: Callable[[str], str]) -> tuple[str | None, str | None]:
    """Offer a new encrypted key file; the drive and the backup."""
    mount = ask(
        "For a new database, a key file can be made that is kept encrypted "
        "here and opened by a key drive. Where is the drive mounted (empty: "
        "no, use a key file that exists, or none)? "
    ).strip()
    if not mount:
        return None, None
    return (
        mount,
        ask(
            "Where shall its readable backup be saved (a new file on another "
            "disk, not here nor on the key drive)? "
        ).strip(),
    )


def _plan_new_key(
    tool, host, home: Path, mount: str, backup: str | None, unlocking_key
) -> _NewKey:
    if not backup:
        raise SetupError(
            "a new key file needs a backup first: give --key-backup PATH"
        )
    try:
        place = locked_key.find_place(
            tool,
            host,
            locked_key.default_file(host, home),
            unlocking_key=unlocking_key,
        )
        drive = Path(_absolute(mount))
        saved = Path(backup).expanduser().absolute()
        if place.exists:
            raise SetupError(
                f"{place.file} exists already; if it is this database's, "
                f"give --key-file {place.path} instead"
            )
        note = locked_key.check_backup_place(saved, drive, place.file)
    except locked_key.LockedKeyError as exc:
        raise SetupError(str(exc)) from exc
    return _NewKey(place, drive, saved, note)


def _answers(
    host: str,
    *,
    hub: str | None,
    ask_hub: bool,
    key_file: str | None,
    remote: str | None,
    rclone_config: str | None,
    drive_dir: str | None,
    history_dir: str | None,
    interactive: bool,
    ask: Callable[[str], str],
    no_key_file: bool = False,
) -> Answers:
    missing = [
        option
        for option, value in (
            ("--hub PATH or --runtime-hub", None if ask_hub else True),
            (
                "--key-file PATH or --no-key-file",
                key_file or no_key_file or None,
            ),
            ("--remote", remote),
        )
        if value is None
    ]
    if missing and not interactive:
        raise SetupError("without a terminal, give " + ", ".join(missing))

    def question(prompt: str, default: str | None = None) -> str:
        shown = f" [{default}]" if default else ""
        while True:
            answer = ask(f"{prompt}{shown}: ").strip()
            if answer or default is not None:
                return answer or default

    if ask_hub:
        answer = question(
            "Hub: a .kdbx path on an encrypted disk for a persistent hub, "
            "or empty for a hub in RAM",
            "",
        )
        hub = answer or None
    if key_file is None and not no_key_file:
        answer = question(
            "Key file, or none for a password-only database", DEFAULT_KEY_FILE
        )
        key_file = None if answer.lower() == "none" else answer
    if remote is None:
        remote = question("Cloud remote (rclone REMOTE:PATH)")
    return Answers(
        host=host,
        hub=_absolute(hub),
        key_file=_absolute(key_file),
        remote=remote,
        rclone_config=_absolute(rclone_config),
        drive_dir=drive_dir or "kp",
        history_dir=history_dir or "kp-sync",
    )
