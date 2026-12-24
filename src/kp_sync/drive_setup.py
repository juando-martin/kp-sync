# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Prepare a key drive for this profile (``kp-sync drive-setup``).

The command never writes a database itself. It checks the plugged
drive, registers it with udevmon in kp-sync's drop-in (adding this
profile's attach/detach or up/down actions when they are missing) as
one ``udevmon apply``, and asks udevmon to run the drive's actions now.
The usual attach then synchronizes the drive: an empty drive receives
the current database and history through the engine's normal checked
install (``RENAME_NOREPLACE``); a drive that already holds a database
is classified and merged like any other copy, never overwritten.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from kp_sync import boundvault, udevmon
from kp_sync.drives import (
    DriveError,
    drive_identity,
    has_no_serial,
    identify_drive,
)

ENROLS_AGAIN = (
    "If the shared history has this drive decommissioned, setup enrols it "
    "again."
)


class DriveSetupError(RuntimeError):
    """The drive cannot be set up safely; nothing was changed."""


@dataclass
class Plan:
    """What ``drive-setup`` will do: lines to show, udevmon steps."""

    device: str
    lines: list[str] = field(default_factory=list)
    steps: list[list[str]] = field(default_factory=list)
    identity: str = ""


def _profile_args(config) -> list[str]:
    if config.profile:
        return ["--profile", config.profile]
    if config.source is not None:
        return ["--config", str(config.source)]
    return []


def selects_profile(run, config) -> bool:
    """Whether a udevmon ``run`` is this profile's ``drive-sync``.

    The default profile's may name ``config.toml`` or no profile.
    """
    from kp_sync.desktop_entries import _is_default_source
    from kp_sync.integration import _kp_sync_target

    if not isinstance(run, list) or not all(isinstance(w, str) for w in run):
        return False
    target = _kp_sync_target(run)
    if target is None or "drive-sync" not in run:
        return False
    kind, value = target
    if config.profile:
        return kind == "profile" and value == config.profile
    default = config.source is None or _is_default_source(config)
    if kind == "default":
        return default
    return (
        kind == "config"
        and config.source is not None
        and Path(value).expanduser().resolve() == config.source.resolve()
    )


def runs(action: dict):
    """The command that tells whose a boundvault action is."""
    return action.get("arrived") or action.get("withdrawing")


def own_actions(actions: dict[str, dict], config) -> dict[str, dict]:
    """The registered boundvault actions that run this profile.

    There should be one at most; its name is the user's choice.
    """
    return {
        name: action
        for name, action in sorted(actions.items())
        if selects_profile(runs(action), config)
    }


def action_names(actions: dict[str, dict], config) -> list[str]:
    """The names by which drives call this profile, as far as known.

    Without a registered action the usual name, unless it runs
    something else here.
    """
    own = own_actions(actions, config)
    if own:
        return list(own)
    usual = actions.get(boundvault.ACTION)
    return [] if usual and runs(usual) else [boundvault.ACTION]


def _key_drive_tag(actions: list[dict], config) -> str:
    """The udevmon tag that selects this profile's drive actions.

    A profile keeps the tag its actions already use. Otherwise the
    first profile gets ``keepass`` and later ones ``keepass-PROFILE``,
    so one profile's drives never run another profile's actions.
    """
    from kp_sync.integration import _kp_sync_target

    others = False
    for action in actions:
        run = action.get("run")
        if not isinstance(run, list) or "drive-sync" not in run:
            continue
        if not all(isinstance(w, str) for w in run):
            continue
        if _kp_sync_target(run) is None:
            continue
        tags = action.get("tags") or []
        if selects_profile(run, config):
            if len(tags) == 1 and isinstance(tags[0], str):
                return tags[0]
        elif "keepass" in tags:
            others = True
    return f"keepass-{config.profile or 'default'}" if others else "keepass"


def _same_program(one: str, other: str) -> bool:
    return os.path.realpath(one) == os.path.realpath(other)


def check_mount(config, mountpoint: str | os.PathLike[str]) -> Path:
    """Return the drive's mount point if this profile can use it."""
    mount = Path(mountpoint).expanduser().resolve()
    if not mount.is_dir():
        raise DriveSetupError(f"not a mounted directory: {mount}")
    if not any(
        endpoint.type == "file" and endpoint.source == "runtime"
        for endpoint in config.endpoints
    ):
        raise DriveSetupError(
            "this profile has no pendrive endpoint "
            '(type = "file", source = "runtime")'
        )
    if not os.access(mount, os.W_OK):
        raise DriveSetupError(f"the drive is not writable: {mount}")
    return mount


def identify_mount(mount: Path, runner, identify=None) -> str:
    """Return the drive's identity as ``drive-sync`` will check it."""
    return (identify or (lambda m: identify_drive(m, runner=runner)))(mount)


def database_line(config, mount: Path) -> str:
    """What the first sync does with the drive's database."""
    database = mount / config.drives["directory"] / config.db_name
    relative = database.relative_to(mount)
    if database.exists():
        return (
            f"It already holds {relative}: the first sync merges it with "
            "the current database if they differ; it is never overwritten."
        )
    return (
        f"The first sync writes the current database to {relative} and the "
        "shared history next to it."
    )


def serial_warning(serial) -> list[str]:
    """A warning line for a stick whose serial number is made up."""
    if not has_no_serial(serial):
        return []
    return [
        f"Warning: this drive has no serial number (it reports "
        f"{serial.strip()!r}, as does every stick of its model); do not "
        "clone it, format each key drive separately."
    ]


def plan(
    config,
    mountpoint: str | os.PathLike[str],
    name: str,
    *,
    rclone: bool = False,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    identify: Callable[[Path], str] | None = None,
    executable: str | None = None,
) -> Plan:
    """Return what will happen and the ``udevmon apply`` steps.

    ``executable`` is how actions name kp-sync (default: this program's
    absolute path, as for the units).

    Raises:
        DriveSetupError: When the drive or the installation is not
            suitable; nothing has been changed.
    """
    from kp_sync.integration import installed_executable

    mount = check_mount(config, mountpoint)
    tool = udevmon.Udevmon(runner)
    try:
        tool.require(*udevmon.SETUP_FEATURES)
    except udevmon.UdevmonError as exc:
        raise DriveSetupError(
            f"{exc}; or register the drive by hand (examples/README.md) and "
            "attach it with kp-sync attach"
        ) from exc
    identity = identify_mount(mount, runner, identify)
    try:
        seen = tool.identify(str(mount))
        devices = {
            device["name"]: device
            for device in tool.devices()
            if isinstance(device.get("name"), str)
        }
        actions = tool.actions()
    except udevmon.UdevmonError as exc:
        raise DriveSetupError(str(exc)) from exc
    # udevmon's raw values match its devices; their encoded identity
    # must be the one lsblk gives kp-sync.
    serial, fs_uuid = seen.get("drive_serial"), seen.get("fs_uuid")
    try:
        theirs = drive_identity(serial, fs_uuid)
    except DriveError as exc:
        raise DriveSetupError(
            f"udevmon's identity of the drive at {mount} is not usable: "
            f"{exc}; nothing was changed"
        ) from exc
    if theirs != identity:
        raise DriveSetupError(
            f"udevmon identifies the drive at {mount} as {theirs}, but lsblk "
            f"as {identity}; its actions would pass an identity drive-sync "
            "refuses, so nothing was changed"
        )
    mode = config.drives["mode"]
    program = executable or installed_executable()
    result = Plan(device=name, identity=identity)
    lines, steps = result.lines, result.steps
    lines += [
        f"Drive {identity} at {mount}.",
        database_line(config, mount),
        *serial_warning(serial),
    ]
    existing = next(
        (
            device_name
            for device_name, device in devices.items()
            if (device.get("match") or {}).get("fs_uuid") == fs_uuid
            and (device.get("match") or {}).get("drive_serial") == serial
        ),
        None,
    )
    key_tag = _key_drive_tag(actions, config)
    tags = [key_tag] + (["rclone"] if rclone else [])
    if existing is None:
        if name in devices:
            raise DriveSetupError(
                f"udevmon already has a device named {name!r} for another "
                "drive; choose another name"
            )
        if seen.get("match") is None:
            raise DriveSetupError(
                f"udevmon cannot make a device from {mount}: "
                f"{seen.get('problem') or 'no match'}"
            )
        steps.append(
            [
                "devices",
                "add",
                name,
                "--from-mountpoint",
                str(mount),
                *[part for tag in tags for part in ("--tag", tag)],
                "--file",
                udevmon.DROP_IN,
            ]
        )
        lines.append(
            f"udevmon: add device {name!r} (tags {', '.join(tags)}) to "
            f"config.d/{udevmon.DROP_IN}.toml."
        )
    else:
        result.device = existing
        status = devices[existing].get("status")
        if status in {"ignored", "disabled"}:
            steps.append(["devices", "enable", existing])
            lines.append(
                f"udevmon: device {existing!r} is {status}; enable it."
            )
        present = set(devices[existing].get("tags") or [])
        missing_tags = [tag for tag in tags if tag not in present]
        if missing_tags:
            steps.append(["devices", "tag", existing, *missing_tags])
        lines.append(
            f"udevmon: the drive is already device {existing!r}"
            + (
                f"; add tag(s) {', '.join(missing_tags)}."
                if missing_tags
                else "."
            )
        )
    profile_actions = [
        action
        for action in actions
        if selects_profile(action.get("run"), config)
    ]
    for action in profile_actions:
        if action.get("enabled") is False:
            # As good as missing: the drive would never be attached.
            if action.get("dropin") == udevmon.DROP_IN:
                steps.append(["actions", "enable", action["name"]])
                lines.append(
                    f"udevmon: action {action['name']!r} is disabled; "
                    "enable it."
                )
            else:
                lines.append(
                    f"udevmon: action {action.get('name')!r} ("
                    f"{action.get('file')}) is disabled; it is not in "
                    "kp-sync's drop-in, so it is left as it is: enable it "
                    "for the drive to be attached."
                )
        found = action.get("program")
        if found and _same_program(found, program):
            continue
        if found:
            lines.append(
                f"udevmon: action {action.get('name')!r} runs {found}, not "
                f"this kp-sync ({program}); it is left as it is."
            )
        elif not os.path.isabs(program):
            lines.append(
                f"udevmon: action {action.get('name')!r} leaves kp-sync to "
                f"its {action.get('program_lookup') or 'lookup'}, and this "
                "kp-sync's path is unknown; name it by its full path."
            )
        elif action.get("dropin") != udevmon.DROP_IN:
            lines.append(
                f"udevmon: action {action.get('name')!r} ("
                f"{action.get('file')}) cannot find kp-sync; it is not in "
                f"kp-sync's drop-in, so it is left as it is: name {program} "
                "in it."
            )
        else:
            steps.append(
                ["actions", "set", action["name"], "--", program]
                + action["run"][1:]
            )
            lines.append(
                f"udevmon: action {action['name']!r} cannot find kp-sync; "
                f"name it by its full path, {program}."
            )
    names = {action.get("name") for action in actions}
    for event, on, words in (
        (
            "up",
            "startup,mounted",
            ["--drive-id", "{drive_serial}:{fs_uuid}", "{mountpoint}"],
        ),
        ("down", "unmounted", ["--drive-id", "{drive_serial}:{fs_uuid}"]),
    ):
        if any(event in action["run"] for action in profile_actions):
            continue
        base = {
            ("secondary", "up"): "keepass-attach",
            ("secondary", "down"): "keepass-detach",
            ("main", "up"): "keepass-up",
            ("main", "down"): "keepass-down",
        }[(mode, event)]
        action_name = (
            base
            if key_tag == "keepass"
            else f"{base}-{config.profile or 'default'}"
        )
        if action_name in names:
            action_name = f"{base}-{config.profile or 'default'}"
        steps.append(
            [
                "actions",
                "add",
                on,
                "--tag",
                key_tag,
                "--name",
                action_name,
                "--lock",
                "keydisk",
                "--timeout",
                "120",
                "--notify-on-failure",
                "--file",
                udevmon.DROP_IN,
                "--",
                program,
                *_profile_args(config),
                "drive-sync",
                event,
                "--mode",
                mode,
                *words,
            ]
        )
        lines.append(
            f"udevmon: add action {action_name!r} (drive-sync {event} "
            f"--mode {mode}) to config.d/{udevmon.DROP_IN}.toml."
        )
    # Existing up actions decide what the trigger does, not the default.
    up_modes = {
        action["run"][action["run"].index("--mode") + 1]
        for action in profile_actions
        if "up" in action["run"] and "--mode" in action["run"][:-1]
    }
    starts = "main" in up_modes if up_modes else mode == "main"
    try:
        own = tool.own_step()
    except udevmon.UdevmonError:
        own = None
    if own is not None:
        steps.append(own)
        lines.append(
            f"udevmon: mark config.d/{udevmon.DROP_IN}.toml as managed by "
            "kp-sync, so udevmon's own editor leaves its entries alone."
        )
    if not steps:
        lines.append("udevmon: nothing to change.")
    lines.append(
        f"udevmon: run {result.device!r}'s actions now, which attaches it"
        + (" and starts the application." if starts else ".")
    )
    return result


def preview(
    config,
    mountpoint,
    name: str,
    *,
    rclone: bool = False,
    key_file: bool = False,
    bundles: tuple[str, ...] = (),
    force_udevmon: bool = False,
    seal_only: bool = False,
    action: str | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    identify: Callable[[Path], str] | None = None,
    executable: str | None = None,
) -> dict:
    """What ``drive-setup --dry-run`` shows, as data; changes nothing.

    Returns:
        ``device`` (the udevmon name), ``identity``
        (``SERIAL:FS_UUID``), ``lines`` (the explanation shown as
        text), ``steps`` (the
        ``udevmon apply`` steps, argument lists; empty when udevmon's
        configuration is already complete), ``udevmon`` (udevmon's own
        dry-run text, or ``None`` without steps) and ``rclone``.
        Through boundvault also ``boundvault`` (its ``steps``,
        the ``action``'s name, and whether to ``seal`` and
        ``register``).

    Raises:
        DriveSetupError: As for :func:`setup`.
    """
    from kp_sync import drive_sealing

    if seal_only and force_udevmon:
        raise DriveSetupError("--seal-only and --udevmon exclude each other")
    if seal_only:
        tool, remark = drive_sealing.sealing_tool(runner), None
    else:
        tool, remark = drive_sealing.route(
            config, force_udevmon=force_udevmon, runner=runner
        )
    if tool is not None:
        sealed = drive_sealing.plan_sealed(
            config,
            mountpoint,
            name,
            tool=tool,
            bundles=tuple(bundles),
            rclone=rclone,
            key_file=key_file,
            seal_only=seal_only,
            action=action,
            runner=runner,
            identify=identify,
            executable=executable,
        )
        return drive_sealing.preview_sealed(sealed)
    if bundles:
        raise DriveSetupError(
            "--bundle is for boundvault, which this profile does not use here"
        )
    if key_file:
        raise DriveSetupError(
            "--key-file is for boundvault, which this profile does not use "
            "here"
        )
    if action:
        raise DriveSetupError(
            "--action is for boundvault, which this profile does not use here"
        )
    planned = plan(
        config,
        mountpoint,
        name,
        rclone=rclone,
        runner=runner,
        identify=identify,
        executable=executable,
    )
    dry_run = None
    if planned.steps:
        try:
            dry_run = udevmon.Udevmon(runner).apply(
                planned.steps, dry_run=True
            )
        except udevmon.UdevmonError as exc:
            raise DriveSetupError(str(exc)) from exc
    return {
        "device": planned.device,
        "identity": planned.identity,
        "lines": ([remark] if remark else []) + planned.lines,
        "steps": [list(step) for step in planned.steps],
        "udevmon": dry_run,
        "rclone": rclone,
    }


def setup(
    config,
    mountpoint,
    name: str,
    *,
    rclone: bool = False,
    key_file: bool = False,
    bundles: tuple[str, ...] = (),
    force_udevmon: bool = False,
    seal_only: bool = False,
    action: str | None = None,
    dry_run: bool = False,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    identify: Callable[[Path], str] | None = None,
    out: Callable[[str], None] = print,
    enrol: Callable[[str], dict] | None = None,
    executable: str | None = None,
    ask: Callable[[str, int], int | None] | None = None,
    restart=None,
) -> int:
    """Plan and (unless ``dry_run``) run the drive setup.

    ``ask`` answers whether to write the drive's ``rclone_config`` to
    the profile (see :func:`kp_sync.rclone_choice.offer`).

    ``enrol`` lifts a decommissioning marker for the drive's identity
    (``SyncEngine.enrol_drive``) before udevmon attaches it; without
    it a decommissioned drive stays untouched.

    Raises:
        DriveSetupError: When the setup is refused (nothing changed) or
            udevmon could not attach the drive (its configuration is
            then saved, as the message says).
    """
    from kp_sync import drive_sealing

    if seal_only and force_udevmon:
        raise DriveSetupError("--seal-only and --udevmon exclude each other")
    if seal_only:
        tool, remark = drive_sealing.sealing_tool(runner), None
    else:
        tool, remark = drive_sealing.route(
            config, force_udevmon=force_udevmon, runner=runner
        )
    if tool is not None:
        sealed = drive_sealing.plan_sealed(
            config,
            mountpoint,
            name,
            tool=tool,
            bundles=tuple(bundles),
            rclone=rclone,
            key_file=key_file,
            seal_only=seal_only,
            action=action,
            runner=runner,
            identify=identify,
            executable=executable,
        )
        for line in sealed.lines:
            out(line)
        if sealed.key_bundles and ask is not None and not dry_run:
            several = sealed.key_bundles
            answer = ask(
                (
                    f"Add the bundle {several[0]} to the drive?"
                    if len(several) == 1
                    else f"Add which bundle ({', '.join(several)})?"
                ),
                len(several),
            )
            if answer is not None:
                return setup(
                    config,
                    mountpoint,
                    name,
                    rclone=rclone,
                    bundles=(*bundles, several[answer]),
                    action=action,
                    runner=runner,
                    identify=identify,
                    out=out,
                    enrol=enrol,
                    executable=executable,
                    ask=ask,
                    restart=restart,
                )
        if dry_run:
            for line in sealed.hints:
                out(line)
            if not seal_only:
                out(ENROLS_AGAIN)
            out("Dry run: nothing was changed.")
            return 0
        return drive_sealing.apply_sealed(
            sealed,
            tool=tool,
            out=out,
            enrol=enrol,
            runner=runner,
            config=config,
            ask=ask,
            restart=restart,
        )
    if bundles:
        raise DriveSetupError(
            "--bundle is for boundvault, which this profile does not use here"
        )
    if key_file:
        raise DriveSetupError(
            "--key-file is for boundvault, which this profile does not use "
            "here"
        )
    if action:
        raise DriveSetupError(
            "--action is for boundvault, which this profile does not use here"
        )
    planned = plan(
        config,
        mountpoint,
        name,
        rclone=rclone,
        runner=runner,
        identify=identify,
        executable=executable,
    )
    if remark:
        out(remark)
    for line in planned.lines:
        out(line)
    if rclone:
        out(
            "Drives tagged rclone also need udevmon's rclone-config "
            "drop-in (contrib/rclone-config in udevmon)."
        )
    tool = udevmon.Udevmon(runner)
    if dry_run:
        if planned.steps:
            try:
                out(tool.apply(planned.steps, dry_run=True))
            except udevmon.UdevmonError as exc:
                raise DriveSetupError(str(exc)) from exc
        out(ENROLS_AGAIN)
        out("Dry run: nothing was changed.")
        return 0
    if enrol is not None:
        result = enrol(planned.identity)
        if result.get("changed"):
            out(
                "The drive was decommissioned; it is enrolled again in the "
                "history."
            )
    if planned.steps:
        try:
            out(tool.apply(planned.steps))
        except udevmon.UdevmonError as exc:
            raise DriveSetupError(str(exc)) from exc
    try:
        problem = udevmon.trigger_problem(tool.trigger(planned.device))
    except udevmon.UdevmonError as exc:
        problem = str(exc)
    if problem is not None:
        raise DriveSetupError(
            f"udevmon could not attach the drive: {problem}. "
            + (
                "udevmon's configuration is saved; "
                if planned.steps
                else "udevmon's configuration was already complete; "
            )
            + "the drive attaches the next time it is plugged in, or now "
            f"with udevmon trigger {planned.device} once that is fixed"
        )
    out(
        "Done. The drive is being synchronized in the background; check "
        "with kp-sync status."
    )
    return 0
