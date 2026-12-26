# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Define and dispatch the kp-sync command-line interface."""

import argparse
import contextlib
import dataclasses
import io
import json
import os
import sys
import threading
from collections.abc import Sequence

import argcomplete

from kp_sync import __version__, memory_dumps
from kp_sync.config import ConfigError, load_config
from kp_sync.credentials import CredentialProvider
from kp_sync.engine import SyncEngine, SyncError, endpoints_from_config
from kp_sync.host_identity import copy_label
from kp_sync.log import error, info
from kp_sync.paths import ensure_run_dir
from kp_sync.state import HistoryState, StateError
from kp_sync.ui.factory import create_ui

COMMANDS = (
    ("daemon", "Run the synchronization daemon"),
    ("run", "Synchronize and start an application"),
    ("up", "Attach a drive and start the default application"),
    ("attach", "Register and synchronize a drive"),
    ("detach", "Release a drive"),
    ("sync", "Synchronize configured copies"),
    ("resolve", "Handle pending decisions"),
    ("eject", "Synchronize and unmount a drive"),
    ("down", "Detach a drive and stop when idle"),
    ("drive-sync", "Submit a udevmon drive event to the daemon"),
    ("drive-setup", "Register a key drive with udevmon and fill it"),
    ("drive-retire", "Decommission a key drive, present or not"),
    ("key-file", "Keep the key file encrypted, opened by a key drive"),
    ("session", "Start a confined remote session"),
    ("service", "Manage the daemon, named SSH sessions and relays"),
    ("relay", "Manage relay users, certificates and remote checks"),
    ("sftp-serve", "Serve a confined session directory"),
    ("restore", "Restore older database content"),
    ("history", "List retained database versions"),
    ("retire-session", "Preview or retire exact legacy session records"),
    ("retire-copy", "Retire a machine's hub or a cloud copy from history"),
    ("end-session", "End a running session now and withdraw its key"),
    ("cleanup", "Preview or remove obsolete baseline files"),
    ("repair-history", "Preview or repair versions with missing bases"),
    ("forget", "Forget the cached passwords"),
    ("keepassxc-disconnect", "Remove local KeePassXC pairing"),
    ("status", "Show synchronization status"),
    ("gui", "Open the main window (needs the gui extra)"),
    ("doctor", "Check the installation"),
    ("completion", "Install Bash completion for kp-sync and aliases"),
    ("setup", "Set up this machine for a profile"),
    ("upgrade", "Install a kp-sync release from PyPI"),
    ("post-install", "Refresh the units and restart after an installation"),
)


class _Parser(argparse.ArgumentParser):
    """Fill a trailing optional ``mountpoint`` on every Python version.

    Before 3.12, argparse cannot fill an optional positional that comes
    after options, so udevmon's ``drive-sync up --mode M --drive-id ID
    MOUNTPOINT`` failed with "unrecognized arguments: MOUNTPOINT".
    """

    def parse_args(self, args=None, namespace=None):
        parsed, extra = self.parse_known_args(args, namespace)
        if (
            len(extra) == 1
            and not extra[0].startswith("-")
            and getattr(parsed, "mountpoint", "") is None
        ):
            parsed.mountpoint, extra = extra[0], []
        if extra:
            self.error(f"unrecognized arguments: {' '.join(extra)}")
        return parsed


def _build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="kp-sync",
        description="Synchronize a KeePass database across trusted copies.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    config_group = parser.add_mutually_exclusive_group()
    config_group.add_argument(
        "--config", metavar="FILE", help="configuration file"
    )
    config_group.add_argument(
        "--profile", metavar="NAME", help="named configuration profile"
    )
    parser.add_argument(
        "--ui",
        choices=("auto", "tty", "gui", "none"),
        help="user interaction mode",
    )
    parser.add_argument(
        "--no-wait", action="store_true", help="return without waiting"
    )
    parser.add_argument(
        "--no-daemon",
        action="store_true",
        help="run the engine directly instead of using the daemon",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="show routine INFO messages on a terminal",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="show DEBUG messages explaining decisions (implies --verbose)",
    )

    subparsers = parser.add_subparsers(dest="command", metavar="COMMAND")
    for name, help_text in COMMANDS:
        command_parser = subparsers.add_parser(
            name, help=help_text, description=help_text
        )
        if name in {
            "sync",
            "resolve",
            "up",
            "down",
            "attach",
            "detach",
            "run",
            "eject",
        }:
            command_parser.add_argument(
                "--no-wait",
                action="store_true",
                default=argparse.SUPPRESS,
                help="return after the daemon accepts the request",
            )
        if name in {"sync", "resolve"}:
            command_parser.add_argument(
                "--no-daemon",
                action="store_true",
                default=argparse.SUPPRESS,
                help="run the engine directly instead of using the daemon",
            )
        if name == "sync":
            command_parser.add_argument(
                "--dry-run",
                action="store_true",
                help="classify copies without writing",
            )
            command_parser.add_argument(
                "--idle",
                action="store_true",
                help="the timer's idle sync: skipped while the cloud is "
                "clearly unreachable, and unreachable copies are not an "
                "error",
            )
        elif name == "gui":
            command_parser.add_argument(
                "--tray",
                action="store_true",
                help="start in the tray without showing the window",
            )
        elif name == "status":
            command_parser.add_argument(
                "--long", action="store_true", help="show full version hashes"
            )
            command_parser.add_argument(
                "--json", action="store_true", help="emit JSON"
            )
        elif name == "history":
            command_parser.add_argument(
                "--record-database",
                action="store_true",
                help=(
                    "open this machine's hub and record which database "
                    "the history belongs to (it is not modified)"
                ),
            )
            command_parser.add_argument(
                "--json",
                action="store_true",
                help="emit the history as JSON (not with --record-database)",
            )
        elif name == "cleanup":
            scope = command_parser.add_mutually_exclusive_group()
            scope.add_argument(
                "--store",
                metavar="NAME",
                help="select one configured baseline endpoint",
            )
            scope.add_argument(
                "--runtime",
                action="store_true",
                help="select only the runtime base cache",
            )
            command_parser.add_argument(
                "--apply",
                action="store_true",
                help="delete previewed obsolete bases in an explicit scope",
            )
            command_parser.add_argument(
                "--confirm-writers-paused",
                action="store_true",
                help="confirm other shared-history writers remain paused",
            )
            command_parser.add_argument(
                "--json",
                action="store_true",
                help="emit the preview or applied report as JSON (default)",
            )
        elif name == "repair-history":
            command_parser.add_argument(
                "--apply",
                action="store_true",
                help="restore bases and remove versions whose base is lost",
            )
            command_parser.add_argument(
                "--confirm-writers-paused",
                action="store_true",
                help="confirm other shared-history writers remain paused",
            )
            command_parser.add_argument(
                "--json",
                action="store_true",
                help="emit the preview or applied report as JSON (default)",
            )
        elif name == "retire-session":
            command_parser.add_argument(
                "--identity",
                metavar="IDENTITY",
                help="preview or select one exact session identity",
            )
            command_parser.add_argument(
                "--confirm",
                metavar="IDENTITY",
                help="confirm retirement of this exact identity",
            )
            command_parser.add_argument(
                "--json",
                action="store_true",
                help="print the preview as JSON (not with --confirm)",
            )
        elif name == "end-session":
            command_parser.add_argument(
                "session_id", metavar="ID", help="the session's 8-hex ID"
            )
        elif name == "restore":
            source = command_parser.add_mutually_exclusive_group(required=True)
            source.add_argument(
                "--version", dest="restore_version", metavar="SHA"
            )
            source.add_argument(
                "--backup", dest="restore_backup", metavar="NAME"
            )
            source.add_argument("--file", dest="restore_file", metavar="PATH")
            mode = command_parser.add_mutually_exclusive_group()
            mode.add_argument(
                "--merge",
                dest="restore_mode",
                action="store_const",
                const="merge",
                help=(
                    "merge selected old content into the current "
                    "database (default)"
                ),
            )
            mode.add_argument(
                "--replace",
                dest="restore_mode",
                action="store_const",
                const="replace",
                help="replace current content with the selected database",
            )
            command_parser.set_defaults(restore_mode="merge")
            command_parser.add_argument("--dry-run", action="store_true")
        elif name == "doctor":
            command_parser.add_argument(
                "--history",
                action="store_true",
                help=(
                    "also read each history store (the cloud and attached "
                    "drives) and check it records this database"
                ),
            )
            command_parser.add_argument(
                "--self-test",
                action="store_true",
                help=(
                    "temporarily authorize a five-minute key for a "
                    "localhost SFTP round trip"
                ),
            )
            command_parser.add_argument(
                "--json", action="store_true", help="emit the checks as JSON"
            )
        elif name == "daemon":
            command_parser.add_argument("--foreground", action="store_true")
            command_parser.add_argument(
                "--debug",
                action="store_true",
                default=argparse.SUPPRESS,
                help="show DEBUG messages explaining decisions",
            )
        elif name == "session":
            command_parser.add_argument(
                "-w", action="store_true", help="mount read-write"
            )
            command_parser.add_argument(
                "--unconfined",
                action="store_true",
                help="serve without bwrap confinement (not recommended)",
            )
            command_parser.add_argument("target", metavar="[USER@]HOST[:PATH]")
        elif name == "drive-sync":
            command_parser.add_argument("event", choices=("up", "down"))
            command_parser.add_argument(
                "--mode",
                choices=("main", "secondary"),
                help="main: up/down; secondary: attach/detach (default: "
                "the profile's [drives] mode)",
            )
            command_parser.add_argument(
                "--drive-id", required=True, metavar="SERIAL:FS_UUID"
            )
            command_parser.add_argument(
                "--reason",
                choices=(
                    "mounted",
                    "login",
                    "unmounted",
                    "logout",
                    "stopped",
                    "resealed",
                    "recovered",
                ),
                help="why the caller reports it, from boundvault",
            )
            command_parser.add_argument("mountpoint", nargs="?")
        elif name == "drive-setup":
            command_parser.add_argument(
                "mountpoint", help="where the key drive is mounted"
            )
            command_parser.add_argument(
                "name", help="udevmon device name, e.g. key-daily"
            )
            command_parser.add_argument(
                "--rclone",
                action="store_true",
                help="the drive also carries rclone credentials",
            )
            command_parser.add_argument(
                "--key-file",
                action="store_true",
                help="with boundvault: the drive also brings the key that "
                "opens an encrypted key file",
            )
            command_parser.add_argument(
                "--bundle",
                action="append",
                default=[],
                metavar="NAME",
                help="with boundvault: an existing bundle that the drive "
                "carries (repeatable)",
            )
            command_parser.add_argument(
                "--action",
                dest="action_name",
                metavar="NAME",
                help="with boundvault: the name by which drives call this "
                "profile (default: the one it has here, else kp-sync)",
            )
            command_parser.add_argument(
                "--udevmon",
                action="store_true",
                help="register the drive with udevmon even if boundvault "
                "is installed",
            )
            command_parser.add_argument(
                "--seal-only",
                action="store_true",
                help="with boundvault: only seal the drive, for use on "
                "other computers; change nothing else here",
            )
            command_parser.add_argument(
                "--dry-run",
                action="store_true",
                help="show what would be done, change nothing",
            )
            command_parser.add_argument(
                "--json",
                action="store_true",
                help="with --dry-run: emit the plan as JSON",
            )
        elif name == "key-file":
            command_parser.add_argument(
                "action",
                choices=("encrypt",),
                help="encrypt: keep this profile's key file encrypted here "
                "and use it from there; the original is not deleted",
            )
            command_parser.add_argument(
                "mountpoint", help="where the key drive is mounted"
            )
            command_parser.add_argument(
                "--file",
                metavar="PATH",
                help="the encrypted file (default: "
                "~/.config/kp-sync/PROFILE.key.age)",
            )
            command_parser.add_argument(
                "--unlocking-key",
                metavar="NAME",
                help="boundvault's key that opens it, if there are several",
            )
            command_parser.add_argument(
                "--dry-run",
                action="store_true",
                help="show what would be done, change nothing",
            )
            command_parser.add_argument(
                "--yes", action="store_true", help="do not ask"
            )
        elif name == "setup":
            command_parser.add_argument(
                "host", metavar="HOST", help="profile name, normally the host"
            )
            hub = command_parser.add_mutually_exclusive_group()
            hub.add_argument(
                "--hub",
                metavar="PATH",
                help="persistent hub (.kdbx) on an encrypted disk",
            )
            hub.add_argument(
                "--runtime-hub",
                action="store_true",
                help="hub in RAM, as on a main laptop",
            )
            key = command_parser.add_mutually_exclusive_group()
            key.add_argument(
                "--key-file", metavar="PATH", help="the database's key file"
            )
            key.add_argument(
                "--no-key-file",
                action="store_true",
                help="the database has no key file: its password opens it",
            )
            key.add_argument(
                "--new-key-file",
                metavar="MOUNTPOINT",
                help="for a new database: make a key file, kept encrypted "
                "here and opened by the key drive mounted there "
                "(boundvault); needs --key-backup",
            )
            command_parser.add_argument(
                "--key-backup",
                metavar="PATH",
                help="where the new key file's readable backup is saved: "
                "another disk, not this computer nor the key drive",
            )
            command_parser.add_argument(
                "--unlocking-key",
                metavar="NAME",
                help="boundvault's key that opens it, if there are several",
            )
            for option, metavar, text in (
                ("--remote", "REMOTE", "rclone cloud remote, e.g. Drive:kp"),
                (
                    "--rclone-config",
                    "PATH",
                    "rclone configuration a credentials provider publishes",
                ),
                ("--drive-dir", "NAME", "database folder on key drives (kp)"),
                (
                    "--history-dir",
                    "NAME",
                    "history folder on drives and cloud (kp-sync)",
                ),
                ("--alias", "NAME", "also complete this alias, e.g. kps"),
            ):
                command_parser.add_argument(option, metavar=metavar, help=text)
            command_parser.add_argument(
                "--drive",
                action="append",
                default=[],
                metavar="MOUNT=NAME",
                help="set up the key drive mounted at MOUNT as udevmon "
                "device NAME (repeatable)",
            )
            command_parser.add_argument(
                "--no-desktop",
                action="store_true",
                help="do not install desktop entries",
            )
            command_parser.add_argument(
                "--dry-run",
                action="store_true",
                help="show the plan, change nothing",
            )
            command_parser.add_argument(
                "--yes",
                action="store_true",
                help="do not ask before starting (needed without a terminal)",
            )
        elif name == "upgrade":
            command_parser.add_argument(
                "version",
                metavar="VERSION",
                nargs="?",
                help="X.Y.Z (default: the newest final release)",
            )
            command_parser.add_argument(
                "--check",
                action="store_true",
                help="show the versions and what would refuse the upgrade, "
                "change nothing",
            )
            command_parser.add_argument(
                "--yes",
                action="store_true",
                help="do not ask before starting (needed without a terminal)",
            )
            command_parser.add_argument(
                "--sha256",
                metavar="HEX",
                help="required SHA-256 of the wheel, from another source",
            )
            command_parser.add_argument(
                "--json",
                action="store_true",
                help="with --check: emit the upgrade decision as JSON",
            )
        elif name == "post-install":
            # From upgrade: the triggers it stopped.
            command_parser.add_argument(
                "--start",
                metavar="UNIT",
                action="append",
                default=[],
                help=argparse.SUPPRESS,
            )
            # From upgrade: the descriptor of the lock it holds.
            command_parser.add_argument(
                "--upgrade-lock",
                metavar="FD",
                type=int,
                help=argparse.SUPPRESS,
            )
        elif name == "completion":
            command_parser.add_argument(
                "action", choices=("install",), help="what to do"
            )
            command_parser.add_argument(
                "--alias",
                action="append",
                default=[],
                metavar="NAME",
                help="also complete this alias of kp-sync --profile HOST "
                "(repeatable), e.g. kps",
            )
            command_parser.add_argument(
                "--dry-run",
                action="store_true",
                help="show what would be written, change nothing",
            )
        elif name == "retire-copy":
            command_parser.add_argument(
                "copy",
                metavar="COPY",
                help="hub:ID, hub:HOST or cloud:REMOTE, or a machine's name",
            )
            command_parser.add_argument(
                "--confirm",
                metavar="IDENTITY",
                help="apply, confirming this exact identity",
            )
            command_parser.add_argument(
                "--json",
                action="store_true",
                help="without --confirm: emit the preview as JSON",
            )
        elif name == "drive-retire":
            command_parser.add_argument(
                "drive",
                metavar="DRIVE",
                help="udevmon or boundvault name, drives.aliases name or "
                "SERIAL:FS_UUID",
            )
            command_parser.add_argument(
                "--confirm",
                metavar="SERIAL:FS_UUID",
                help="apply, confirming this exact identity",
            )
            command_parser.add_argument(
                "--keep-device",
                action="store_true",
                help="set the udevmon device to ignore instead of removing",
            )
            command_parser.add_argument(
                "--last-history-drive",
                action="store_true",
                help="allow decommissioning the last key drive in history",
            )
            command_parser.add_argument(
                "--drop-bundle",
                action="append",
                default=[],
                metavar="NAME",
                help="also take this boundvault bundle off the drive "
                "(repeatable)",
            )
            command_parser.add_argument(
                "--keep-bundle",
                action="append",
                default=[],
                metavar="NAME",
                help="leave this boundvault bundle on the drive without "
                "asking (repeatable)",
            )
            command_parser.add_argument(
                "--action",
                dest="action_name",
                metavar="NAME",
                help="with boundvault: the action to take off the drive, if "
                "this computer does not know this profile's",
            )
            command_parser.add_argument(
                "--json",
                action="store_true",
                help="without --confirm: emit the preview as JSON",
            )
        elif name == "sftp-serve":
            command_parser.add_argument(
                "--diagnostic", action="store_true", help=argparse.SUPPRESS
            )
            command_parser.add_argument("session_id", metavar="ID")
        elif name in {"run", "up", "attach", "detach", "down", "eject"}:
            if name in {"run", "up"}:
                command_parser.add_argument("--app", metavar="NAME")
            if name == "run":
                command_parser.add_argument(
                    "--raise-existing",
                    action="store_true",
                    help="raise an already-running KeePassXC window",
                )
            if name != "run":
                command_parser.add_argument(
                    "--drive-id", metavar="SERIAL:FS_UUID"
                )
                command_parser.add_argument("mountpoint", nargs="?")
            if name in {"detach", "down"}:
                # From drive-sync: a drive still mounted has come back.
                command_parser.add_argument(
                    "--drive-event",
                    action="store_true",
                    help=argparse.SUPPRESS,
                )
            if name in {"up", "detach", "down"}:
                # From drive-sync, which validates it.
                command_parser.add_argument("--reason", help=argparse.SUPPRESS)
            if name == "run":
                command_parser.add_argument(
                    "app_args", nargs=argparse.REMAINDER
                )
        elif name == "relay":
            _add_relay_arguments(command_parser)
        elif name == "service":
            service_actions = command_parser.add_subparsers(
                dest="service_action",
                required=True,
                metavar="ACTION",
            )
            for action in (
                "start",
                "stop",
                "restart",
                "status",
                "enable",
                "disable",
                "install",
                "uninstall",
            ):
                action_parser = service_actions.add_parser(action)
                action_parser.add_argument(
                    "resource",
                    choices=(
                        ("ssh-session", "relay", "daemon", "relays", "gui")
                        if action in {"install", "uninstall"}
                        else ("ssh-session", "relay", "daemon")
                    ),
                )
                name_argument = action_parser.add_argument(
                    "name", metavar="NAME", nargs="?"
                )
                name_argument.completer = _service_name_completer
                if action in {"enable", "disable"}:
                    action_parser.add_argument(
                        "--now",
                        action="store_true",
                        help="also start or stop activation units",
                    )
                if action in {"install", "uninstall"}:
                    action_parser.add_argument(
                        "--desktop",
                        action="store_true",
                        help="also manage this profile's desktop entries",
                    )
                if action == "install":
                    action_parser.add_argument(
                        "--autostart",
                        action="store_true",
                        help="gui: also start it in the tray at login",
                    )
                if action == "uninstall":
                    action_parser.add_argument(
                        "--autostart-only",
                        action="store_true",
                        help="gui: remove only the login entry",
                    )

    internal_help = "Run a configured service owner (internal use only)"
    internal = subparsers.add_parser(
        "service-run", help=internal_help, description=internal_help
    )
    internal.add_argument("resource", choices=("ssh-session", "relay"))
    internal.add_argument("name")
    serve_help = "Run a configured relay in the foreground (internal use)"
    serve = subparsers.add_parser(
        "relay-serve", help=serve_help, description=serve_help
    )
    serve.add_argument("name")
    return parser


def _gui_entry_command(config, args) -> int:
    """``service install|uninstall gui``: the window's entries."""
    from kp_sync import desktop_entries
    from kp_sync.sessions.session import kp_sync_executable

    if args.service_action == "install":
        written = desktop_entries.install_gui(
            config,
            executable=kp_sync_executable(),
            kinds=("menu", "autostart") if args.autostart else ("menu",),
        )
        for path in written:
            info(f"wrote {path}")
        return 0
    removed = desktop_entries.uninstall_gui(
        config,
        kinds=(
            ("autostart",) if args.autostart_only else ("menu", "autostart")
        ),
    )
    for path in removed:
        info(f"removed {path}")
    if not removed:
        info("no entry of this profile's window was installed")
    return 0


def _relay_entry_command(config, action: str) -> int:
    """``service install|uninstall relays``: the autostart entry."""
    from kp_sync.desktop_entries import relay_entry_path, sync_relay_entry
    from kp_sync.sessions.session import kp_sync_executable

    if action == "uninstall":
        # Removing it is what the profile says with no autostart relay.
        config = dataclasses.replace(config, relays={})
    outcome = sync_relay_entry(config, executable=kp_sync_executable())
    path = relay_entry_path(config)
    info(
        {
            "written": f"wrote {path}",
            "removed": f"removed {path}",
            "absent": "no relay has autostart = true; no entry is needed",
        }[outcome]
    )
    return 0


def _add_relay_arguments(command_parser) -> None:
    actions = command_parser.add_subparsers(
        dest="relay_action", required=True, metavar="ACTION"
    )
    users = actions.add_parser("users", help="manage the relay users file")
    users.add_argument("users_action", choices=("add", "remove", "list"))
    users.add_argument("user", nargs="?", metavar="USER")
    chosen = users.add_mutually_exclusive_group()
    chosen.add_argument(
        "--relay", metavar="NAME", help="the users file of relay NAME"
    )
    chosen.add_argument("--file", metavar="PATH")
    cert = actions.add_parser(
        "cert", help="create a self-signed certificate for a relay"
    )
    cert.add_argument("name", metavar="NAME")
    source = cert.add_mutually_exclusive_group(required=True)
    source.add_argument("--hostname", help="create one for this host name")
    source.add_argument(
        "--import",
        dest="import_files",
        nargs=2,
        metavar=("CERT", "KEY"),
        help="copy an existing PEM certificate and its unencrypted key",
    )
    cert.add_argument(
        "--days", type=int, default=825, help="valid for (default: 825)"
    )
    cert.add_argument("--force", action="store_true")
    check = actions.add_parser(
        "check", help="probe a relay's host over ssh (contacts it)"
    )
    check.add_argument("name", metavar="NAME")
    actions.add_parser(
        "autostart",
        help="start the relays marked autostart (run at login)",
    )


def _service_name_completer(prefix, parsed_args, **_):
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            config = load_config(
                parsed_args.config, profile=parsed_args.profile
            )
    except (ConfigError, OSError, ValueError):
        return []
    services = {
        "ssh-session": config.ssh_sessions,
        "relay": config.relays,
    }.get(parsed_args.resource, {})
    return [name for name in services if name.startswith(prefix)]


# Commands run by services, hooks and forced SSH commands. Their INFO
# messages are re-logged by the caller, so they are never hidden.
_LOGGING_COMMANDS = {
    "daemon",
    "service-run",
    "relay-serve",
    "sftp-serve",
    "drive-sync",
}


def _configure_logging(args) -> None:
    from kp_sync import log

    log.configure(
        verbose=args.verbose,
        debug=args.debug,
        interactive=(
            args.command not in _LOGGING_COMMANDS and _stderr_is_terminal()
        ),
    )


def _doctor_record(check) -> dict:
    """A check as JSON: ``name``, ``level`` (ok, warning or error)."""
    if check.message.startswith("WARNING:"):
        level = "warning"
        message = check.message.removeprefix("WARNING:").lstrip()
    else:
        level = "ok" if check.ok else "error"
        message = check.message
    return {"name": check.name, "level": level, "message": message}


def _doctor_line(check) -> str:
    """``NAME: OK|WARNING|ERROR: MESSAGE``, a warning labelled once."""
    if check.message.startswith("WARNING:"):
        message = check.message.removeprefix("WARNING:").lstrip()
        return f"{check.name}: WARNING: {message}"
    return f"{check.name}: {'OK' if check.ok else 'ERROR'}: {check.message}"


def _stderr_is_terminal() -> bool:
    try:
        return sys.stderr.isatty()
    except (AttributeError, ValueError):
        return False


_nested = threading.local()


def _ask_bundle(bundle: dict) -> bool:
    """Ask on the terminal whether a bundle leaves a retired drive."""
    from kp_sync.drive_unsealing import readers

    try:
        answer = input(
            f"Take bundle {bundle['name']} (readable on {readers(bundle)}) "
            "off the drive too? [y/N] "
        )
    except EOFError:
        return False
    return answer.strip().lower() in {"y", "yes"}


def _ask_which(question: str, count: int) -> int | None:
    """Ask for a yes, or which of several; ``None`` for no."""
    hint = "[y/N]" if count == 1 else f"[1-{count}, Enter for none]"
    try:
        answer = input(f"{question} {hint} ").strip().lower()
    except EOFError:
        return None
    if count == 1:
        return 0 if answer in {"y", "yes"} else None
    if answer.isascii() and answer.isdecimal() and 1 <= int(answer) <= count:
        return int(answer) - 1
    return None


def _move_drive(config, what: str, drive) -> None:
    """Have the daemon detach or attach a drive that stays mounted."""
    from kp_sync.daemon.client import Client

    fields = {"drive_id": drive.identity}
    command = what
    if what == "attach":
        fields["mountpoint"] = str(drive.mountpoint)
        if drive.mode == "main":
            # Attaches only, and its departure still ends the session.
            command, fields["reason"] = "up", "recovered"
    Client(config).request(command, wait=True, **fields)


def _submit_nested(argv: Sequence[str]) -> int:
    """Run a command submitted by a hook with the hook's logging."""
    _nested.active = True
    try:
        return main(argv)
    finally:
        _nested.active = False


#: The daemon's exit status for a profile it cannot load (sysexits'
#: EX_CONFIG); its unit does not restart it for that.
EXIT_CONFIG = 78

#: The exit status of an interrupted command (128 + SIGINT).
EXIT_INTERRUPTED = 130

#: What an operation raises when it cannot be done: every error class
#: of kp-sync that reaches the command line derives from one of these.
_OPERATIONAL_ERRORS = (OSError, RuntimeError, ValueError)


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments and execute the selected command.

    Returns the command's exit status. Commands use the daemon unless
    ``--no-daemon`` selects in-process sync.
    """
    if argv is None:
        # The process is kp-sync's own, whatever it runs: the daemon, a
        # window or dialog, a relay or a single command.
        memory_dumps.forbid()
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments[:1] == ["gui-dialog"]:
        # Hidden helper of the qt backend: no profile, no logging setup.
        from kp_sync.gui.dialog import main as dialog_main

        return dialog_main(arguments[1:])
    parser = _build_parser()
    argcomplete.autocomplete(parser, always_complete_options=False)
    args = parser.parse_args(argv)
    if getattr(_nested, "active", False):
        return _dispatch(parser, args)
    from kp_sync import log

    previous = log.settings()
    _configure_logging(args)
    try:
        return _dispatch(parser, args)
    except KeyboardInterrupt:
        error("interrupted")
        return EXIT_INTERRUPTED
    finally:
        log.restore_settings(previous)


def _dispatch(parser: argparse.ArgumentParser, args) -> int:
    if args.command == "setup":
        from kp_sync.setup_host import setup

        if args.profile or args.config:
            error("setup takes the profile as HOST, not --profile/--config")
            return 2
        try:
            return setup(
                args.host,
                hub=args.hub,
                runtime_hub=args.runtime_hub,
                key_file=args.key_file,
                no_key_file=args.no_key_file,
                new_key_file=args.new_key_file,
                key_backup=args.key_backup,
                unlocking_key=args.unlocking_key,
                remote=args.remote,
                rclone_config=args.rclone_config,
                drive_dir=args.drive_dir,
                history_dir=args.history_dir,
                drives=args.drive,
                alias=args.alias,
                desktop=not args.no_desktop,
                dry_run=args.dry_run,
                yes=args.yes,
                interactive=sys.stdin.isatty() and sys.stdout.isatty(),
            )
        except _OPERATIONAL_ERRORS as exc:
            error(str(exc))
            return 1
    if args.command == "completion":
        from kp_sync.completion import install

        try:
            return install(aliases=args.alias, dry_run=args.dry_run)
        except (OSError, ValueError) as exc:
            error(str(exc))
            return 1
    if args.command in {"upgrade", "post-install"}:
        from kp_sync.upgrade import post_install, upgrade

        if args.command == "upgrade" and args.json and not args.check:
            error("--json requires --check")
            return 2
        try:
            config = load_config(args.config, profile=args.profile)
            if args.command == "post-install":
                return post_install(
                    config, start=args.start, upgrade_lock=args.upgrade_lock
                )
            return upgrade(
                config,
                args.version,
                check=args.check,
                yes=args.yes,
                sha256=args.sha256,
                interactive=sys.stdin.isatty() and sys.stdout.isatty(),
                json_output=args.json,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            error(str(exc))
            return 1
    if args.command == "keepassxc-disconnect":
        try:
            from kp_sync.keepassxc import disconnect

            disconnect(load_config(args.config, profile=args.profile))
            print(
                "Local KeePassXC pairing removed. Revoke its connection "
                "in KeePassXC to remove remote authorization."
            )
            return 0
        except (OSError, RuntimeError, ValueError) as exc:
            error(str(exc))
            return 1
    if args.command == "drive-sync":
        try:
            from kp_sync.drive_sync import drive_sync

            mode = args.mode
            if mode is None:
                mode = load_config(args.config, profile=args.profile).drives[
                    "mode"
                ]
            return drive_sync(
                args.event,
                mode,
                args.drive_id,
                args.mountpoint,
                profile=args.profile,
                config=args.config,
                submit=_submit_nested,
                reason=args.reason,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            error(str(exc))
            return 1
    if args.command == "drive-setup":
        from kp_sync.drive_setup import preview, setup

        if args.json and not args.dry_run:
            error("--json requires --dry-run")
            return 2
        try:
            config = load_config(args.config, profile=args.profile)
            if args.json:
                print(
                    json.dumps(
                        preview(
                            config,
                            args.mountpoint,
                            args.name,
                            rclone=args.rclone,
                            key_file=args.key_file,
                            bundles=tuple(args.bundle),
                            force_udevmon=args.udevmon,
                            seal_only=args.seal_only,
                            action=args.action_name,
                        ),
                        sort_keys=True,
                    )
                )
                return 0

            def enrol(identity: str) -> dict:
                run_directory = ensure_run_dir(config.profile)
                return SyncEngine(
                    config,
                    endpoints_from_config(config, run_directory),
                    run_directory=run_directory,
                ).enrol_drive(identity)

            return setup(
                config,
                args.mountpoint,
                args.name,
                rclone=args.rclone,
                key_file=args.key_file,
                bundles=tuple(args.bundle),
                force_udevmon=args.udevmon,
                seal_only=args.seal_only,
                action=args.action_name,
                dry_run=args.dry_run,
                enrol=enrol,
                ask=_ask_which if sys.stdin.isatty() else None,
            )
        except _OPERATIONAL_ERRORS as exc:
            error(str(exc))
            return 1
    if args.command == "key-file":
        from kp_sync import locked_key

        try:
            return locked_key.encrypt(
                load_config(args.config, profile=args.profile),
                args.mountpoint,
                file=args.file,
                unlocking_key=args.unlocking_key,
                dry_run=args.dry_run,
                yes=args.yes,
                ask=_ask_which if sys.stdin.isatty() else None,
            )
        except _OPERATIONAL_ERRORS as exc:
            error(str(exc))
            return 1
    if args.command == "retire-copy":
        from kp_sync.retire_copy import retire

        if args.json and args.confirm is not None:
            error("--json is for the preview, not with --confirm")
            return 2
        try:
            config = load_config(args.config, profile=args.profile)
            run_directory = ensure_run_dir(config.profile)
            engine = SyncEngine(
                config,
                endpoints_from_config(config, run_directory),
                run_directory=run_directory,
            )
            if args.json:
                report = engine.copy_retire_preview(args.copy)
                print(json.dumps(report, sort_keys=True))
                return 1 if report["blockers"] else 0
            return retire(engine, args.copy, confirm=args.confirm)
        except (
            ConfigError,
            OSError,
            StateError,
            SyncError,
            RuntimeError,
            ValueError,
        ) as exc:
            error(str(exc))
            return 1
    if args.command == "drive-retire":
        from kp_sync.drive_retire import (
            DriveRetireError,
            retire,
            retire_preview,
        )

        if args.json and args.confirm is not None:
            error("--json is for the preview, not with --confirm")
            return 2
        try:
            config = load_config(args.config, profile=args.profile)
            run_directory = ensure_run_dir(config.profile)
            engine = SyncEngine(
                config,
                endpoints_from_config(config, run_directory),
                run_directory=run_directory,
            )
            if args.json:
                report = retire_preview(
                    config,
                    engine,
                    args.drive,
                    keep_device=args.keep_device,
                    action=args.action_name,
                )
                print(json.dumps(report, sort_keys=True))
                return 1 if report["blockers"] else 0
            return retire(
                config,
                engine,
                args.drive,
                confirm=args.confirm,
                keep_device=args.keep_device,
                last_history_drive=args.last_history_drive,
                action=args.action_name,
                drop_bundles=tuple(args.drop_bundle),
                keep_bundles=tuple(args.keep_bundle),
                ask=_ask_bundle if sys.stdin.isatty() else None,
                daemon=lambda what, drive: _move_drive(config, what, drive),
            )
        except (
            ConfigError,
            DriveRetireError,
            OSError,
            StateError,
            SyncError,
            RuntimeError,
            ValueError,
        ) as exc:
            error(str(exc))
            return 1
    daemon_commands = {"run", "up", "attach", "detach", "down", "eject"}
    if (
        args.command in {"daemon", "doctor"} | daemon_commands
        or (args.command == "restore" and not args.no_daemon)
        or (args.command in {"sync", "resolve"} and not args.no_daemon)
    ):
        try:
            try:
                config = load_config(args.config, profile=args.profile)
            except ConfigError as exc:
                if args.command != "daemon":
                    raise
                error(str(exc))
                # Not restarted by systemd (RestartPreventExitStatus):
                # the profile stays unreadable until someone edits it.
                return EXIT_CONFIG
            if args.command == "daemon":
                from kp_sync.daemon.server import run

                run(config)
                return 0
            if args.command == "doctor":
                from kp_sync.integration import doctor

                checks = doctor(
                    config, self_test=args.self_test, history=args.history
                )
                ok = all(check.ok for check in checks)
                if args.json:
                    print(
                        json.dumps(
                            {
                                "ok": ok,
                                "checks": [
                                    _doctor_record(check) for check in checks
                                ],
                            },
                            sort_keys=True,
                        )
                    )
                else:
                    for check in checks:
                        print(_doctor_line(check))
                return 0 if ok else 1
            from kp_sync.daemon.client import Client, ClientError

            idle = args.command == "sync" and getattr(args, "idle", False)
            if idle:
                from kp_sync import idle as idle_sync

                run_directory = ensure_run_dir(config.profile)
                skipped = idle_sync.skip_reason(config, run_directory)
                if skipped is not None:
                    info(skipped)
                    return 0
            fields = {}
            for name in ("mountpoint", "drive_id", "app", "dry_run"):
                value = getattr(args, name, None)
                if value is not None:
                    fields[name] = value
            if "mountpoint" in fields:
                fields["mountpoint"] = _absolute(fields["mountpoint"])
            if args.command == "restore":
                source_kind, source_value = _restore_source(args)
                if source_kind == "file":
                    source_value = _absolute(source_value)
                fields.update(
                    source_kind=source_kind,
                    source_value=source_value,
                    restore_mode=args.restore_mode,
                )
            if args.command in {"run", "up"}:
                app_args = getattr(args, "app_args", [])
                fields["args"] = (
                    app_args[1:] if app_args[:1] == ["--"] else app_args
                )
                fields["interactive"] = bool(
                    sys.stdin.isatty()
                    or getattr(args, "raise_existing", False)
                )
            if getattr(args, "drive_event", False):
                fields["drive_event"] = True
            reason = getattr(args, "reason", None)
            if reason:
                fields["reason"] = reason

            def submit(**fields):
                return Client(config).request(
                    args.command,
                    wait=not (
                        args.no_wait
                        or args.command in {"up", "attach", "detach", "down"}
                    ),
                    ui=args.ui or config.ui["mode"],
                    **fields,
                )

            try:
                result = submit(**fields)
            except ClientError as exc:
                # A daemon from before the field refuses the request
                # without acting on it; it must still see the drive go.
                if (
                    not {"drive_event", "reason"} & set(fields)
                    or str(exc) != "unknown request field"
                ):
                    raise
                if args.command != "up" and reason not in {None, "logout"}:
                    # It would take a drive that stays for one gone.
                    info(f"the running daemon does not know {reason!r}")
                    return 0
                fields.pop("drive_event", None)
                fields.pop("reason", None)
                result = submit(**fields)
            _print_result(result, config, daemon=True)
            if idle:
                idle_sync.record_run(run_directory)
            if result.get("pending"):
                return 3
            if idle:
                return 0  # unreachable copies: retried by the next run
            if result.get("missing") or result.get("action") == "unavailable":
                return 4
            return 0
        except (OSError, RuntimeError, ValueError) as exc:
            error(str(exc))
            return 1
    if args.command == "service":
        try:
            if getattr(args, "autostart", False) or getattr(
                args, "autostart_only", False
            ):
                if args.resource != "gui":
                    raise ValueError("--autostart applies only to gui")
            if args.resource == "gui":
                # PLAN 38: the window's menu and login entries.
                if args.name is not None or getattr(args, "desktop", False):
                    raise ValueError("gui takes no NAME or --desktop")
                config = load_config(args.config, profile=args.profile)
                return _gui_entry_command(config, args)
            if args.resource == "relays":
                # PLAN 39: the relays' autostart entry.
                if args.name is not None or getattr(args, "desktop", False):
                    raise ValueError("relays takes no NAME or --desktop")
                config = load_config(args.config, profile=args.profile)
                return _relay_entry_command(config, args.service_action)
            if (args.resource == "daemon") != (args.name is None):
                raise ValueError(
                    "daemon takes no NAME; named services require NAME"
                )
            if (
                args.service_action
                in {"restart", "enable", "disable", "install", "uninstall"}
                and args.resource != "daemon"
            ):
                raise ValueError(
                    f"{args.service_action} is supported only for daemon"
                )
            config = load_config(args.config, profile=args.profile)
            from kp_sync.services import manage_daemon_service, manage_service

            if args.resource == "daemon":
                if args.service_action in {
                    "enable",
                    "disable",
                    "install",
                    "uninstall",
                }:
                    return manage_daemon_service(
                        config,
                        args.service_action,
                        now=getattr(args, "now", False),
                        desktop=getattr(args, "desktop", False),
                    )
                return manage_daemon_service(config, args.service_action)

            return manage_service(
                config,
                args.service_action,
                args.resource,
                args.name,
            )
        except (ConfigError, OSError, RuntimeError, ValueError) as exc:
            error(str(exc))
            return 1
    if args.command == "service-run":
        try:
            config = load_config(args.config, profile=args.profile)
            from kp_sync.services import run_service

            return run_service(config, args.resource, args.name)
        except (ConfigError, OSError, RuntimeError, ValueError) as exc:
            error(str(exc))
            return 1
    if args.command == "history":
        try:
            if args.record_database and args.json:
                raise ValueError("--json does not apply to --record-database")
            config = load_config(args.config, profile=args.profile)
            if args.record_database:
                from kp_sync.record_database import (
                    incomplete,
                    record_database,
                    record_text,
                )

                run_directory = ensure_run_dir(config.profile)
                report = record_database(
                    SyncEngine(
                        config,
                        endpoints_from_config(
                            config, run_directory, remove_stale_drives=False
                        ),
                        run_directory=run_directory,
                        ui=create_ui(
                            args.ui or config.ui["mode"],
                            timeout=config.ui["dialog_timeout"],
                            gui=config.ui["gui"],
                        ),
                    )
                )
                print(record_text(report), end="")
                return 3 if incomplete(report) else 0
            if args.json:
                from kp_sync.history_command import history_data

                print(json.dumps(history_data(config), sort_keys=True))
                return 0
            from kp_sync.history_command import history_text

            print(history_text(config), end="")
            return 0
        except (
            ConfigError,
            OSError,
            RuntimeError,
            ValueError,
            StateError,
        ) as exc:
            error(str(exc))
            return 1
    if args.command == "cleanup":
        if args.apply and not (args.store or args.runtime):
            error("--apply requires --store NAME or --runtime")
            return 2
        if args.apply and args.store and not args.confirm_writers_paused:
            error("shared cleanup requires --confirm-writers-paused")
            return 2
        try:
            from kp_sync.cleanup import cleanup

            config = load_config(args.config, profile=args.profile)
            report = cleanup(
                config,
                store_name=args.store,
                runtime_only=args.runtime,
                apply=args.apply,
                writers_paused=args.confirm_writers_paused,
            )
            print(json.dumps(report, sort_keys=True))
            return 1 if report["errors"] else 0
        except (OSError, RuntimeError, ValueError) as exc:
            error(str(exc))
            return 1
    if args.command == "repair-history":
        if args.apply and not args.confirm_writers_paused:
            error("repair-history --apply requires --confirm-writers-paused")
            return 2
        try:
            from kp_sync.repair import repair_history

            config = load_config(args.config, profile=args.profile)
            report = repair_history(
                config,
                apply=args.apply,
                writers_paused=args.confirm_writers_paused,
            )
            print(json.dumps(report, sort_keys=True))
            return 0
        except (OSError, RuntimeError, ValueError, StateError) as exc:
            error(str(exc))
            return 1
    if args.command == "end-session":
        from kp_sync.sessions.session import end_session

        try:
            config = load_config(args.config, profile=args.profile)
            info(
                end_session(
                    config,
                    args.session_id,
                    run_directory=ensure_run_dir(config.profile),
                )
            )
            return 0
        except _OPERATIONAL_ERRORS as exc:
            error(str(exc))
            return 1
    if args.command == "retire-session":
        if args.json and args.confirm is not None:
            error("--json previews; it cannot be used with --confirm")
            return 2
        if args.confirm is not None:
            if not args.identity:
                error("--confirm requires --identity")
                return 2
            if args.confirm != args.identity:
                error("--confirm must exactly match --identity")
                return 2
        try:
            config = load_config(args.config, profile=args.profile)
            run_directory = ensure_run_dir(config.profile)
            engine = SyncEngine(
                config,
                endpoints_from_config(config, run_directory),
                run_directory=run_directory,
            )
            if args.confirm is not None:
                result = engine.retire_session(
                    args.identity, owner_confirmation=True
                )
                print(json.dumps(result, sort_keys=True))
                outcomes = result["shared_stores"]
                if (
                    result["publication_error"]
                    or not outcomes
                    or any(
                        status == "unavailable"
                        or status == "awaiting publication"
                        or status.startswith("failed:")
                        for status in outcomes.values()
                    )
                ):
                    return 3
                return 0
            report = engine.session_retirement_preview(args.identity)
            if args.json:
                print(json.dumps(report, sort_keys=True))
                return 0
            preview = report["candidates"]
            for name, result in report["shared_stores"].items():
                if result == "unavailable":
                    print(
                        f"Shared store {name}: unavailable; preview may "
                        "omit records from that store."
                    )
            if not preview:
                print(
                    "No matching legacy session records in available history."
                )
            for candidate in preview:
                status = (
                    "requires exact owner confirmation"
                    if candidate["eligible"]
                    else "blocked"
                )
                print(
                    f"{candidate['identity']}: {status}; "
                    f"{candidate['reason']}"
                )
            return 0
        except (
            ConfigError,
            OSError,
            StateError,
            SyncError,
            RuntimeError,
            ValueError,
        ) as exc:
            error(str(exc))
            return 1
    if args.command == "sync" and getattr(args, "idle", False):
        error("--idle runs through the daemon; drop --no-daemon")
        return 2
    if args.command in {"sync", "status", "resolve", "restore"}:
        try:
            config = load_config(args.config, profile=args.profile)
            run_directory = ensure_run_dir(config.profile)
            ui = create_ui(
                args.ui or config.ui["mode"],
                timeout=config.ui["dialog_timeout"],
                gui=config.ui["gui"],
            )
            engine = SyncEngine(
                config,
                (
                    endpoints_from_config(config, run_directory)
                    if args.command != "status"
                    else ()
                ),
                run_directory=run_directory,
                ui=ui,
            )
            result = (
                engine.status()
                if args.command == "status"
                else (
                    engine.restore(
                        *_restore_source(args),
                        mode=args.restore_mode,
                        dry_run=args.dry_run,
                    )
                    if args.command == "restore"
                    else engine.sync(dry_run=getattr(args, "dry_run", False))
                )
            )
            if (
                args.command == "status"
                and (run_directory / "control.sock").exists()
            ):
                from kp_sync.daemon.client import Client, DaemonUnavailable

                try:
                    # Query the socket checked above, not a new path.
                    result_dict = Client(
                        config, directory=run_directory
                    ).request("status", activate=False)
                except DaemonUnavailable:

                    info("daemon is not running; reporting cached status")
                    result_dict = result.to_dict()
            else:
                result_dict = result.to_dict()
            status_versions = (
                HistoryState.load(run_directory / "state.json").versions
                if args.command == "status" and not args.json
                else ()
            )
        except _OPERATIONAL_ERRORS as exc:
            error(str(exc))
            return 1
        if args.command == "status" and args.json:
            print(json.dumps(result_dict, sort_keys=True))
        elif args.command == "status":
            from kp_sync.drive_names import name_drives

            _print_status(
                {
                    **result_dict,
                    "copies": name_drives(result_dict.get("copies") or {}),
                },
                long=args.long,
                versions=status_versions,
            )
        else:
            _print_result(result.to_dict(), config)
        if args.command == "status":
            return 10 if result_dict["action"] != "unchanged" else 0
        if result.pending:
            return 3
        if result.missing or result.action == "unavailable":
            return 4
        return 0
    if args.command == "sftp-serve":
        from kp_sync.sessions.sftp_serve import serve

        return serve(args.profile, args.session_id, diagnostic=args.diagnostic)
    if args.command == "session":
        try:
            from kp_sync.sessions.session import run_session

            config = load_config(args.config, profile=args.profile)
            return run_session(
                config,
                args.target,
                mode="rw" if args.w else None,
                unconfined=args.unconfined,
                ui=args.ui,
            )
        except (ConfigError, OSError, RuntimeError, ValueError) as exc:
            error(str(exc))
            return 1
    if args.command in {"relay", "relay-serve"}:
        try:
            config = load_config(args.config, profile=args.profile)
            if args.command == "relay-serve":
                from kp_sync.relay.service import run_relay

                return run_relay(config, args.name)
            from kp_sync.relay import commands

            if args.relay_action == "users":
                return commands.users_command(
                    config,
                    args.users_action,
                    args.user,
                    args.file,
                    relay=args.relay,
                )
            if args.relay_action == "cert" and args.import_files:
                return commands.import_command(
                    config, args.name, *args.import_files, force=args.force
                )
            if args.relay_action == "cert":
                return commands.cert_command(
                    config,
                    args.name,
                    args.hostname,
                    days=args.days,
                    force=args.force,
                )
            if args.relay_action == "autostart":
                return commands.autostart_command(config)
            return commands.check_command(config, args.name)
        except (ConfigError, OSError, RuntimeError, ValueError) as exc:
            error(str(exc))
            return 1
    if args.command == "gui":
        import importlib.util

        try:
            config = load_config(args.config, profile=args.profile)
            run_directory = ensure_run_dir(config.profile)
        except _OPERATIONAL_ERRORS as exc:
            error(str(exc))
            return 1
        if importlib.util.find_spec("PySide6") is None:
            error(
                "the window needs PySide6; install the gui extra "
                "(pip install 'kp-sync[gui]')"
            )
            return 1
        try:
            from kp_sync.gui.app import run as run_gui
        except ImportError as exc:
            # Also a system library that PySide6 needs.
            from kp_sync.gui.start import show_failure

            show_failure(f"It cannot be loaded: {exc}")
            return 1

        return run_gui(config, run_directory, tray=args.tray)
    if args.command == "forget":
        try:
            config = load_config(args.config, profile=args.profile)
            forgotten = CredentialProvider(config).forget_all()
        except _OPERATIONAL_ERRORS as exc:
            error(str(exc))
            return 1
        print(
            "cached passwords forgotten" if forgotten else "no cached password"
        )
        return 0
    if args.command is None:
        parser.print_help()
        return 2
    parser.error("not implemented yet")


def _print_result(result, config, *, daemon=False):
    from kp_sync.log import info

    output = info if daemon else print
    action = result.get("action", "completed")
    current = result.get("current") or "no known version"
    restored = result.get("restored")
    rewrites = set()
    if restored and action == "would restore":
        # The copies still hold the current version: name the chosen
        # one, and what each copy would become.
        output(f"would restore: {restored} (current: {current})")
        rewrites = set(result.get("changed") or ())
    elif restored and action == "committed":
        output(f"committed: {current} (restored from {restored})")
    else:
        output(f"{action}: {current}")
    for identity, classification in sorted(
        result.get("classifications", {}).items()
    ):
        if identity in rewrites:
            classification = "would be rewritten"
        output(f"  {copy_label(config, identity)}: {classification}")
    if result.get("pending"):
        output(f"  pending: {result['pending']}")
    if result.get("missing"):
        output(f"  unreachable: {', '.join(result['missing'])}")


def _print_status(result, *, long=False, versions=()):
    copies = result.get("copies", {})
    sessions = result.get("sessions", {})
    summary = result.get("summary", {})
    hashes = set(versions)
    hashes.update(
        item["version"]
        for item in (*copies.values(), *sessions.values())
        if item.get("version")
    )
    if result.get("current"):
        hashes.add(result["current"])

    def display(value):
        if long or not value:
            return value
        length = 12
        while length < len(value) and any(
            other != value and other.startswith(value[:length])
            for other in hashes
        ):
            length += 1
        return value[:length]

    persistent = {
        identity: copy
        for identity, copy in copies.items()
        if copy.get("kind") != "session"
    }
    unfinished = sum(
        item.get("lifecycle") in {"live", "unfinished"}
        for item in sessions.values()
    )
    print(
        f"{result.get('action', 'unchanged')}: "
        f"{display(result.get('current')) or 'no known version'}"
    )
    print("Cached history only; endpoints were not probed.")
    for note in result.get("notes") or ():
        print(f"Note: {note}.")
    newer = result.get("newer_history")
    if isinstance(newer, dict) and newer.get("message"):
        print(
            f"Problem: the last synchronization ({str(newer.get('at'))[:16]}"
            f") stopped: {newer['message']}."
        )
    pending_decisions = summary.get(
        "pending_decisions", len(result.get("decisions", {}))
    )
    print(
        "Summary: "
        f"{summary.get('recorded_copies', len(copies))} recorded copies, "
        f"{summary.get('unfinished_sessions', unfinished)} unfinished "
        "sessions, "
        f"{pending_decisions} "
        "pending decisions"
    )
    database = result.get("database") or {}
    if database.get("root_uuid"):
        print(
            f"Database: root group {database['root_uuid']} (recorded "
            f"{str(database.get('recorded_at', ''))[:10]} by "
            f"{database.get('host', '?')})."
        )
    else:
        print(
            "Database: not recorded yet (learned at the next commit made "
            "with the password, or with `kp-sync history "
            "--record-database`)."
        )
    for identity, contact in sorted(result.get("cloud", {}).items()):
        if isinstance(contact, dict) and contact.get("description"):
            print(f"Cloud {identity}: {contact['description']}.")
    if summary.get("hub_unsynced"):
        print(
            "Hub saved since the last sync: its changes are not "
            "synchronized yet."
        )
    print("Persistent copies:")
    if not persistent:
        print("  none")
    for identity, copy in sorted(persistent.items()):
        print(
            f"  {str(copy.get('kind', 'copy')).title()}: "
            f"{copy.get('name', identity)} - "
            f"{copy.get('state', 'unknown')}"
        )
        print(f"    Version: {display(copy.get('version', 'unknown'))}")
        print(f"    Identity: {identity}")
        timestamp = copy.get("last_synchronized_at")
        age = copy.get("synchronized_age")
        print(
            "    Last synchronized: "
            f"{timestamp or 'unknown'} ({age or 'age unknown'})"
        )
    print("Sessions:")
    if not sessions:
        print("  none")
    for identity, session in sorted(sessions.items()):
        print(
            f"  {session.get('lifecycle', 'historical_unknown')}: "
            f"{session.get('name', identity)} - "
            f"{session.get('state', 'unknown')}"
        )
        if session.get("version"):
            print(f"    Version: {display(session['version'])}")
        print(f"    Identity: {identity}")
        if session.get("last_synchronized_at"):
            print(
                "    Last synchronized: "
                f"{session['last_synchronized_at']} "
                f"({session.get('synchronized_age', 'age unknown')})"
            )
    for key, decision in result.get("decisions", {}).items():
        print(f"Decision {key}: {decision['reason']}")
    for name, lease in result.get("leases", {}).items():
        print(f"lease {name}: {lease['kind']}")


def _absolute(path: str) -> str:
    """``path`` for the daemon, which runs in another directory."""
    return os.path.abspath(os.path.expanduser(path))


def _restore_source(args):
    for kind, value in (
        ("version", args.restore_version),
        ("backup", args.restore_backup),
        ("file", args.restore_file),
    ):
        if value is not None:
            return kind, value
    raise ValueError("restore requires exactly one source")


if __name__ == "__main__":
    raise SystemExit(main())
