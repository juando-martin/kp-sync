# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Set up a key drive through boundvault (``kp-sync drive-setup``).

The drive itself, signed, names kp-sync's action and may carry the
cloud credentials; this computer registers what the action runs. On the
computer that seals drives, the drive is listed, sealed if it must be,
and served. On any other computer a drive sealed elsewhere is only
registered here and served. kp-sync names bundles that exist and never
decides which computers can read them.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from kp_sync import boundvault, locked_key, rclone_choice, udevmon
from kp_sync.drive_setup import (
    DriveSetupError,
    _profile_args,
    check_mount,
    database_line,
    identify_mount,
    own_actions,
    runs,
    selects_profile,
    serial_warning,
)
from kp_sync.drives import DriveError, drive_identity
from kp_sync.log import logged

#: What prepares a drive on the computer that seals, whatever way that
#: computer uses for its own drives.
SEAL_COMMAND = "kp-sync drive-setup --seal-only MOUNTPOINT NAME"


def _seal_command(name: str) -> str:
    """``SEAL_COMMAND`` for a drive that names the action ``name``."""
    if name == boundvault.ACTION:
        return SEAL_COMMAND
    return SEAL_COMMAND.replace("--seal-only", f"--seal-only --action {name}")


Runner = Callable[..., subprocess.CompletedProcess]


@dataclass
class SealedPlan:
    """What ``drive-setup`` will do through boundvault."""

    device: str
    identity: str
    mount: Path
    #: The identity as boundvault writes it, its serial not encoded.
    raw: str
    lines: list[str] = field(default_factory=list)
    steps: list[dict] = field(default_factory=list)
    seal: bool = False
    #: The action's name on the drive and here.
    action_name: str = boundvault.ACTION
    #: Every action that the drive will name.
    carries: list[str] = field(default_factory=list)
    #: kp-sync's action, and whether it must be registered or replaced.
    action: dict = field(default_factory=dict)
    register: bool = False
    #: Prepare the drive for other computers; this one is not to use it.
    seal_only: bool = False
    #: About ``rclone_config``: for a dry run, which asks nothing.
    hints: list[str] = field(default_factory=list)
    #: Bundles of which the drive needs one to open the profile's key
    #: file, and will have none.
    key_bundles: list[str] = field(default_factory=list)


def _udevmon_actions(runner: Runner) -> list[dict]:
    try:
        return udevmon.Udevmon(runner).actions()
    except udevmon.NotInstalled:
        return []


def route(
    config, *, force_udevmon: bool = False, runner: Runner = subprocess.run
) -> tuple[boundvault.Boundvault | None, str | None]:
    """Whether this profile's key drives go through boundvault here.

    They do when boundvault is installed, unless the profile still has
    its udevmon actions: each computer moves when its user moves it.

    Returns:
        boundvault, or ``None`` for udevmon; and a remark to show.

    Raises:
        DriveSetupError: If both ways are active, or would be.
    """
    tool = boundvault.Boundvault(runner)
    try:
        registered = own_actions(tool.actions(), config)
    except boundvault.NotInstalled:
        return None, None
    except boundvault.BoundvaultError as exc:
        registered, problem = {}, exc
    else:
        problem = None
    ours = bool(registered)
    try:
        legacy = any(
            action.get("enabled", True)
            and selects_profile(action.get("run"), config)
            for action in _udevmon_actions(runner)
        )
    except udevmon.UdevmonError as exc:
        # Too old or broken: the udevmon way says so and refuses.
        if ours:
            raise DriveSetupError(str(exc)) from exc
        return None, None
    if ours and (legacy or force_udevmon):
        raise DriveSetupError(
            "boundvault runs this profile's key drives here"
            + (
                " and udevmon's actions do too, so each event would come "
                "twice; remove one of them: the udevmon actions with "
                "udevmon actions remove NAME, or the other with "
                if legacy
                else "; to use udevmon instead, first run "
            )
            + " and ".join(
                f"boundvault action remove {name}" for name in registered
            )
        )
    if force_udevmon:
        return None, None
    if legacy:
        return None, (
            "boundvault is installed, but this profile still uses udevmon's "
            "actions here, so this drive is registered with udevmon. To "
            "prepare a drive for computers that use boundvault, run "
            f"{SEAL_COMMAND} on the computer that seals."
        )
    if problem is not None:
        raise DriveSetupError(
            f"{problem}; or use --udevmon to register the drive with udevmon"
        ) from problem
    return tool, None


def _names(entries) -> str:
    return ", ".join(entries) or "none"


def _choose_bundles(
    shown: dict, config, bundles: tuple[str, ...], rclone: bool
) -> list[str]:
    """The existing bundles that the user asked the drive to carry."""
    known = [bundle["name"] for bundle in shown["bundles"]]
    unknown = [name for name in bundles if name not in known]
    if unknown:
        raise DriveSetupError(
            f"boundvault has no bundle {', '.join(unknown)} (it has: "
            f"{_names(known)}); make it in boundvault's source folder and "
            "give it to the computers that may read it"
        )
    chosen = list(dict.fromkeys(bundles))
    if rclone:
        found = rclone_choice.rclone_bundles(shown, config)
        if not set(found) & set(chosen):
            if len(found) != 1:
                raise DriveSetupError(
                    "no boundvault bundle holds an rclone configuration; "
                    "make one in its source folder and give it to the "
                    "computers that may read it"
                    if not found
                    else "several boundvault bundles hold an rclone "
                    f"configuration ({_names(found)}); choose with "
                    "--bundle NAME"
                )
            chosen += found
    return chosen


def _carried(state: dict) -> str:
    parts = [f"action {name}" for name in state.get("actions") or ()]
    for bundle in state.get("bundles") or ():
        readers = list(bundle.get("hosts") or ())
        if bundle.get("other_keys"):
            readers.append(f"{bundle['other_keys']} unknown key(s)")
        parts.append(
            f"bundle {bundle['name']} (readable on {_names(readers)})"
        )
    return "; ".join(parts) or "nothing"


def _add_key_bundle(result, tool, shown, config, chosen: list[str]) -> None:
    """Add the bundle with what opens an encrypted key file."""
    found = locked_key.key_bundles(
        tool, config, shown, others=result.seal_only
    )
    if set(found) & set(chosen):
        return
    if len(found) != 1:
        raise DriveSetupError(
            "no boundvault bundle holds an unlocking key for the key file; "
            "make one with boundvault source new-key NAME BUNDLE"
            if not found
            else "several boundvault bundles hold an unlocking key "
            f"({_names(found)}); choose with --bundle NAME"
        )
    chosen += found


def _note_missing_key(result, tool, shown, config, after: dict) -> None:
    carried = [b["name"] for b in after.get("bundles") or ()]
    try:
        missing = locked_key.missing_bundles(tool, config, shown, carried)
    except boundvault.BoundvaultError as exc:
        result.lines.append(f"Whether it opens the key file: {exc}.")
        return
    if missing:
        result.key_bundles = missing
        result.lines.append(
            "The drive will not open this profile's encrypted key file: "
            f"that needs the bundle {' or '.join(missing)} (--key-file)."
        )


def _plan_seal(
    result, tool, shown, config, name, bundles, rclone, key_file
) -> None:
    """Plan on the computer that seals drives."""
    lines = result.lines
    listed = shown["drive"].get("name")
    if listed is None and not boundvault.NAME.match(name):
        raise DriveSetupError(
            f"boundvault cannot use the name {name!r}: {boundvault.NAME_RULE}"
        )
    if listed not in (None, name):
        lines.append(
            f"boundvault: the drive is already listed as {listed!r}; that "
            "name is kept."
        )
    result.device = listed or name
    chosen = _choose_bundles(shown, config, bundles, rclone)
    if key_file:
        _add_key_bundle(result, tool, shown, config, chosen)
    change = {
        "do": "drive-set",
        "name": result.device,
        "add_actions": [result.action_name],
    }
    if chosen:
        change["add_bundles"] = chosen
    result.steps = [
        {
            "do": "drive-add",
            "name": result.device,
            "mountpoint": str(result.mount),
        },
        change,
    ]
    preview = tool.source_apply(result.steps, dry_run=True)
    lines += [
        f"boundvault: {item['text']}."
        for item in preview["changes"]
        if item.get("changed")
    ]
    drive = next(d for d in preview["drives"] if d["name"] == result.device)
    result.carries = list((drive["after"] or {}).get("actions") or ())
    # Unknown is not "up to date": it is sealed then too.
    result.seal = drive["seal_needed"] is not False
    if drive["now"]:
        lines.append(
            f"boundvault: the drive has now: {_carried(drive['now'])}."
        )
    if result.seal:
        lines.append(f"boundvault: after sealing: {_carried(drive['after'])}.")
        lines.append(
            "boundvault: seal the drive ("
            + (
                "; ".join(drive.get("reasons") or ())
                or "it cannot tell whether the drive is up to date"
            )
            + "); a window may ask for the signing key's passphrase."
        )
    else:
        lines.append("boundvault: the drive need not be sealed again.")
    if not result.seal_only:
        _note_missing_key(result, tool, shown, config, drive["after"] or {})
        result.hints = (
            _hints_after_seal(config, shown, drive["after"] or {})
            if result.seal
            else _hints(config, tool, result.mount)
        )


def _places_here(tool, mount: Path) -> list[str] | None:
    """The files a sealed drive has for this computer.

    Returns:
        ``None`` if this boundvault cannot tell.

    Raises:
        BoundvaultError: Also if a bundle for this computer cannot be
            opened now, as without its key: no file proves nothing then.
    """
    if rclone_choice.FEATURE not in tool.features():
        return None
    found = tool.inspect(mount)
    for bundle in found.get("bundles") or ():
        if bundle.get("problem") and bundle.get("state") != "other-computer":
            raise boundvault.BoundvaultError(
                f"bundle {bundle['name']}: {bundle['problem']}"
            )
    return rclone_choice.inspected_places(found)


NOT_TOLD = (
    "This boundvault cannot tell which files the drive publishes, so "
    "whether the profile's rclone_config fits was not checked; kp-sync "
    "doctor does while the drive is plugged in."
)


def _hints(config, tool, mount: Path) -> list[str]:
    """What a dry run says about a drive that is sealed as it stays."""
    folder = rclone_choice.runtime_folder()
    if folder is None or not rclone_choice.rclone_endpoints(config):
        return []
    try:
        places = _places_here(tool, mount)
    except boundvault.BoundvaultError as exc:
        return [f"Whether rclone_config fits was not checked: {exc}."]
    if places is None:
        return [NOT_TOLD]
    return rclone_choice.explain(
        config, rclone_choice.choices(config, places, folder)
    )


def _hints_after_seal(config, shown: dict, after: dict) -> list[str]:
    """The same for a drive that is to be sealed first."""
    folder = rclone_choice.runtime_folder()
    if folder is None:
        return []
    # Several if its keys are listed more than once; none if not known.
    this = {h["name"] for h in shown.get("hosts") or () if h.get("self")}
    carried = {
        bundle["name"]
        for bundle in after.get("bundles") or ()
        if not this or this & set(bundle.get("hosts") or ())
    }
    places = [
        place
        for bundle in shown["bundles"]
        if bundle["name"] in carried
        for place in rclone_choice.bundle_places(bundle)
    ]
    return rclone_choice.explain(
        config,
        rclone_choice.choices(config, places, folder),
        when=(
            "Once sealed, the"
            if this
            else "Once sealed, and if this computer may read it, the"
        ),
    )


def _plan_sealed_elsewhere(result, tool, config, bundles, asked) -> None:
    """Plan on a computer that only receives drives."""
    name = result.action_name
    seal = f"run {_seal_command(name)} on the computer that seals your drives"
    if bundles or asked:
        raise DriveSetupError(
            "this computer does not seal drives, so it cannot choose what "
            f"one carries; {seal}, or use --udevmon to register it with "
            "udevmon"
        )
    try:
        found = tool.inspect(result.mount)
    except boundvault.BoundvaultError as exc:
        raise DriveSetupError(
            f"{exc}; {seal}, or use --udevmon to register it with udevmon"
        ) from exc
    result.carries = [action["name"] for action in found.get("actions") or ()]
    if name not in result.carries:
        raise DriveSetupError(
            f"the drive is sealed without the action {name} (it names: "
            f"{_names(result.carries)}); {seal}, or choose the one that "
            "means this profile with --action"
        )
    result.lines.append(
        f"boundvault: the drive is sealed by {found.get('signer')}; this "
        "computer does not seal drives, so its contents stay as they are."
    )
    if found.get("result") != "ok":
        result.lines.append(
            "boundvault: this computer cannot read all that it carries now ("
            f"{found.get('error') or found.get('result')})."
        )
    try:
        problem = locked_key.not_opened(tool, config, found)
    except boundvault.BoundvaultError as exc:
        problem = f"not checked: {exc}"
    if problem:
        result.lines.append(
            "Warning: the drive does not open this profile's encrypted key "
            f"file: {problem}."
        )


def _choose_action(
    actions: dict[str, dict], config, wanted: str | None, seal_only: bool
) -> str:
    """The name of the action, on the drive and on this computer.

    The user's choice, else the one the profile has here, else
    the usual one. A second action for the profile is refused, not
    exchanged: drives sealed for the first would stop working here.
    """
    if wanted is not None and not boundvault.NAME.match(wanted):
        raise DriveSetupError(
            f"boundvault cannot use the action name {wanted!r}: "
            f"{boundvault.NAME_RULE}"
        )
    own = own_actions(actions, config)
    if seal_only and wanted:
        return wanted  # for other computers: it may mean anything here
    if wanted is None and len(own) == 1:
        return next(iter(own))
    name = wanted or boundvault.ACTION
    if set(own) - {name}:
        remove = " or ".join(f"boundvault action remove {n}" for n in own)
        raise DriveSetupError(
            f"this profile has the action {_names(own)} here already, and "
            "with two each event would come twice; "
            + (
                "leave out --action to use it, or, if its drives are to be "
                f"sealed for {name} instead, first run {remove}"
                if len(own) == 1
                else f"keep one: run {remove}"
            )
        )
    current = actions.get(name)
    if (
        not seal_only
        and current is not None
        and name not in own
        and not current.get("problem")
    ):
        raise DriveSetupError(
            f"boundvault's action {name} runs something else on this "
            f"computer ({' '.join(map(str, runs(current) or ()))}); choose "
            "another name for this profile with --action NAME"
        )
    return name


def _other_profile(run):
    """Another action's configuration, or why it cannot be read."""
    from kp_sync.config import load_config
    from kp_sync.integration import _kp_sync_target

    kind, value = _kp_sync_target(run) or (None, None)
    if kind is None or "drive-sync" not in run:
        return None
    try:
        if kind == "profile":
            return load_config(profile=value)
        return load_config(value if kind == "config" else None)
    except (OSError, ValueError) as exc:
        return str(exc)


def _drive_files(config) -> dict[str, str]:
    """What a profile writes on a key drive, by what it is."""
    folder = Path(config.drives["directory"])
    return {
        "the database": str(folder / config.db_name),
        "the history folder": str(Path(config.baseline["dir"])),
    }


def _beside_others(result, actions: dict[str, dict], config) -> list[str]:
    """What to say of other profiles here that the drive names too.

    Each has its daemon, leases and markers, so both can use the drive,
    but not the same files on it.
    """
    lines = []
    for name in result.carries:
        if name == result.action_name or name not in actions:
            continue
        other = _other_profile(runs(actions[name]) or [])
        if other is None:
            continue  # not kp-sync's
        if isinstance(other, str):
            lines.append(
                f"Warning: the drive also runs the action {name} here, whose "
                f"profile cannot be read ({other}), so whether both would "
                "write the same files on the drive is not known."
            )
            continue
        mine, theirs = _drive_files(config), _drive_files(other)
        same = [what for what in mine if mine[what] == theirs[what]]
        if same:
            raise DriveSetupError(
                f"the drive also runs the action {name} here, and that "
                f"profile ({other.profile or 'the default one'}) uses "
                f"{' and '.join(same)} at the same place on it; give one of "
                "them another [drives] directory and [baseline] dir"
            )
        lines.append(
            f"The drive also runs the action {name} here (profile "
            f"{other.profile or 'default'}): both profiles are told when it "
            "comes and goes."
        )
        if config.drives["mode"] == other.drives["mode"] == "main":
            lines.append(
                "Warning: both profiles have [drives] mode = main, so both "
                "start and quit their applications with this drive."
            )
    return lines


def _plan_registration(result, actions, config, program) -> None:
    if not os.path.isabs(program):
        raise DriveSetupError(
            "this kp-sync's path is unknown, and boundvault needs it; run "
            "kp-sync by its full path"
        )
    wanted = boundvault.registration(program, _profile_args(config))
    result.action = wanted
    name = result.action_name
    current = actions.get(name)
    if current is not None:
        update = boundvault.update(current, wanted)
        if update is None:
            return
        result.action = update
    result.register = True
    result.lines.append(
        f"boundvault: {'register' if current is None else 'replace'} this "
        f"computer's action {name}: {program} "
        f"{' '.join(_profile_args(config) + ['drive-sync'])}."
    )


def sealing_tool(runner: Runner = subprocess.run) -> boundvault.Boundvault:
    """boundvault for ``--seal-only``, whatever way this computer uses.

    Raises:
        DriveSetupError: If it is not installed or not usable.
    """
    tool = boundvault.Boundvault(runner)
    try:
        tool.features()
    except boundvault.BoundvaultError as exc:
        raise DriveSetupError(f"--seal-only: {exc}") from exc
    return tool


def plan_sealed(
    config,
    mountpoint: str | os.PathLike[str],
    name: str,
    *,
    tool: boundvault.Boundvault,
    bundles: tuple[str, ...] = (),
    rclone: bool = False,
    key_file: bool = False,
    seal_only: bool = False,
    action: str | None = None,
    runner: Runner = subprocess.run,
    identify: Callable[[Path], str] | None = None,
    executable: str | None = None,
) -> SealedPlan:
    """What will happen; changes nothing.

    Raises:
        DriveSetupError: When the drive or the installation is not
            suitable.
    """
    from kp_sync.integration import installed_executable

    mount = check_mount(config, mountpoint)
    try:
        tool.require(*boundvault.SETUP_FEATURES)
        identity = identify_mount(mount, runner, identify)
        shown = tool.source_show(mount)
        serial = shown["drive"]["serial"]
        theirs = drive_identity(serial, shown["drive"]["fs_uuid"])
        if theirs != identity:
            raise DriveSetupError(
                f"boundvault identifies the drive at {mount} as {theirs}, "
                f"but lsblk as {identity}; nothing was changed"
            )
        result = SealedPlan(
            name, identity, mount, f"{serial}:{shown['drive']['fs_uuid']}"
        )
        actions = tool.actions()
        result.action_name = _choose_action(actions, config, action, seal_only)
        result.lines.append(f"Drive {identity} at {mount}.")
        if not seal_only:
            result.lines.append(database_line(config, mount))
        result.lines += serial_warning(serial)
        if shown["can_seal"]:
            result.seal_only = seal_only
            _plan_seal(
                result, tool, shown, config, name, bundles, rclone, key_file
            )
        elif seal_only:
            raise DriveSetupError(
                "this computer does not seal drives ("
                f"{shown.get('problem') or 'boundvault cannot seal here'}); "
                "nothing was changed"
            )
        else:
            _plan_sealed_elsewhere(
                result, tool, config, bundles, rclone or key_file
            )
            result.hints = _hints(config, tool, mount)
        if seal_only:
            result.lines.append(
                "Only the seal: this computer's configuration stays as it "
                "is and the drive is not attached. Run kp-sync drive-setup "
                "with it on each computer that uses boundvault."
            )
            return result
        _plan_registration(
            result, actions, config, executable or installed_executable()
        )
        result.lines += _beside_others(result, actions, config)
    except (boundvault.BoundvaultError, DriveError) as exc:
        raise DriveSetupError(f"{exc}; nothing was changed") from exc
    except (KeyError, TypeError, StopIteration) as exc:
        raise DriveSetupError(
            f"boundvault gave an answer that kp-sync cannot use ({exc!r}); "
            "nothing was changed"
        ) from exc
    if not _calls_boundvault(runner):
        result.lines.append(
            "Warning: udevmon does not call boundvault here, so the drive "
            "is not noticed when it is plugged in; run boundvault udevmon "
            "install."
        )
    result.lines.append(
        "boundvault: serve the drive now, which attaches it"
        + (
            " and starts the application."
            if config.drives["mode"] == "main"
            else "."
        )
    )
    return result


def _calls_boundvault(runner: Runner) -> bool:
    try:
        actions = _udevmon_actions(runner)
    except udevmon.UdevmonError:
        return True  # not known: no warning about a guess
    return any(
        isinstance(run := action.get("run"), list)
        and run
        and os.path.basename(str(run[0])) == "boundvault"
        for action in actions
    )


def preview_sealed(planned: SealedPlan) -> dict:
    """``drive-setup --dry-run --json`` for a drive of boundvault's."""
    return {
        "device": planned.device,
        "identity": planned.identity,
        "lines": planned.lines + planned.hints,
        "steps": [],
        "udevmon": None,
        "rclone": False,
        "boundvault": {
            "steps": [dict(step) for step in planned.steps],
            "seal": planned.seal,
            "action": planned.action_name,
            "register": planned.register,
            "seal_only": planned.seal_only,
            "key_bundles": list(planned.key_bundles),
        },
    }


def _attach(planned: SealedPlan, runner: Runner) -> None:
    """Run the arrival command as boundvault does for a new drive."""
    values = {
        "drive_id": planned.raw,
        "mountpoint": str(planned.mount),
        "reason": "mounted",
    }
    command = [
        values.get(word[1:-1], word) if word[:1] == "{" else word
        for word in planned.action["arrived"]
    ]
    try:
        done = logged(runner)(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=planned.action["timeout"],
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise DriveSetupError(f"the drive was not attached: {exc}") from exc
    if done.returncode:
        raise DriveSetupError(
            "the drive was not attached: "
            + ((done.stderr or "").strip() or f"status {done.returncode}")
        )


def apply_sealed(
    planned: SealedPlan,
    *,
    tool: boundvault.Boundvault,
    out: Callable[[str], None] = print,
    enrol: Callable[[str], dict] | None = None,
    runner: Runner = subprocess.run,
    config=None,
    ask: rclone_choice.Ask | None = None,
    restart=None,
) -> int:
    """Carry out a plan: enrol, register, list, seal and serve.

    ``ask`` is given only with a user at the terminal, who can then also
    type the signing key's passphrase there.
    Before it is served, ``ask`` may let the user name the drive's
    rclone configuration in ``config``'s file (``restart`` replaces how
    a running daemon takes that up).

    The drive is enrolled and the action registered before the seal, so
    that whatever starts the drive's service then finds both.

    Raises:
        DriveSetupError: When a step failed; the message says what is
            done already. Running the command again completes it.
    """
    if planned.seal_only:
        enrol = None
    if enrol is not None and enrol(planned.identity).get("changed"):
        out(
            "The drive was decommissioned; it is enrolled again in the "
            "history."
        )
    done = "the drive is as it was; run the command again"
    try:
        if planned.register:
            tool.register(planned.action_name, planned.action)
        if planned.steps:
            reply = tool.source_apply(planned.steps, dry_run=False)
            if not planned.seal and any(
                drive.get("name") == planned.device
                and drive.get("seal_needed") is not False
                for drive in reply.get("drives") or ()
            ):
                raise DriveSetupError(
                    "the drive must be sealed after all, which was not "
                    "planned: something changed meanwhile; run the command "
                    "again"
                )
        if planned.seal:
            done = (
                "boundvault's source folder has the change, but the drive is "
                "not sealed with it; run the command again"
            )
            tool.seal(planned.mount, terminal=ask is not None)
            out("The drive is sealed.")
        if planned.seal_only:
            out("Done. Nothing else was changed on this computer.")
            return 0
        done = "run the command again to attach it"
        if config is not None:
            _offer_rclone(planned, tool, config, out, ask, runner, restart)
            locked_key.offer(
                tool,
                config,
                planned.mount,
                out=out,
                ask=ask,
                runner=runner,
                restart=restart,
            )
        # A drive that is served already gets its action again only if
        # something changed, and then as "resealed", which starts
        # nothing: attach it here instead.
        known = tool.known(planned.raw)
        served = tool.start(planned.mount)
    except boundvault.BoundvaultError as exc:
        raise DriveSetupError(f"{exc}; {done}") from exc
    for bundle in served.get("bundles") or ():
        if bundle.get("problem"):
            out(f"Warning: bundle {bundle['name']}: {bundle['problem']}.")
    if served.get("target") is False:
        out(
            "Warning: systemd does not know boundvault.target, so the cloud "
            "credentials may go too early at shutdown; run boundvault "
            "udevmon install."
        )
    if known:
        _attach(planned, runner)
    else:
        _check_attached(served, planned.action_name)
    out(
        "Done. The drive is being synchronized in the background; check "
        "with kp-sync status."
    )
    return 0


def _offer_rclone(planned, tool, config, out, ask, runner, restart) -> None:
    """Offer the drive's rclone configuration before it is served.

    Serving starts the daemon, which reads the profile only then.
    """
    folder = rclone_choice.runtime_folder()
    if folder is None or not rclone_choice.rclone_endpoints(config):
        return
    try:
        places = _places_here(tool, planned.mount)
    except boundvault.BoundvaultError as exc:
        # Serving the drive, next, fails for what matters.
        out(f"Whether rclone_config fits was not checked: {exc}.")
        return
    if places is None:
        out(NOT_TOLD)
        return
    rclone_choice.offer(
        config,
        rclone_choice.choices(config, places, folder),
        out=out,
        ask=ask,
        runner=runner,
        restart=restart,
    )


def _check_attached(served: dict, name: str) -> None:
    """Raise unless boundvault ran kp-sync's action without an error."""
    ours = next(
        (
            action
            for action in served.get("actions") or ()
            if action.get("name") == name
        ),
        {},
    )
    if ours.get("registered") and not ours.get("error"):
        return
    raise DriveSetupError(
        "the drive was not attached: "
        + (ours.get("error") or "boundvault did not run kp-sync's action")
        + "; the journal has the details (journalctl --user -u "
        "'boundvault-*')"
    )
