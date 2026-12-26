# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""boundvault's part of retiring a key drive (``kp-sync drive-retire``).

The history marker alone makes kp-sync leave a drive's database
untouched, and never waits for boundvault. But a sealed drive still
carries its bundles and names kp-sync's action until it is sealed
again, which only the computer that seals drives can do, with the drive
plugged in.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from kp_sync import boundvault
from kp_sync.drive_setup import action_names, own_actions, runs
from kp_sync.drives import DriveError, drive_identity, list_drives

Runner = Callable[..., subprocess.CompletedProcess]


@dataclass
class Listing:
    """What boundvault knows here; read only."""

    tool: boundvault.Boundvault
    can_seal: bool = False
    #: The profile's key drives go through boundvault on this computer.
    registered: bool = False
    #: What drives call this profile; retiring takes these names off.
    actions: list[str] = field(default_factory=list)
    #: The option to give again, if the user named the action.
    option: str = ""
    drives: dict[str, dict] = field(default_factory=dict)
    problem: str | None = None

    def named(self) -> dict[str, str]:
        """The listed drives' names and kp-sync identities."""
        result = {}
        for name, drive in self.drives.items():
            try:
                result[name] = drive_identity(
                    drive["serial"], drive["fs_uuid"]
                )
            except (DriveError, KeyError):
                continue  # not a drive kp-sync could have used
        return result


def listing(
    config, runner: Runner = subprocess.run, action: str | None = None
) -> Listing | None:
    """Ask boundvault, or return ``None`` where it is not installed.

    A problem is kept in the result: it never stops a retirement.
    ``action`` names the profile's action where it is not registered.

    Raises:
        ValueError: If ``action`` is not this profile's here.
    """
    result = Listing(boundvault.Boundvault(runner))
    try:
        actions = result.tool.actions()
        own = own_actions(actions, config)
        result.registered = bool(own)
        result.option = f" --action {action}" if action else ""
        result.actions = [action] if action else action_names(actions, config)
        if (
            action
            and action not in own
            and (own or runs(actions.get(action, {})))
        ):
            raise ValueError(
                f"--action {action}: that is not this profile's action here"
                + (f" ({', '.join(own)} is)" if own else "")
            )
        result.tool.require(*boundvault.SETUP_FEATURES)
        shown = result.tool.source_show()
        result.can_seal = shown["can_seal"] is True
        result.drives = {drive["name"]: drive for drive in shown["drives"]}
    except boundvault.NotInstalled:
        return None
    except boundvault.BoundvaultError as exc:
        result.problem = str(exc)
    except (KeyError, TypeError) as exc:
        result.problem = f"boundvault source show: unusable answer ({exc!r})"
    return result


def mountpoint_of(
    identity: str, run_directory: Path, runner: Runner = subprocess.run
) -> Path | None:
    """Where the drive is mounted now, as far as can be told."""
    from kp_sync.daemon.rescue import RescueError, removable_mounts
    from kp_sync.drives import identify_drive

    def resolver(mount):
        return identify_drive(mount, runner=runner)

    try:
        found = list_drives(
            run_directory, remove_stale=False, identity_resolver=resolver
        )
        found += removable_mounts(runner=runner)
    except (DriveError, RescueError, OSError):
        return None
    return next((d.mountpoint for d in found if d.identity == identity), None)


@dataclass
class Unsealing:
    """What is to be done with one drive."""

    listing: Listing
    name: str | None = None
    mount: Path | None = None
    #: The bundles the drive would keep, with who can read each.
    bundles: list[dict] = field(default_factory=list)
    #: Bundles still on the drive that the next seal takes off anyway.
    leaving: list[str] = field(default_factory=list)
    lines: list[str] = field(default_factory=list)

    @property
    def detaches(self) -> bool:
        """Whether retiring detaches a plugged drive by itself."""
        return self.name is not None or self.listing.registered

    def as_dict(self) -> dict:
        """For ``drive-retire --json``."""
        return {
            "name": self.name,
            "plugged_in": self.mount is not None,
            "bundles": [dict(bundle) for bundle in self.bundles],
            "lines": list(self.lines),
        }


def readers(bundle: dict) -> str:
    """The computers that can read a bundle, for people."""
    return ", ".join(bundle.get("hosts") or ()) or "no listed computer"


def _again(name: str, identity: str, option: str) -> str:
    return (
        "to seal it, plug it in and run kp-sync drive-retire "
        f"{name} --confirm {identity}{option}"
    )


def _left(identity: str) -> str:
    return (
        f"boundvault: until it is sealed again, drive {identity} still "
        "carries its credentials and names kp-sync's action, which leaves "
        "a retired drive alone. If the drive is lost, revoke its rclone "
        "token."
    )


def plan(
    known: Listing | None, identity: str, mount: Callable[[], Path | None]
) -> Unsealing | None:
    """What retiring ``identity`` does in boundvault; changes nothing.

    ``mount`` is only called for a drive that can be sealed again.
    """
    if known is None:
        return None
    result = Unsealing(known)
    lines = result.lines
    if known.problem:
        lines += [f"boundvault: {known.problem}.", _left(identity)]
        return result
    if not known.can_seal:
        if known.registered:
            lines += [
                "boundvault: this computer does not seal drives; run "
                "drive-retire on the one that does, with the drive plugged "
                "in, to take the action and the credentials off it.",
                _left(identity),
            ]
        return result
    result.name = next(
        (name for name, own in known.named().items() if own == identity), None
    )
    if result.name is None:
        lines.append(
            "boundvault: the drive is not in its source folder: nothing to "
            "change there."
        )
        return result
    drive = known.drives[result.name]
    after = drive.get("after") or {}
    result.bundles = [
        {"name": bundle["name"], "hosts": list(bundle.get("hosts") or ())}
        for bundle in after.get("bundles") or ()
    ]
    kept = {bundle["name"] for bundle in result.bundles}
    result.leaving = [
        bundle["name"]
        for bundle in (drive.get("now") or {}).get("bundles") or ()
        if bundle["name"] not in kept
    ]
    result.mount = mount()
    now = (drive.get("now") or {}).get("actions") or ()
    named = list(dict.fromkeys([*(after.get("actions") or ()), *now]))
    others = [name for name in named if name not in known.actions]
    if known.actions:
        lines.append(
            f"boundvault: drive {result.name!r} no longer names the action "
            f"{', '.join(known.actions)}; it stays listed, so that it can be "
            "sealed."
        )
    if others:
        lines.append(
            f"boundvault: it still names the action {', '.join(others)}, "
            "which is not known here as this profile's"
            + (
                "."
                if known.registered or set(named) & set(known.actions)
                else "; if one is, add --action NAME."
            )
        )
    if drive.get("problem"):
        lines.append(f"boundvault: {result.name!r}: {drive['problem']}.")
    lines += [
        f"boundvault: bundle {bundle['name']} (readable on "
        f"{readers(bundle)}) stays on it unless you say otherwise "
        f"(--drop-bundle {bundle['name']})."
        for bundle in result.bundles
    ]
    lines += [
        f"boundvault: bundle {name} is still on it but no longer listed for "
        "it in the source folder: sealing takes it off."
        for name in result.leaving
    ]
    if result.mount is None:
        lines += [
            "boundvault: the drive is not plugged in, so it is not sealed "
            f"now; {_again(result.name, identity, known.option)}.",
            _left(identity),
        ]
    else:
        lines.append(
            f"boundvault: seal the drive at {result.mount} again; a window "
            "may ask for the signing key's passphrase."
        )
    return result


def choose(
    planned: Unsealing | None,
    drop: tuple[str, ...],
    keep: tuple[str, ...],
    ask: Callable[[dict], bool] | None,
) -> list[str]:
    """The bundles to take off the drive.

    Each one not named by the options is asked for; without anybody to
    ask it stays.

    Raises:
        ValueError: If an option names a bundle the drive has not.
    """
    bundles = planned.bundles if planned is not None else []
    names = [bundle["name"] for bundle in bundles]
    leaving = planned.leaving if planned is not None else []
    unknown = [name for name in drop if name not in (*names, *leaving)]
    unknown += [name for name in keep if name not in names]
    if unknown:
        raise ValueError(
            f"boundvault lists no bundle {', '.join(unknown)} for this drive "
            f"(it has: {', '.join(names) or 'none'})"
        )
    if set(drop) & set(keep):
        raise ValueError("--drop-bundle and --keep-bundle name the same one")
    return [
        bundle["name"]
        for bundle in bundles
        if bundle["name"] in drop
        or (
            bundle["name"] not in keep
            and ask is not None
            and bool(ask(bundle))
        )
    ]


def apply(
    planned: Unsealing,
    drop: list[str],
    out: Callable[[str], None] = print,
    *,
    terminal: bool = False,
) -> str | None:
    """Change the source and seal the drive if it is there.

    ``terminal`` says that a user is there to type the passphrase.

    Returns:
        What went wrong, or ``None``. The drive is retired already.
    """
    if planned.name is None:
        for line in planned.lines:
            out(line)
        return None
    tool = planned.listing.tool
    drive = planned.listing.drives[planned.name]
    identity = planned.listing.named()[planned.name]
    change = {
        "do": "drive-set",
        "name": planned.name,
        "remove_actions": planned.listing.actions,
    }
    if drop:
        change["remove_bundles"] = drop
    steps = [change]
    if planned.mount is not None:
        # Already listed: this only has boundvault read the drive.
        steps.insert(
            0,
            {
                "do": "drive-add",
                "name": planned.name,
                "mountpoint": str(planned.mount),
            },
        )
    kept = [b for b in planned.bundles if b["name"] not in drop]
    names = ", ".join(planned.listing.actions)
    again = _again(planned.name, identity, planned.listing.option)
    try:
        reply = tool.source_apply(steps, dry_run=False)
        if planned.mount is None:
            out(
                "boundvault: the drive is not plugged in, so it is not "
                f"sealed again; {again}."
            )
            out(_left(identity))
        else:
            if reply["drives"][0]["seal_needed"] is not False:
                tool.seal(planned.mount, terminal=terminal)
            out(
                f"boundvault: drive {planned.name!r} is sealed"
                + (f" without the action {names}." if names else ".")
            )
            if tool.known(f"{drive['serial']}:{drive['fs_uuid']}"):
                # Its service then withdraws what the drive lost.
                tool.start(planned.mount)
    except boundvault.BoundvaultError as exc:
        out(_left(identity))
        return f"{exc}; {again}"
    except (KeyError, IndexError, TypeError) as exc:
        return f"boundvault gave an unusable answer ({exc!r})"
    finally:
        for bundle in kept:
            out(
                f"boundvault: bundle {bundle['name']} (readable on "
                f"{readers(bundle)}) stays on the drive; --drop-bundle "
                f"{bundle['name']} takes it off."
            )
    if planned.mount is not None:
        if drop:
            out(f"boundvault: taken off the drive: {', '.join(drop)}.")
        out(
            "Sealing again does not make old credentials on flash memory "
            "unreadable: revoke the rclone token of a drive that is lost or "
            "given away."
        )
    return None
