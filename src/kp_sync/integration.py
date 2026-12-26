# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Systemd, desktop-entry, and installation diagnostics for kp-sync."""

from __future__ import annotations

import configparser
import json
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import uuid
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from kp_sync import drive_key
from kp_sync.config import (
    Config,
    ConfigError,
    baseline_store_problems,
    load_config,
    encrypted_devices,
    require_encrypted_hub,
)
from kp_sync.daemon.systemd import SystemdError, SystemdUser
from kp_sync.endpoints.base import EndpointUnavailable
from kp_sync.endpoints.rclone import EndpointMissing, RcloneEndpoint
from kp_sync.paths import atomic_write, run_dir
from kp_sync.pending import PendingError, PendingStore
from kp_sync.log import logged


class InstallError(RuntimeError):
    """Raised when unit, desktop-entry, or diagnostic setup fails."""

    pass


@dataclass(frozen=True)
class InstallPaths:
    """Destination directories for user units and desktop launchers."""

    unit_dir: Path
    applications_dir: Path
    autostart_dir: Path

    def __post_init__(self) -> None:
        for name in ("unit_dir", "applications_dir", "autostart_dir"):
            object.__setattr__(
                self, name, Path(getattr(self, name)).expanduser()
            )


@dataclass(frozen=True)
class Check:
    """One named diagnostic result and its user-facing explanation."""

    name: str
    ok: bool
    message: str


def default_install_paths(
    home: str | os.PathLike[str] | None = None,
) -> InstallPaths:
    """Return standard user-level unit and desktop paths."""
    root = Path.home() if home is None else Path(home).expanduser()
    return InstallPaths(
        root / ".config/systemd/user",
        root / ".local/share/applications",
        root / ".config/autostart",
    )


def unit_names(config: Config) -> dict[str, str]:
    """Return systemd unit names scoped to the selected profile."""
    if config.profile is None:
        return {
            "service": "kp-sync.service",
            "socket": "kp-sync.socket",
            "path": "kp-sync-hub.path",
            "timer": "kp-sync-sync.timer",
            "sync_service": "kp-sync-sync.service",
        }
    profile = config.profile
    return {
        "service": f"kp-sync@{profile}.service",
        "socket": f"kp-sync@{profile}.socket",
        "path": f"kp-sync-hub@{profile}.path",
        "timer": f"kp-sync-sync@{profile}.timer",
        "sync_service": f"kp-sync-sync@{profile}.service",
    }


def render_units(
    config: Config, *, executable: str = "kp-sync"
) -> dict[str, str]:
    """Return default templates and units for the selected profile."""
    if not re.fullmatch(r"[A-Za-z0-9_./+-]+", executable):
        raise ValueError("executable must be a non-empty command name")
    generated: dict[str, str] = {}
    generated["kp-sync@.service"] = _daemon_service(
        f"{executable} --profile %i daemon"
    )
    generated["kp-sync@.socket"] = _socket_unit(
        "%t/kp-sync-%i/control.sock", "kp-sync@%i.service"
    )
    generated["kp-sync-hub@.path"] = _path_unit(
        "%t/%i/pass.kdbx", "kp-sync@%i.service"
    )
    generated["kp-sync-sync@.timer"] = _timer_unit(
        "kp-sync-sync@%i.service", config.daemon["idle_sync_interval"]
    )
    generated["kp-sync-sync@.service"] = _sync_service(
        f"{executable} --profile %i sync --idle"
    )

    names = unit_names(config)
    profile_arg = f" --profile {config.profile}" if config.profile else ""
    runtime_path = (
        f"%t/kp-sync-{config.profile}/control.sock"
        if config.profile
        else "%t/kp-sync/control.sock"
    )
    generated[names["service"]] = _daemon_service(
        f"{executable}{profile_arg} daemon"
    )
    generated[names["socket"]] = _socket_unit(runtime_path, names["service"])
    generated[names["path"]] = _path_unit(
        _systemd_path(str(config.hub)),
        names["service"],
    )
    generated[names["timer"]] = _timer_unit(
        names["sync_service"], config.daemon["idle_sync_interval"]
    )
    generated[names["sync_service"]] = _sync_service(
        f"{executable}{profile_arg} sync --idle"
    )
    return generated


def render_desktop_entries(
    config: Config, *, executable: str = "kp-sync"
) -> dict[str, str]:
    """Render KeePassXC launch entries without writing files."""
    if not re.fullmatch(r"[A-Za-z0-9_./+-]+", executable):
        raise ValueError("executable must be a non-empty command name")
    profile = f" --profile {config.profile}" if config.profile else ""
    keepass = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=KeePassXC (kp-sync)\n"
        "Comment=Open the synchronized password database\n"
        "Icon=keepassxc\n"
        "Terminal=false\n"
        "Categories=Utility;Security;\n"
        "StartupNotify=true\n"
        f"Exec={executable}{profile} run --raise-existing "
        "--app keepassxc -- %f\n"
        "MimeType=application/x-keepass2;\n"
    )
    autostart = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=KeePassXC (kp-sync)\n"
        "Comment=Open the synchronized password database at login\n"
        "Icon=keepassxc\n"
        "Terminal=false\n"
        "X-GNOME-Autostart-enabled=true\n"
        f"Exec={executable}{profile} run --app keepassxc\n"
    )
    return {
        "org.keepassxc.KeePassXC.desktop": keepass,
        "kp-sync-keepassxc.desktop": autostart,
    }


# systemd's fixed search path for a bare ExecStart name
# (systemd.service(5)); it never uses the manager's PATH for this.
SYSTEMD_SEARCH_PATH = (
    "/usr/local/sbin",
    "/usr/local/bin",
    "/usr/sbin",
    "/usr/bin",
    "/sbin",
    "/bin",
)


def unit_executable_problem(executable: str) -> str | None:
    """Return why systemd could not start ``executable``, or None."""
    if os.path.isabs(executable):
        candidates = [executable]
    else:
        candidates = [
            os.path.join(directory, executable)
            for directory in SYSTEMD_SEARCH_PATH
        ]
    if any(
        os.path.isfile(candidate) and os.access(candidate, os.X_OK)
        for candidate in candidates
    ):
        return None
    if os.path.isabs(executable):
        return f"{executable} is not an executable file"
    return (
        f"systemd looks for {executable} only in "
        f"{':'.join(SYSTEMD_SEARCH_PATH)}, where it is not installed"
    )


def _kp_sync_target(argv: list[str]) -> tuple[str, str | None] | None:
    """Return how ``argv`` picks a kp-sync configuration, or None."""
    if not argv or Path(argv[0]).name != "kp-sync":
        return None
    for index, word in enumerate(argv[1:], 1):
        for option in ("--profile", "--config"):
            if word == option and index + 1 < len(argv):
                return option[2:], argv[index + 1]
            if word.startswith(option + "="):
                return option[2:], word.split("=", 1)[1]
    return "default", None


def integration_check(
    config: Config,
    *,
    home: Path,
    config_home: Path,
    run_directory: Path,
    udevmon_actions: list[dict] | None = None,
) -> Check:
    """Check that udevmon calls an existing profile, and that kp-access
    is no longer in use.

    Every ``kp-sync`` command in udevmon's actions (``udevmon_actions``,
    from ``actions list --json``; None when they cannot be listed) must
    select a profile or file that exists (no ``--profile`` is only valid
    with ``config.toml``). kp-access was replaced by the relay: an
    ignored ``[access_owners]`` table, or a kp-access ``[owner]
    file-op-cmd`` that runs ``kp-sync`` (whose ``access-op`` command is
    gone), is reported with the migration. Nothing is changed.
    """
    profiles = home / ".config" / "kp-sync"
    calls: list[tuple[str, list[str]]] = []
    problems: list[str] = []
    for action in udevmon_actions or []:
        run = action.get("run")
        if isinstance(run, list) and all(isinstance(w, str) for w in run):
            where = f" ({action['dropin']})" if action.get("dropin") else ""
            calls.append(
                (f"udevmon action {action.get('name')!r}{where}", run)
            )
    migrate = (
        "kp-access was replaced by the relay; see 'Migration from "
        "kp-access' in examples/README.md"
    )
    if config.ignored_access_owners:
        problems.append(f"[access_owners] is ignored: {migrate}")
    access = config_home / "kp-access" / "config.ini"
    if access.is_file():
        parser = configparser.ConfigParser(interpolation=None)
        command = None
        try:
            parser.read(access, encoding="utf-8")
            if parser.has_section("owner"):
                command = parser.get("owner", "file-op-cmd", fallback=None)
        except (OSError, UnicodeDecodeError, configparser.Error) as exc:
            problems.append(f"cannot read {access}: {exc}")
        try:
            argv = shlex.split(command) if command else []
        except ValueError:
            argv = []
        if _kp_sync_target(argv) is not None:
            problems.append(
                f"kp-access's file-op-cmd in {access} runs kp-sync, whose "
                f"access-op command was removed: {migrate}"
            )
    for label, argv in calls:
        target = _kp_sync_target(argv)
        if target is None:
            continue
        kind, value = target
        if kind == "default":
            if not (profiles / "config.toml").is_file():
                problems.append(f"{label} runs kp-sync without --profile")
        elif kind == "profile":
            if not (profiles / f"{value}.toml").is_file():
                problems.append(
                    f"{label} names profile {value!r}, which does not exist"
                )
        elif not Path(value).expanduser().is_file():
            problems.append(f"{label} names a missing --config {value}")
    if problems:
        return Check("integrations", False, "; ".join(problems))
    return Check(
        "integrations",
        True,
        f"{sum(_kp_sync_target(argv) is not None for _, argv in calls)} "
        "kp-sync call(s) in udevmon select an existing profile",
    )


def app_discovery_checks(home: Path) -> list[Check]:
    """Warn when several profiles follow the same running application.

    Each profile counts a running KeePassXC (or another application it
    uses, with ``discover``) as its own, whatever database it has open;
    see "Applications started another way" in the interaction
    design chapter. Unreadable profiles are skipped.
    """
    from kp_sync.daemon.apps import app_specs

    profiles = home / ".config" / "kp-sync"
    followers: dict[str, list[str]] = {}
    for path in sorted(profiles.glob("*.toml")) if profiles.is_dir() else []:
        try:
            if path.name == "config.toml":
                loaded, label = (
                    load_config(path, environ=_home(home)),
                    "default",
                )
            else:
                loaded = load_config(profile=path.stem, environ=_home(home))
                label = path.stem
        except (ConfigError, OSError, ValueError):
            continue
        # Only applications the profile uses: its default and its own.
        used = {loaded.launch.get("default_app", "keepassxc"), *loaded.apps}
        for name, spec in app_specs(loaded).items():
            if name in used and spec.discover:
                followers.setdefault(name, []).append(label)
    shared = {
        name: labels for name, labels in followers.items() if len(labels) > 1
    }
    return [
        Check(
            f"apps:{name}",
            True,
            f"WARNING: profiles {', '.join(labels)} all count a running "
            f"{name} as their own; set [apps.{name}] discover = false in "
            "those that never use it",
        )
        for name, labels in sorted(shared.items())
    ]


def _home(home: Path) -> dict[str, str]:
    return {
        "HOME": str(home),
        "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", "/run"),
    }


def udevmon_checks(
    config: Config,
    runner: Callable = subprocess.run,
    *,
    executable: str | None = None,
) -> tuple[list[Check], list[dict] | None]:
    """Check udevmon for this profile's drive actions.

    Returns the checks and udevmon's actions (None when they cannot be
    listed), which :func:`integration_check` and
    :func:`boundvault_checks` use. Without udevmon there are none, and
    nothing to check; one older than 0.9.0 fails with what to upgrade.
    """
    from kp_sync import udevmon
    from kp_sync.drive_setup import selects_profile

    tool = udevmon.Udevmon(runner)
    try:
        tool.require(*udevmon.DOCTOR_FEATURES)
    except udevmon.NotInstalled:
        return [
            Check(
                "udevmon",
                True,
                "udevmon is not installed (needed only for key drive "
                "actions)",
            )
        ], []
    except udevmon.UdevmonError as exc:
        return [
            Check(
                "udevmon",
                False,
                f"{exc}; upgrade udevmon (its actions are not checked)",
            )
        ], None
    try:
        actions = tool.actions()
    except udevmon.UdevmonError as exc:
        return [Check("udevmon", False, str(exc))], None
    checks = [
        Check("udevmon", True, f"udevmon {tool.version} has what kp-sync uses")
    ]
    mine = [
        action
        for action in actions
        if selects_profile(action.get("run"), config)
    ]
    names = {action.get("name") for action in mine}
    try:
        report = tool.check()
    except udevmon.UdevmonError as exc:
        checks.append(Check("udevmon:config", False, str(exc)))
    else:
        if "check-json-findings" in tool.features():
            # udevmon 0.10.0+ says which entries each finding is about.
            warnings = [
                str(finding.get("message"))
                for finding in report.get("findings") or []
                if isinstance(finding, dict)
                and finding.get("level") == "warning"
                and any(
                    isinstance(subject, dict)
                    and subject.get("dropin") == udevmon.DROP_IN
                    for subject in finding.get("subjects") or []
                )
            ]
        else:
            # Older udevmon: find kp-sync's entries by name in the text.
            quoted = names | {
                device.get("name")
                for device in _udevmon_devices(tool)
                if device.get("dropin") == udevmon.DROP_IN
            }
            warnings = [
                str(warning)
                for warning in report.get("warnings") or []
                if any(f"'{name}'" in str(warning) for name in quoted if name)
            ]
        if (
            udevmon.OWNER_FEATURE in tool.features()
            and udevmon.dropin_exists(report)
            and udevmon.dropin_owner(report) != udevmon.OWNER
        ):
            checks.append(
                Check(
                    "udevmon:owner",
                    False,
                    f"config.d/{udevmon.DROP_IN}.toml is not marked as "
                    "managed by kp-sync, so udevmon's editor would let its "
                    "key-drive entries be changed; run udevmon files own "
                    f"{udevmon.DROP_IN} {udevmon.OWNER}",
                )
            )
        errors = [str(error) for error in report.get("errors") or []]
        checks.append(
            Check(
                "udevmon:config",
                not errors and report.get("ok") is not False,
                (
                    "; ".join(errors)
                    if errors
                    else "udevmon's configuration loads"
                    + (
                        "; warnings about kp-sync's entries: "
                        + "; ".join(warnings)
                        if warnings
                        else ""
                    )
                ),
            )
        )
    if not mine:
        return checks, actions
    program = executable or installed_executable()
    problems = []
    for action in mine:
        found = action.get("program")
        if not found:
            problems.append(
                f"{action.get('name')!r}: udevmon cannot find its program "
                f"(lookup: {action.get('program_lookup')}); name kp-sync by "
                "its full path (kp-sync drive-setup does)"
            )
        elif os.path.isabs(program) and os.path.realpath(
            found
        ) != os.path.realpath(program):
            problems.append(
                f"{action.get('name')!r} runs {found}, not this kp-sync "
                f"({program})"
            )
    checks.append(
        Check(
            "udevmon:programs",
            not problems,
            "; ".join(problems)
            or f"{len(mine)} drive action(s) run this kp-sync",
        )
    )
    try:
        status = tool.status()
    except udevmon.UdevmonError as exc:
        checks.append(Check("udevmon:daemon", False, str(exc)))
        return checks, actions
    if not status.get("running"):
        checks.append(
            Check(
                "udevmon:daemon",
                False,
                "udevmon is not running, so key drives do nothing; start it "
                "(udevmon service install --now)",
            )
        )
        return checks, actions
    if status.get("exit_status") == 7 or status.get("version") != tool.version:
        checks.append(
            Check(
                "udevmon:daemon",
                False,
                f"the running udevmon ({status.get('version') or 'unknown'}) "
                f"is not the installed {tool.version}; restart udevmon with "
                "the key drives unplugged",
            )
        )
        return checks, actions
    checks.append(
        Check("udevmon:daemon", True, f"udevmon {tool.version} is running")
    )
    failed = [
        result
        for result in status.get("results") or []
        if isinstance(result, dict)
        and result.get("action") in names
        and (result.get("status") != 0 or result.get("failure"))
    ]
    checks.append(
        Check(
            "udevmon:results",
            not failed,
            "; ".join(
                f"last run at {_when(result.get('time'))}: "
                + udevmon.describe_result(result)
                for result in failed
            )
            or "no failed drive action since udevmon started",
        )
    )
    return checks, actions


def boundvault_checks(
    config: Config,
    udevmon_actions: list[dict] | None,
    runner: Callable = subprocess.run,
    *,
    retired: frozenset[str] = frozenset(),
    runtime_dir: str | None = None,
    executable: str | None = None,
) -> list[Check]:
    """Check how this profile's key drives go through boundvault.

    A computer where they do not only hears about drives to be sealed
    again, if it seals them. Only reads: it starts no service and asks
    for no passphrase. ``retired`` are the retired drives' identities.
    ``udevmon_actions`` are udevmon's (``None``
    when they cannot be listed).
    """
    from kp_sync import boundvault
    from kp_sync.drive_setup import (
        action_names,
        own_actions,
        runs,
        selects_profile,
    )

    tool = boundvault.Boundvault(runner)
    try:
        actions = tool.actions()
    except boundvault.NotInstalled:
        return []
    except boundvault.BoundvaultError as exc:
        return [Check("boundvault", False, str(exc))]
    own = own_actions(actions, config)
    names = action_names(actions, config)
    if not own:
        checks = [
            Check(
                "boundvault",
                True,
                "WARNING: boundvault is installed, but does not run this "
                "profile's key drives here (kp-sync drive-setup registers "
                "it once udevmon's actions are removed)",
            )
        ]
        return checks + _sealing_checks(tool, retired, names, required=False)
    try:
        tool.require(*boundvault.SETUP_FEATURES)
        status = tool.json("status", "--json")
        serves = status.get("target")
    except boundvault.BoundvaultError as exc:
        return [Check("boundvault", False, str(exc))]
    problems = []
    program = executable or installed_executable()
    for name, action in own.items():
        run = runs(action)
        if action.get("problem"):
            problems.append(f"{name}: {action['problem']}")
        if not os.path.isabs(program):
            continue
        if os.path.realpath(run[0]) != os.path.realpath(program):
            problems.append(
                f"{name}: it runs {run[0]}, not this kp-sync ({program}); "
                "run kp-sync drive-setup or post-install again"
            )
        elif boundvault.update(
            action, boundvault.registration(run[0], _profile_words(config))
        ):
            problems.append(
                f"{name}: it is not what this kp-sync registers; run "
                "kp-sync drive-setup or post-install again"
            )
    named = ", ".join(own)
    # The udevmon check has failed then, and says why.
    unknown = "udevmon's actions cannot be listed, so it is not known"
    both = [
        str(entry.get("name"))
        for entry in udevmon_actions or ()
        if entry.get("enabled", True)
        and selects_profile(entry.get("run"), config)
    ]
    checks = [
        Check(
            "boundvault",
            not problems,
            (
                "boundvault's action " + "; ".join(problems)
                if problems
                else (
                    f"WARNING: boundvault's actions {named} all run this "
                    "profile, so a drive that names several brings each "
                    "event more than once; keep one (boundvault action "
                    "remove NAME)"
                    if len(own) > 1
                    else "boundvault runs this profile's key drives "
                    f"(action {named})"
                )
            ),
        ),
        Check(
            "boundvault:one-way",
            not both,
            (
                f"udevmon's action(s) {', '.join(both)} run this profile's "
                "key drives too, so each event comes twice; remove them "
                "(udevmon actions remove NAME)"
                if both
                else (
                    f"WARNING: {unknown} whether they run them too"
                    if udevmon_actions is None
                    else "no udevmon action runs them too"
                )
            ),
        ),
    ]
    called = (
        None
        if udevmon_actions is None
        else any(
            isinstance(entry.get("run"), list)
            and entry["run"]
            and entry.get("enabled", True)
            and Path(str(entry["run"][0])).name == "boundvault"
            for entry in udevmon_actions
        )
    )
    checks.append(
        Check(
            "boundvault:udevmon",
            called is not False and serves is True,
            (
                "udevmon does not call boundvault, so key drives do "
                "nothing; run boundvault udevmon install"
                if called is False
                else (
                    "systemd does not know boundvault.target, so the "
                    "cloud credentials may go too early at shutdown; run "
                    "boundvault udevmon install"
                    if serves is not True
                    else (
                        f"WARNING: {unknown} whether one calls boundvault"
                        if called is None
                        else "udevmon calls boundvault when a drive is "
                        "plugged in"
                    )
                )
            ),
        )
    )
    checks += _published_checks(config, status, runtime_dir)
    checks += _locked_checks(tool, config, status, names)
    return checks + _sealing_checks(tool, retired, names, required=True)


def _published_checks(
    config: Config, status: dict, runtime_dir: str | None
) -> list[Check]:
    """Whether profile and drive agree on the rclone configuration."""
    from kp_sync import rclone_choice
    from kp_sync.boundvault import undecided

    folder = rclone_choice.runtime_folder(runtime_dir)
    if folder is None:
        return []
    running = [d for d in status.get("drives") or () if d.get("running")]
    # A drive still being served has not published everything yet.
    ready = bool(running) and all(d.get("ready") for d in running)
    unknown = undecided(status)
    places = [p for d in running for p in d.get("files") or ()]
    published = rclone_choice.rclone_places(config, places)
    endpoints = rclone_choice.rclone_endpoints(config)
    paths = [folder / place for place in places]
    if published and not any(e.rclone_config in paths for e in endpoints):
        return [
            Check(
                "boundvault:rclone",
                True,
                "WARNING: boundvault publishes an rclone configuration that "
                "no enabled rclone endpoint of this profile uses: "
                + ", ".join(str(folder / place) for place in published)
                + "; to use it, set rclone_config (kp-sync drive-setup "
                "offers to); if the profile uses another on purpose, "
                "nothing is wrong",
            )
        ]
    checks = []
    for endpoint in endpoints:
        path = endpoint.rclone_config
        if path is None or path in paths:
            continue
        if not path.is_relative_to(folder):
            text = f"boundvault does not publish; its files are in {folder}"
        elif ready:
            text = "the key drive now served does not publish" + (
                f": {unknown}" if unknown else ""
            )
        else:
            continue
        checks.append(
            Check(
                f"boundvault:{endpoint.name}",
                True,
                f"WARNING: rclone_config of {endpoint.name} is {path}, "
                f"which {text}",
            )
        )
    return checks


def _locked_checks(
    tool, config: Config, status: dict, names: list[str]
) -> list[Check]:
    """Whether something publishes a key file of a key drive."""
    from kp_sync import locked_key
    from kp_sync.boundvault import BoundvaultError, undecided

    name = "boundvault:key-file"
    path = config.key_file
    if not drive_key.comes_with_drive(path):
        return []
    if not locked_key.available(tool):
        # A bundle may bring it; drive or no drive, key-file says more.
        return []
    try:
        entry = locked_key.entry_at(locked_key.registered(tool), path)
        shown = tool.source_show() if "source-show" in tool.features() else {}
    except BoundvaultError as exc:
        return [Check(name, False, str(exc))]
    if entry is None:
        running = [d for d in status.get("drives") or () if d.get("running")]
        if path.is_file() or not running:
            # A drive may carry the file itself: only one tells.
            return [
                Check(
                    name,
                    True,
                    f"no encrypted file of this computer is {path}; a key "
                    "drive has to carry it",
                )
            ]
        unknown = undecided(status)
        if unknown:
            return [
                Check(
                    name,
                    False,
                    f"whether the drive plugged in carries the key file "
                    f"{path} is not known: {unknown}",
                )
            ]
        return [
            Check(
                name,
                False,
                f"nothing publishes the key file {path}: no encrypted file "
                "is registered for it (boundvault locked list), and the "
                "drive plugged in does not carry it",
            )
        ]
    problem = entry.get("problem") or (
        None
        if entry.get("exists")
        else f"the encrypted file {entry.get('file')} is missing"
    )
    if problem:
        return [Check(name, False, f"locked file {entry['name']}: {problem}")]
    needed = set(locked_key.bundles_for(shown, entry))
    lacking = [
        str(drive.get("name"))
        for drive in shown.get("drives") or ()
        if set(names) & set((drive.get("after") or {}).get("actions") or ())
        and not needed
        & {b["name"] for b in (drive["after"].get("bundles") or ())}
    ]
    return [
        Check(
            name,
            True,
            (
                "WARNING: these key drives do not open the key file: "
                f"{', '.join(lacking)}; plug each in and run kp-sync "
                "drive-setup --key-file MOUNTPOINT NAME"
                if lacking and shown.get("can_seal")
                else f"the key file is kept encrypted in {entry['file']}"
            ),
        )
    ]


def _profile_words(config: Config) -> list[str]:
    from kp_sync.drive_setup import _profile_args

    return _profile_args(config)


def _retired_drives(run_directory: Path) -> frozenset[str]:
    """Retired drives (``SERIAL:FS_UUID``) in the cached history."""
    from kp_sync.state import HistoryState

    try:
        state = HistoryState.load(run_directory / "state.json")
    except (OSError, ValueError):
        return frozenset()
    return frozenset(
        identity.removeprefix("drive:") for identity in state.decommissioned()
    )


def _sealing_checks(
    tool, retired: frozenset[str], names: list[str], *, required: bool
) -> list[Check]:
    """Which drives must be sealed again, on a computer that seals."""
    from kp_sync.boundvault import BoundvaultError
    from kp_sync.drives import DriveError, drive_identity

    name = "boundvault:sealing"
    try:
        if not required and "source-show" not in tool.features():
            return []
        shown = tool.source_show()
    except BoundvaultError as exc:
        return [Check(name, not required, f"WARNING: {exc}")]
    if not shown.get("can_seal"):
        return []
    needed, unknown, unfinished = [], [], []
    for drive in shown.get("drives") or ():
        reasons = "; ".join(drive.get("reasons") or ())
        try:
            identity = drive_identity(drive["serial"], drive["fs_uuid"])
        except (DriveError, KeyError):
            identity = None
        if identity in retired and any(
            name in ((drive.get(when) or {}).get("actions") or ())
            for when in ("now", "after")
            for name in names
        ):
            unfinished.append(str(drive.get("name")))
            continue
        if drive.get("problem"):
            needed.append(f"{drive.get('name')} ({drive['problem']})")
        elif drive.get("seal_needed") is True:
            needed.append(f"{drive.get('name')} ({reasons})")
        elif drive.get("seal_needed") is not False:
            unknown.append(str(drive.get("name")))
    parts = []
    if unfinished:
        parts.append(
            "retired, but still naming kp-sync's action: "
            + ", ".join(unfinished)
            + "; plug each in and run kp-sync drive-retire NAME"
        )
    if needed:
        parts.append(
            "to be sealed again: "
            + ", ".join(needed)
            + "; plug each in and run boundvault seal MOUNTPOINT"
        )
    if unknown:
        parts.append(
            "not known whether these must be sealed again: "
            + ", ".join(unknown)
        )
    message = "; ".join(parts) or "every drive is sealed"
    if unfinished or needed:
        message = f"WARNING: {message}"
    return [Check(name, True, message)]


def _udevmon_devices(tool) -> list[dict]:
    from kp_sync.udevmon import UdevmonError

    try:
        return tool.devices()
    except UdevmonError:
        return []


def _when(epoch) -> str:
    import datetime

    try:
        return datetime.datetime.fromtimestamp(float(epoch)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    except (TypeError, ValueError, OverflowError, OSError):
        return "an unknown time"


def installed_executable() -> str:
    """Return the absolute path of this kp-sync for installed files.

    systemd resolves a bare ``ExecStart`` name only in fixed system
    directories, never in ``~/.local/bin`` or a virtual environment, so
    units name the program by path. Symlinks are kept, so retargeting
    a link such as ``~/.local/bin/kp-sync`` updates the installation.
    Fall back to the bare name when no usable path is found.
    """
    argv0 = Path(sys.argv[0])
    found = (
        str(argv0)
        if argv0.name == "kp-sync" and argv0.is_file()
        else shutil.which("kp-sync")
    )
    if found is None:
        return "kp-sync"
    path = os.path.abspath(found)
    if Path(path).name != "kp-sync" or not re.fullmatch(
        r"[A-Za-z0-9_./+-]+", path
    ):
        return "kp-sync"
    return path


def install_units(
    config: Config,
    *,
    home: str | os.PathLike[str] | None = None,
    paths: InstallPaths | None = None,
    unit_dir: str | os.PathLike[str] | None = None,
    applications_dir: str | os.PathLike[str] | None = None,
    autostart_dir: str | os.PathLike[str] | None = None,
    executable: str = "kp-sync",
    enable: bool = True,
    desktop: bool = True,
    runner: Callable = subprocess.run,
    check_executable: bool = False,
) -> tuple[Path, ...]:
    """Install user unit and desktop files; optionally enable units.

    Every directory (and, with ``check_executable``, the program the
    units start) is checked before anything is written, and all
    problems are reported together.
    """
    if paths is not None and any(
        value is not None
        for value in (unit_dir, applications_dir, autostart_dir)
    ):
        raise ValueError(
            "use either paths or individual installation directories"
        )
    if paths is None:
        defaults = default_install_paths(home)
        paths = InstallPaths(
            (
                Path(unit_dir).expanduser()
                if unit_dir is not None
                else defaults.unit_dir
            ),
            (
                Path(applications_dir).expanduser()
                if applications_dir is not None
                else defaults.applications_dir
            ),
            (
                Path(autostart_dir).expanduser()
                if autostart_dir is not None
                else defaults.autostart_dir
            ),
        )
    outputs: list[Path] = []
    directories = [paths.unit_dir]
    if desktop:
        directories.extend((paths.applications_dir, paths.autostart_dir))
    problems = []
    if check_executable:
        problem = unit_executable_problem(executable)
        if problem is not None:
            problems.append(problem)
    for directory in directories:
        try:
            _ensure_safe_directory(directory, create=False)
        except InstallError as exc:
            problems.append(str(exc))
    if problems:
        raise InstallError("; ".join(problems))
    for directory in directories:
        _ensure_safe_directory(directory)
    for filename, contents in render_units(
        config, executable=executable
    ).items():
        outputs.append(_safe_write(paths.unit_dir / filename, contents))
    if desktop:
        desktops = render_desktop_entries(config, executable=executable)
        outputs.append(
            _safe_write(
                paths.applications_dir / "org.keepassxc.KeePassXC.desktop",
                desktops["org.keepassxc.KeePassXC.desktop"],
            )
        )
        outputs.append(
            _safe_write(
                paths.autostart_dir / "kp-sync-keepassxc.desktop",
                desktops["kp-sync-keepassxc.desktop"],
            )
        )
    if enable:
        names = unit_names(config)
        enabled = [names["socket"]]
        if config.daemon["hub_path_unit"]:
            enabled.append(names["path"])
        if config.daemon["idle_sync"]:
            enabled.append(names["timer"])
        try:
            SystemdUser(runner=runner).enable(*enabled)
        except SystemdError as exc:
            raise InstallError(
                f"unit files were written, but enabling them failed: {exc}"
            ) from exc
    return tuple(outputs)


def _exec_words(command: str, path: Path) -> list[str]:
    """Split an installed file's command line."""
    try:
        return shlex.split(command)
    except ValueError as exc:
        raise InstallError(f"invalid command line in {path}: {exc}") from exc


def uninstall_files(
    config: Config,
    *,
    paths: InstallPaths | None = None,
    desktop: bool = False,
) -> list[dict[Path, str]]:
    """Inventory selected-profile files; keep shared templates intact.

    Remove only unmodified generated files. Include desktop entries only
    when their removal is explicitly requested.
    """

    paths = paths or default_install_paths()
    units = render_units(config)
    desktops = render_desktop_entries(config)
    groups = (
        [
            (paths.unit_dir / name, units[name])
            for name in unit_names(config).values()
        ],
        [
            (
                paths.applications_dir / "org.keepassxc.KeePassXC.desktop",
                desktops["org.keepassxc.KeePassXC.desktop"],
            ),
            (
                paths.autostart_dir / "kp-sync-keepassxc.desktop",
                desktops["kp-sync-keepassxc.desktop"],
            ),
        ],
    )
    result = []
    for group in groups if desktop else groups[:1]:
        found = {}
        for path, expected in group:
            for parent in path.parents:
                if parent.is_symlink():
                    raise InstallError(f"refusing symlink directory: {parent}")
            if not os.path.lexists(path):
                continue
            actual = _read_regular_file(path)
            # Installations may use an absolute executable path.
            key = "Exec=" if path.suffix == ".desktop" else "ExecStart="
            actual_exec = next(
                (
                    line[len(key) :]
                    for line in actual.splitlines()
                    if line.startswith(key)
                ),
                None,
            )
            if actual_exec is not None:
                words = _exec_words(actual_exec, path)
                if not words or Path(words[0]).name != "kp-sync":
                    raise InstallError(f"invalid executable in {path}")
                expected_exec = next(
                    line[len(key) :]
                    for line in expected.splitlines()
                    if line.startswith(key)
                )
                expected = expected.replace(
                    f"{key}{shlex.split(expected_exec)[0]}",
                    f"{key}{words[0]}",
                )
            if actual != expected:
                raise InstallError(
                    f"refusing modified or other-profile file: {path}"
                )
            found[path] = actual
        result.append(found)
    return result


def remove_installed_files(files: dict[Path, str]) -> None:
    """Remove preflighted files, refusing intervening changes."""
    from kp_sync.log import info

    for path, expected in files.items():
        if any(parent.is_symlink() for parent in path.parents):
            raise InstallError(f"installation directory changed: {path}")
        if _read_regular_file(path) != expected:
            raise InstallError(f"installation file changed: {path}")
        path.unlink()
        descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        info(f"removed {path}")


def session_checks(
    config: Config,
    *,
    runtime_dir: str | os.PathLike[str] | None = None,
    authkeys=None,
    runner: Callable = subprocess.run,
    sshd_probe: Callable[[], tuple[bool, str]] | None = None,
) -> list[Check]:
    """Read-only checks of the sshfs session prerequisites."""
    from kp_sync.sessions.authkeys import AuthorizedKeys, AuthorizedKeysError
    from kp_sync.sessions.sftp_serve import find_bwrap, find_sftp_server

    checks: list[Check] = []
    bwrap = find_bwrap()
    if bwrap is None:
        checks.append(Check("session:bwrap", False, "bwrap is not installed"))
    else:
        try:
            trial = logged(runner)(
                [
                    bwrap,
                    "--unshare-all",
                    "--ro-bind",
                    "/usr",
                    "/usr",
                    "--symlink",
                    "usr/bin",
                    "/bin",
                    "--symlink",
                    "usr/lib",
                    "/lib",
                    "--symlink",
                    "usr/lib64",
                    "/lib64",
                    "/usr/bin/true",
                ],
                capture_output=True,
                text=True,
                timeout=15,
            )
            ok = trial.returncode == 0
            message = (
                "bwrap runs unprivileged"
                if ok
                else f"bwrap trial failed: {trial.stderr.strip()}"
            )
        except (OSError, subprocess.SubprocessError) as exc:
            ok, message = False, f"bwrap trial failed: {exc}"
        checks.append(Check("session:bwrap", ok, message))
    server = find_sftp_server()
    checks.append(
        Check(
            "session:sftp-server",
            server is not None,
            server or "sftp-server not found",
        )
    )
    try:
        keys = authkeys or AuthorizedKeys(runtime_dir=runtime_dir)
        keys.check()
        stale = keys.read_lines(config.profile)
    except (AuthorizedKeysError, OSError) as exc:
        checks.append(Check("session:authorized_keys", False, str(exc)))
    else:
        checks.append(
            Check(
                "session:authorized_keys",
                True,
                "authorized_keys can be edited",
            )
        )
        from kp_sync.sessions.records import SessionStore

        directory = run_dir(config.profile, xdg_runtime_dir=runtime_dir)
        live = (
            SessionStore(directory).live_ids()
            | SessionStore(directory / "diagnostics").live_ids()
        )
        leftover = sorted(
            session_id for session_id, _ in stale if session_id not in live
        )
        checks.append(
            Check(
                "session:stale-keys",
                not leftover,
                (
                    "no stale session keys"
                    if not leftover
                    else f"stale session keys: {', '.join(leftover)}"
                ),
            )
        )
    if sshd_probe is None:

        def sshd_probe() -> tuple[bool, str]:
            try:
                with socket.create_connection(
                    ("localhost", 22), timeout=3
                ) as connection:
                    banner = connection.recv(64)
            except OSError as exc:
                return False, f"sshd is not reachable on localhost:22: {exc}"
            if banner.startswith(b"SSH-"):
                return True, "sshd answers on localhost:22"
            return False, "localhost:22 does not speak ssh"

    ok, message = sshd_probe()
    checks.append(Check("session:sshd", ok, message))
    return checks


def qt_checks(environ, runner: Callable = subprocess.run) -> list[Check]:
    """Whether the Qt helper can start; shows no window.

    Empty without PySide6, and without a display, which Qt needs.
    """
    import importlib.util

    from kp_sync.ui.qt import start_problem

    if importlib.util.find_spec("PySide6") is None or not (
        environ.get("DISPLAY") or environ.get("WAYLAND_DISPLAY")
    ):
        return []
    problem = start_problem(environ, runner)
    return [
        Check(
            "gui:qt",
            problem is None,
            (
                f"{problem}; kp-sync's windows do not open"
                if problem
                else "the Qt windows can start"
            ),
        )
    ]


def doctor(
    config: Config,
    *,
    home: str | os.PathLike[str] | None = None,
    paths: InstallPaths | None = None,
    runtime_dir: str | os.PathLike[str] | None = None,
    runner: Callable = subprocess.run,
    socket_probe: Callable[[Path], tuple[bool, str]] | None = None,
    keyring_probe: Callable[[], tuple[bool, str]] | None = None,
    swap_probe: Callable[[], tuple[bool, str]] | None = None,
    encrypted_hub_probe: Callable[[Config], tuple[bool, str]] | None = None,
    self_test: bool = False,
    history: bool = False,
    environ: dict | None = None,
) -> list[Check]:
    """Run diagnostics; session round trips may edit authorized_keys.

    ``environ`` supplies ``XDG_CONFIG_HOME``; it defaults to the process
    environment only when ``home`` is not given, so an explicit home
    never mixes with the real user's configuration.
    """
    root = Path.home() if home is None else Path(home).expanduser()
    if environ is None:
        environ = dict(os.environ) if home is None else {}
    install_paths = paths or default_install_paths(root)
    checks: list[Check] = []
    checks.extend(
        Check(f"baseline:{index}", True, f"WARNING: {problem}")
        for index, problem in enumerate(
            baseline_store_problems(
                config.endpoints, config.baseline["stores"]
            ),
            1,
        )
    )
    checks.append(
        _host_identity_check(
            config, run_dir(config.profile, xdg_runtime_dir=runtime_dir)
        )
    )
    units = unit_names(config)
    expected_files = {
        "daemon service": install_paths.unit_dir / units["service"],
        "socket unit": install_paths.unit_dir / units["socket"],
        "hub path unit": install_paths.unit_dir / units["path"],
        "idle sync timer": install_paths.unit_dir / units["timer"],
        "idle sync service": install_paths.unit_dir / units["sync_service"],
    }
    for label, path in expected_files.items():
        checks.append(
            _path_check(f"unit:{label}", path, "unit file is installed")
        )
    try:
        service_text = _read_regular_file(expected_files["daemon service"])
        exec_start = next(
            (
                line.removeprefix("ExecStart=")
                for line in service_text.splitlines()
                if line.startswith("ExecStart=")
            ),
            "",
        )
        words = _exec_words(exec_start, expected_files["daemon service"])
        problem = (
            unit_executable_problem(words[0])
            if words
            else "daemon service has no ExecStart"
        )
        checks.append(
            Check(
                "unit:daemon-executable",
                problem is None,
                (
                    f"systemd can start {words[0]}"
                    if problem is None
                    else f"{problem}; reinstall with service install daemon"
                ),
            )
        )
        service_ok = all(
            directive in service_text
            for directive in (
                "KeyringMode=shared",
                "Restart=on-failure",
                "TimeoutStopSec=90",
            )
        )
        checks.append(
            Check(
                "unit:daemon-safety",
                service_ok,
                (
                    "daemon service has shared keyring, failure "
                    "restart, and bounded stop"
                    if service_ok
                    else (
                        "daemon service must set KeyringMode=shared, "
                        "Restart=on-failure, and TimeoutStopSec=90"
                    )
                ),
            )
        )
    except (OSError, InstallError) as exc:
        checks.append(
            Check(
                "unit:daemon-safety",
                False,
                f"cannot inspect daemon service safety: {exc}",
            )
        )
    try:
        socket_text = _read_regular_file(expected_files["socket unit"])
        socket_ok = (
            "SocketMode=0600" in socket_text and "ListenStream=" in socket_text
        )
        checks.append(
            Check(
                "unit:socket-safety",
                socket_ok,
                (
                    "control socket has a configured path and mode 0600"
                    if socket_ok
                    else (
                        "control socket unit must configure ListenStream "
                        "and SocketMode=0600"
                    )
                ),
            )
        )
    except (OSError, InstallError) as exc:
        checks.append(
            Check(
                "unit:socket-safety",
                False,
                f"cannot inspect control socket unit: {exc}",
            )
        )

    enabled_units = [units["socket"]]
    if config.daemon["hub_path_unit"]:
        enabled_units.append(units["path"])
    if config.daemon["idle_sync"]:
        enabled_units.append(units["timer"])
    for unit in enabled_units:
        try:
            result = _run(
                runner, ["systemctl", "--user", "is-enabled", unit], timeout=5
            )
            if result.returncode == 0 and result.stdout.strip() in {
                "enabled",
                "enabled-runtime",
                "static",
                "indirect",
            }:
                checks.append(
                    Check(f"unit-enabled:{unit}", True, f"{unit} is enabled")
                )
            else:
                detail = (result.stdout or result.stderr or "").strip()
                checks.append(
                    Check(
                        f"unit-enabled:{unit}",
                        False,
                        f"{unit} is not enabled; run systemctl --user "
                        f"enable {unit}" + (f" ({detail})" if detail else ""),
                    )
                )
        except (OSError, subprocess.SubprocessError) as exc:
            checks.append(
                Check(
                    f"unit-enabled:{unit}",
                    False,
                    f"cannot query {unit}: {exc}",
                )
            )

    run_directory = run_dir(
        config.profile,
        xdg_runtime_dir=runtime_dir,
    )
    try:
        PendingStore(run_directory).load()
    except PendingError as exc:
        checks.append(
            Check(
                "pending-state", False, f"pending decisions need repair: {exc}"
            )
        )
    else:
        checks.append(
            Check("pending-state", True, "pending decisions file is valid")
        )
    control_socket = run_directory / "control.sock"
    if socket_probe is None:
        socket_probe = _probe_control_socket
    try:
        ok, detail = socket_probe(control_socket)
    except (OSError, ValueError, RuntimeError) as exc:
        ok, detail = False, str(exc)
    checks.append(
        Check(
            "socket-protocol",
            ok,
            (
                "control socket is reachable and speaks protocol version 1"
                if ok
                else (
                    "control socket/protocol check failed at "
                    f"{control_socket}: {detail}"
                )
            ),
        )
    )

    desktop = (
        install_paths.applications_dir / "org.keepassxc.KeePassXC.desktop"
    )
    try:
        contents = _read_regular_file(desktop)
        exec_line = next(
            (
                line.removeprefix("Exec=").strip()
                for line in contents.splitlines()
                if line.startswith("Exec=")
            ),
            "",
        )
        good = (
            bool(re.search(r"(?:^|\s)run(?:\s|$)", exec_line))
            and "kp-sync" in exec_line
        )
        checks.append(
            Check(
                "desktop-override",
                good,
                (
                    "KeePassXC desktop override calls kp-sync run"
                    if good
                    else (
                        "KeePassXC desktop override is missing or no "
                        "longer calls kp-sync run; reinstall it"
                    )
                ),
            )
        )
    except (OSError, InstallError) as exc:
        checks.append(
            Check(
                "desktop-override",
                False,
                f"KeePassXC desktop override is unavailable: {exc}",
            )
        )

    autostart = install_paths.autostart_dir / "kp-sync-keepassxc.desktop"
    try:
        contents = _read_regular_file(autostart)
        exec_line = next(
            (
                line.removeprefix("Exec=").strip()
                for line in contents.splitlines()
                if line.startswith("Exec=")
            ),
            "",
        )
        good = "kp-sync" in exec_line and bool(
            re.search(r"(?:^|\s)run(?:\s|$)", exec_line)
        )
        checks.append(
            Check(
                "autostart-entry",
                good,
                (
                    "desktop autostart calls kp-sync run"
                    if good
                    else (
                        "desktop autostart entry is missing or no "
                        "longer calls kp-sync run"
                    )
                ),
            )
        )
    except (OSError, InstallError) as exc:
        checks.append(
            Check(
                "autostart-entry",
                False,
                f"desktop autostart entry is unavailable: {exc}",
            )
        )

    from kp_sync.paths import keepassxc_settings_path

    ini_path = keepassxc_settings_path(root, environ)
    try:
        ini = configparser.ConfigParser(interpolation=None, strict=False)
        with ini_path.open(encoding="utf-8", errors="replace") as source:
            ini.read_file(source)
        reloads = _keepassxc_reload_enabled(ini)
        checks.append(
            Check(
                "keepassxc-reload",
                reloads,
                (
                    "KeePassXC reloads external database changes"
                    if reloads
                    else (
                        "enable KeePassXC automatic reload of externally "
                        "modified databases"
                    )
                ),
            )
        )
    except (OSError, ValueError, configparser.Error) as exc:
        checks.append(
            Check(
                "keepassxc-reload",
                False,
                "cannot verify KeePassXC external-reload setting in "
                f"{ini_path}: {exc}",
            )
        )

    key_path = config.key_file
    if key_path is None:
        checks.append(
            Check("key-file", True, "no key file: the password alone opens it")
        )
    else:
        key_ok = (
            key_path.is_file()
            and not key_path.is_symlink()
            and os.access(key_path, os.R_OK)
        )
        key_away = drive_key.is_away(key_path)
        away = str(drive_key.KeyFileAway(key_path))
        # With a drive in, its absence is a fault that has a reason.
        absent = (
            drive_key.explain(key_path, run_directory, runner=runner)
            if key_away
            else away
        )
        checks.append(
            Check(
                "key-file",
                key_ok or key_away and absent == away,
                (
                    f"key file is readable: {key_path}"
                    if key_ok
                    else (
                        (f"{away} to use it" if absent == away else absent)
                        if key_away
                        else (
                            "configured key file is missing, unreadable, or a "
                            f"symlink: {key_path}"
                        )
                    )
                ),
            )
        )

    checks.extend(_rclone_checks(config, runner, runtime_dir))
    checks.extend(app_discovery_checks(root))
    udevmon_found, udevmon_actions = udevmon_checks(config, runner)
    checks.extend(udevmon_found)
    checks.extend(
        boundvault_checks(
            config,
            udevmon_actions,
            runner,
            retired=_retired_drives(run_directory),
            runtime_dir=runtime_dir,
        )
    )
    checks.append(
        integration_check(
            config,
            home=root,
            config_home=Path(
                environ.get("XDG_CONFIG_HOME") or root / ".config"
            ),
            run_directory=run_directory,
            udevmon_actions=udevmon_actions,
        )
    )
    if config.require_encrypted:
        try:
            ok, detail = (
                encrypted_hub_probe(config)
                if encrypted_hub_probe is not None
                else _encrypted_hub(config, runner)
            )
        except (
            OSError,
            subprocess.SubprocessError,
            ConfigError,
            ValueError,
        ) as exc:
            ok, detail = False, str(exc)
        checks.append(
            Check(
                "encrypted-hub",
                ok,
                (
                    "hub is on an encrypted filesystem"
                    if ok
                    else f"hub encryption check failed: {detail}"
                ),
            )
        )
    if swap_probe is None:

        def swap_probe() -> tuple[bool, str]:
            return _swap_encryption(runner)

    try:
        ok, detail = swap_probe()
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        ok, detail = False, str(exc)
    checks.append(
        Check(
            "encrypted-swap",
            ok,
            (
                "swap is absent or encrypted"
                if ok
                else f"swap is not verified encrypted: {detail}"
            ),
        )
    )
    if keyring_probe is None:
        keyring_probe = _diagnostic_keyring_probe(runner)
    try:
        ok, detail = keyring_probe()
    except (
        OSError,
        subprocess.SubprocessError,
        RuntimeError,
        ValueError,
    ) as exc:
        ok, detail = False, str(exc)
    checks.append(
        Check(
            "keyring-possession",
            ok,
            (
                "daemon user service can read a temporary diagnostic key"
                if ok
                else f"keyring possession check failed: {detail}"
            ),
        )
    )
    if config.sessions["enabled"]:
        checks.extend(session_checks(config, runtime_dir=runtime_dir))
    if config.relays:
        from kp_sync.relay.doctor import relay_checks

        checks.extend(Check(*item) for item in relay_checks(config))
    checks.extend(qt_checks(environ, runner))
    from kp_sync.desktop_entries import (
        gui_entry_paths,
        gui_entry_problem,
        relay_entry_path,
        relay_entry_problem,
    )

    if any(
        os.path.lexists(path)
        for path in gui_entry_paths(config, install_paths).values()
    ):
        # PLAN 38: the window's menu and login entries.
        problem = gui_entry_problem(config, install_paths)
        checks.append(
            Check(
                "gui:entry",
                problem is None,
                problem or "the window's desktop entries start this kp-sync",
            )
        )

    if config.relays or os.path.lexists(
        relay_entry_path(config, install_paths)
    ):
        # PLAN 39: the login entry follows autostart = true.
        problem = relay_entry_problem(config, install_paths)
        checks.append(
            Check(
                "relay:autostart",
                problem is None,
                problem or "the relays' login entry matches the profile",
            )
        )
    if history:
        # Opt-in: it reads every history store ("Database identity").
        from kp_sync.history_command import history_store_checks

        checks.extend(
            Check(*item)
            for item in history_store_checks(
                config,
                run_directory=run_dir(
                    config.profile, xdg_runtime_dir=runtime_dir
                ),
            )
        )
    if self_test:
        from kp_sync.sessions.diagnostic import self_test as session_self_test

        try:
            session_self_test(
                config,
                runtime_directory=run_dir(
                    config.profile, xdg_runtime_dir=runtime_dir
                ),
                runner=runner,
            )
        except (
            OSError,
            RuntimeError,
            ValueError,
            subprocess.SubprocessError,
        ) as exc:
            checks.append(Check("session:self-test", False, str(exc)))
        else:
            checks.append(
                Check(
                    "session:self-test",
                    True,
                    "confined localhost SFTP put/get passed; key removed",
                )
            )
    return checks


def _daemon_service(exec_start: str) -> str:
    return (
        "[Unit]\n"
        "Description=kp-sync synchronization daemon\n"
        # boundvault.target: its services withdraw the credentials, so
        # they stop after the final sync. Nothing without boundvault.
        "After=default.target boundvault.target\n\n"
        "[Service]\n"
        "Type=simple\n"
        f"ExecStart={exec_start}\n"
        "Restart=on-failure\n"
        "RestartSec=2s\n"
        # cli.EXIT_CONFIG: an unreadable profile stays unreadable.
        "RestartPreventExitStatus=78\n"
        "KeyringMode=shared\n"
        "TimeoutStopSec=90\n"
        "PassEnvironment=DISPLAY WAYLAND_DISPLAY "
        "DBUS_SESSION_BUS_ADDRESS XAUTHORITY XDG_RUNTIME_DIR\n"
    )


def _socket_unit(path: str, service: str) -> str:
    return (
        "[Unit]\n"
        "Description=kp-sync control socket\n\n"
        "[Socket]\n"
        f"ListenStream={path}\n"
        "SocketMode=0600\n"
        "DirectoryMode=0700\n"
        "RemoveOnStop=true\n"
        f"Service={service}\n\n"
        "[Install]\n"
        "WantedBy=sockets.target\n"
    )


def _path_unit(path: str, service: str) -> str:
    return (
        "[Unit]\n"
        "Description=Watch the kp-sync hub database\n\n"
        "[Path]\n"
        f"PathChanged={path}\n"
        f"Unit={service}\n"
        "MakeDirectory=false\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


def _timer_unit(service: str, interval: int) -> str:
    return (
        "[Unit]\n"
        "Description=Periodic kp-sync idle synchronization\n\n"
        "[Timer]\n"
        "OnStartupSec=1min\n"
        f"OnUnitActiveSec={interval}s\n"
        "Persistent=true\n"
        f"Unit={service}\n\n"
        "[Install]\n"
        "WantedBy=timers.target\n"
    )


def _sync_service(exec_start: str) -> str:
    return (
        "[Unit]\n"
        "Description=One kp-sync idle synchronization\n\n"
        "[Service]\n"
        "Type=oneshot\n"
        f"ExecStart={exec_start}\n"
        "PassEnvironment=DISPLAY WAYLAND_DISPLAY "
        "DBUS_SESSION_BUS_ADDRESS XAUTHORITY XDG_RUNTIME_DIR\n"
    )


def _systemd_path(value: str) -> str:
    if "\n" in value or "\r" in value or "\x00" in value:
        raise ValueError("hub path contains a control character")
    # systemd takes the rest of the line as the path: it expands only
    # specifiers there, and does not undo quotes or escapes.
    return value.replace("%", "%%")


def _create_missing(path: Path, *, mode: int) -> None:
    """Create ``path`` (at ``mode``) and its missing parents (at 0755).

    ``mkdir(parents=True)`` would give the parents the umask's mode,
    which a 002 umask makes group-writable and every later check then
    refuses; a mode given to ``mkdir`` loses only the umask's bits.
    """
    missing = []
    for component in [path, *path.parents]:
        if os.path.lexists(component):
            break
        missing.append(component)
    for component in reversed(missing):
        try:
            component.mkdir(mode=mode if component == path else 0o755)
        except FileExistsError:
            pass
        except OSError as exc:
            raise InstallError(
                f"cannot create installation directory {component}: {exc}"
            ) from exc


def _ensure_safe_directory(path: Path, *, create: bool = True) -> None:
    path = path.expanduser()
    if not path.is_absolute():
        raise InstallError(f"installation directory must be absolute: {path}")
    if ".." in path.parts:
        raise InstallError(
            f"installation path must not traverse parent directories: {path}"
        )
    components = [Path(path.anchor)]
    for part in path.parts[1:]:
        components.append(components[-1] / part)
    for component in components:
        try:
            metadata = component.lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise InstallError(
                f"cannot inspect installation path {component}: {exc}"
            ) from exc
        if stat.S_ISLNK(metadata.st_mode):
            raise InstallError(
                f"refusing symlink in installation path: {component}"
            )
        if not stat.S_ISDIR(metadata.st_mode):
            raise InstallError(
                f"installation path component is not a directory: {component}"
            )
        if metadata.st_mode & 0o022:
            raise InstallError(
                f"installation path is group- or world-writable: {component}"
            )
    if not create:
        return
    _create_missing(path, mode=0o700)
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise InstallError(
            f"cannot create installation directory {path}: {exc}"
        ) from exc
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or metadata.st_mode & 0o022
    ):
        raise InstallError(
            f"installation directory is not safely user-owned: {path}"
        )
    for component in components:
        if not os.path.lexists(component):
            continue
        metadata = component.lstat()
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(
            metadata.st_mode
        ):
            raise InstallError(
                f"refusing unsafe installation path component: {component}"
            )
        if metadata.st_mode & 0o022:
            raise InstallError(
                f"installation path is group- or world-writable: {component}"
            )


def _safe_write(path: Path, content: str) -> Path:
    _ensure_safe_directory(path.parent)
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        metadata = None
    except OSError as exc:
        raise InstallError(
            f"cannot inspect installation file {path}: {exc}"
        ) from exc
    if metadata is not None and (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or metadata.st_mode & 0o022
    ):
        raise InstallError(
            f"refusing unsafe existing installation file: {path}"
        )
    try:
        atomic_write(path, content)
    except OSError as exc:
        raise InstallError(
            f"cannot write installation file {path}: {exc}"
        ) from exc
    return path


def _read_regular_file(path: Path) -> str:
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise InstallError(f"cannot open {path}: {exc}") from exc
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
            or metadata.st_mode & 0o022
        ):
            raise InstallError(f"unsafe file permissions or owner: {path}")
        with os.fdopen(descriptor, encoding="utf-8") as source:
            descriptor = -1
            try:
                return source.read()
            except UnicodeDecodeError as exc:
                raise InstallError(f"{path} is not UTF-8 text") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)


def _path_check(name: str, path: Path, success: str) -> Check:
    try:
        contents = _read_regular_file(path)
    except (OSError, InstallError) as exc:
        return Check(name, False, f"{path} is missing or unsafe: {exc}")
    if not contents:
        return Check(name, False, f"{path} is empty")
    return Check(name, True, success)


def _probe_control_socket(path: Path) -> tuple[bool, str]:
    try:
        metadata = path.lstat()
    except OSError as exc:
        return False, str(exc)
    if not stat.S_ISSOCK(metadata.st_mode):
        return False, "control path is not a Unix socket"
    if (
        metadata.st_uid != os.getuid()
        or stat.S_IMODE(metadata.st_mode) & 0o077
    ):
        return False, "control socket owner or permissions are unsafe"
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(3)
    try:
        client.connect(str(path))
        client.sendall(
            b'{"version":1,"command":"status","wait":true,"ui":"none"}\n'
        )
        response = bytearray()
        while len(response) < 1024 * 1024 + 1:
            chunk = client.recv(16384)
            if not chunk:
                break
            response.extend(chunk)
            if b"\n" in response:
                break
    except OSError as exc:
        return False, str(exc)
    finally:
        client.close()
    try:
        reply = json.loads(response.split(b"\n", 1)[0])
    except (ValueError, IndexError):
        return False, "daemon returned no valid JSON-lines protocol reply"
    if not isinstance(reply, dict) or reply.get("version") != 1:
        return False, "daemon protocol version does not match client version 1"
    if not any(key in reply for key in ("ok", "result", "error", "status")):
        return False, "daemon returned an unrecognized protocol reply"
    return True, "protocol version 1"


def _keepassxc_reload_enabled(ini: configparser.ConfigParser) -> bool:
    for section in ini.sections():
        for option in (
            "AutoReloadOnChange",
            "AutoReloadDatabase",
            "ReloadOnChange",
        ):
            if ini.has_option(section, option):
                return ini.getboolean(section, option, fallback=False)
    return True


def _reach_doctor_check(endpoint, config_path) -> Check | None:
    """Run the reach check after a working probe; they must agree."""
    from kp_sync.engine import _reach_check

    reach = _reach_check(endpoint)
    if reach is None:
        return None
    name = f"reach:{endpoint.name}"
    target, why = reach.target(config_path)
    if target is None:
        return Check(name, True, f"reach check skipped: {why}")
    verdict = reach.run(config_path)
    if verdict.ok:
        return Check(name, True, f"reach check connects to {target}")
    return Check(
        name,
        False,
        f"reach check fails but rclone reaches the cloud "
        f'({verdict.reason}); set reach_check = "HOST:PORT" for this '
        "endpoint, or reach_check = false",
    )


def _rclone_checks(
    config: Config, runner: Callable, runtime_dir=None
) -> list[Check]:
    checks: list[Check] = []
    for endpoint in config.endpoints:
        # Hold the credentials lock shared while rclone uses the copy.
        with ExitStack() as stack:
            if endpoint.type != "rclone" or not endpoint.enabled:
                continue
            remote = endpoint.remote or ""
            configured = f"{remote.split(':', 1)[0]}:"
            argv = ["rclone", "listremotes"]
            config_path = None
            if endpoint.rclone_config is not None:
                from kp_sync.paths import run_dir
                from kp_sync.rclone_credentials import RcloneCredentials

                credentials = RcloneCredentials(
                    endpoint.name,
                    endpoint.rclone_config,
                    run_dir(config.profile, xdg_runtime_dir=runtime_dir),
                )
                try:
                    credentials.refresh()
                    if not credentials.external_present():
                        raise OSError("external config not published")
                    config_path = stack.enter_context(credentials.in_use())
                except (OSError, RuntimeError, ValueError):
                    checks.append(
                        Check(
                            f"rclone:{endpoint.name}",
                            True,
                            "WARNING: rclone credentials unavailable "
                            f"({endpoint.rclone_config} is not published)",
                        )
                    )
                    continue
                argv.extend(("--config", config_path))
            try:
                listing = _run(
                    runner,
                    argv,
                    timeout=endpoint.timeout,
                    rclone_config=config_path,
                )
                remotes = {
                    line.strip()
                    for line in listing.stdout.splitlines()
                    if line.strip()
                }
                if listing.returncode or configured not in remotes:
                    raise RuntimeError(
                        f"configured remote {configured} is unavailable"
                    )
                checks.append(
                    _rclone_probe_check(
                        endpoint, config, configured, config_path, runner
                    )
                )
                if not checks[-1].ok:
                    continue
                if _whole_drive(endpoint, config_path):
                    checks.append(
                        Check(
                            f"rclone:{endpoint.name}:scope",
                            True,
                            f"WARNING: the rclone access of {configured} "
                            "opens the whole Google Drive (scope = drive) to "
                            "whoever gets its file; one with scope = "
                            "drive.file sees only what was put there with "
                            "it, which is enough unless another app creates "
                            "the database file",
                        )
                    )
                reach = _reach_doctor_check(endpoint, config_path)
                if reach is not None:
                    checks.append(reach)
            except (
                OSError,
                subprocess.SubprocessError,
                RuntimeError,
                ValueError,
            ) as exc:
                checks.append(
                    Check(
                        f"rclone:{endpoint.name}",
                        False,
                        "rclone remote/probe check failed for "
                        f"{remote}: {exc}",
                    )
                )
    if not any(
        item.type == "rclone" and item.enabled for item in config.endpoints
    ):
        checks.append(
            Check("rclone", True, "no enabled rclone endpoint is configured")
        )
    return checks


def _whole_drive(endpoint, config_path) -> bool:
    """Whether an rclone file gives access to a whole Google Drive.

    Reads only ``type`` and ``scope`` of the endpoint's remote, and
    says nothing of a file it cannot read, such as an encrypted one.
    """
    if config_path is None:
        usual = Path(
            os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
        )
        places = (
            usual / "rclone/rclone.conf",
            Path.home() / ".config/rclone/rclone.conf",
            Path.home() / ".rclone.conf",
        )
        path = os.environ.get("RCLONE_CONFIG") or next(
            (place for place in places if place.is_file()), places[0]
        )
    else:
        path = config_path
    settings = configparser.RawConfigParser(strict=False)
    try:
        settings.read_string(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, configparser.Error):
        return False  # never the error: it may quote the file
    remote = (endpoint.remote or "").split(":", 1)[0]
    if settings.get(remote, "type", fallback="") != "drive":
        return False
    # rclone takes an absent or empty scope for "drive".
    scope = settings.get(remote, "scope", fallback="") or "drive"
    return "drive" in (part.strip() for part in scope.split(","))


def _rclone_probe_check(
    endpoint, config: Config, configured: str, config_path, runner
) -> Check:
    """Probe the database as a sync does, telling an empty folder apart.

    A generated probe lists the remote root (PLAN 16): a database not
    yet in an existing folder is a warning (a sync installs it only
    under the conditions in step 2 of the sync algorithm),
    a missing folder fails with the ``rclone mkdir`` hint. A custom
    probe command is only run.
    """
    name = f"rclone:{endpoint.name}"
    probe = RcloneEndpoint(
        endpoint.name,
        endpoint.remote,
        database_name=config.db_name,
        rclone_config=config_path,
        probe=endpoint.probe,
        runner=runner,
        timeout=endpoint.timeout,
        readonly=endpoint.readonly,
    )
    if endpoint.probe is not None:
        argv = [
            arg.replace("{remote}", probe.database_remote)
            for arg in endpoint.probe
        ]
        if config_path is not None:
            argv.extend(("--config", config_path))
        probed = _run(
            runner, argv, timeout=endpoint.timeout, rclone_config=config_path
        )
        if probed.returncode:
            raise RuntimeError(
                f"remote probe failed (exit status {probed.returncode})"
            )
        return Check(
            name,
            True,
            f"rclone remote {configured} and its database probe work",
        )
    try:
        found = probe.probe()
    except EndpointMissing as exc:
        if "rclone mkdir" in str(exc):
            return Check(
                name,
                False,
                f"remote folder {probe.root} does not exist: create it with "
                f"`rclone mkdir {probe.root}` or correct `remote`",
            )
        raise RuntimeError(str(exc)) from exc
    except EndpointUnavailable as exc:
        raise RuntimeError(f"remote probe failed: {exc}") from exc
    if found is None:
        return Check(
            name,
            True,
            f"WARNING: no {config.db_name} in {probe.root} yet; "
            + (
                "a sync installs the current version there once that "
                "folder's history store is read and holds this database's "
                "history or none"
                if not endpoint.readonly
                else "this read-only endpoint stays unreachable"
            ),
        )
    return Check(
        name, True, f"rclone remote {configured} and its database probe work"
    )


def _run(
    runner: Callable, argv: list[str], *, timeout: float, rclone_config=None
) -> subprocess.CompletedProcess:
    from kp_sync.rclone_env import rclone_environment

    options = {}
    if rclone_config is not None:
        options["env"] = rclone_environment(rclone_config)
    return logged(runner)(
        argv,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        **options,
    )


def _encrypted_hub(config: Config, runner: Callable) -> tuple[bool, str]:
    try:
        require_encrypted_hub(config.hub, runner=runner)
    except ConfigError as exc:
        return False, str(exc)
    return True, "encrypted block device"


def _swap_encryption(runner: Callable) -> tuple[bool, str]:
    swaps_file = Path("/proc/swaps")
    try:
        lines = swaps_file.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return False, f"cannot read {swaps_file}: {exc}"
    devices = [line.split()[0] for line in lines[1:] if line.split()]
    unprotected: list[str] = []
    for device in devices:
        if device.startswith("/dev/zram"):
            continue
        try:
            result = _run(
                runner,
                [
                    "lsblk",
                    "--json",
                    "--inverse",
                    "--output",
                    "NAME,TYPE",
                    device,
                ],
                timeout=5,
            )
            if result.returncode:
                unprotected.append(device)
                continue
            if not encrypted_devices(json.loads(result.stdout)):
                unprotected.append(device)
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            unprotected.append(device)
    if unprotected:
        return False, "unencrypted or unverifiable swap: " + ", ".join(
            unprotected
        )
    return True, (
        "no swap is active"
        if not devices
        else "all active swap is encrypted or zram"
    )


def _host_identity_check(config: Config, directory: Path) -> Check:
    """Show the hub's alias and identity, or why they are unsafe."""
    from kp_sync.host_identity import HUB_ID, hub_identity
    from kp_sync.state import HistoryState

    identity = hub_identity(config)
    if HUB_ID.fullmatch(identity) is None:
        return Check(
            "host",
            True,
            f"WARNING: no valid /etc/machine-id: this hub is known only by "
            f"its name, {config.host}, which no other machine may use",
        )
    message = f"{config.host} ({identity})"
    try:
        copies = HistoryState.load(directory / "state.json").copies
    except (OSError, ValueError, RuntimeError) as exc:
        return Check("host", True, f"WARNING: {message}; {exc}")
    same = sorted(
        key
        for key, record in copies.items()
        if key != identity
        and HUB_ID.fullmatch(key)
        and record.host == config.host
    )
    if same:
        message = (
            f"WARNING: {message}: {', '.join(same)} has the same `host` "
            "(another machine, or this one before its hub moved or it was "
            "reinstalled); the names only tell them apart for you"
        )
    return Check("host", True, message)


def _diagnostic_keyring_probe(
    runner: Callable,
) -> Callable[[], tuple[bool, str]]:
    def probe() -> tuple[bool, str]:
        import linux_keyctl as keyctl

        from linux_keyctl import (
            KEY_POS_READ,
            KEY_POS_SEARCH,
            KEY_POS_SETATTR,
            KEY_POS_WRITE,
            KEY_SPEC_USER_KEYRING,
        )

        from kp_sync.credentials import link_user_keyring

        # As the password cache does: otherwise this process may not
        # possess the key, and could neither time it out nor revoke it.
        link_user_keyring(keyctl)
        description = f"kp-sync:doctor:{uuid.uuid4().hex}".encode("ascii")
        token = os.urandom(32)
        key_id: int | None = None
        failure = ""
        try:
            key_id = keyctl.add_key(
                description,
                token,
                KEY_SPEC_USER_KEYRING,
                b"user",
            )
            keyctl.set_timeout(key_id, 60)
            keyctl.set_perm(
                key_id,
                KEY_POS_READ
                | KEY_POS_SEARCH
                | KEY_POS_WRITE
                | KEY_POS_SETATTR,
            )
            command = shutil.which("keyctl") or "keyctl"
            try:
                result = logged(runner)(
                    [
                        "systemd-run",
                        "--user",
                        "--pipe",
                        "--wait",
                        "--collect",
                        "--property=KeyringMode=shared",
                        "--",
                        command,
                        "pipe",
                        str(key_id),
                    ],
                    capture_output=True,
                    text=False,
                    timeout=10,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise RuntimeError(
                    f"systemd-run keyring read failed: {exc}"
                ) from exc
            if result.returncode:
                stderr = result.stderr or b""
                failure = (
                    stderr.decode("utf-8", "replace").strip()
                    or "systemd-run keyring read failed"
                )
            elif result.stdout != token:
                failure = (
                    "daemon-shared user keyring returned a different "
                    "diagnostic key"
                )
        except (
            OSError,
            subprocess.SubprocessError,
            AttributeError,
            TypeError,
        ) as exc:
            failure = str(exc)
        finally:
            if key_id is not None:
                try:
                    keyctl.revoke(key_id)
                except OSError as exc:
                    failure = (
                        f"temporary diagnostic key could not be revoked: {exc}"
                        if not failure
                        else (
                            f"{failure}; temporary diagnostic key "
                            f"revoke failed: {exc}"
                        )
                    )
        return (not failure, failure or "temporary key round-trip succeeded")

    return probe
