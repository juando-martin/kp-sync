# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Match the profile's ``rclone_config`` with what boundvault publishes.

The profile alone decides which rclone configuration kp-sync uses; a
key drive only publishes one. ``drive-setup`` offers to name it in the
profile, and never does so without a yes. See "Whose rclone
configuration" in the endpoints design chapter.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

#: What a drive's rclone configuration is called, in any folder.
FILE_NAME = "rclone.conf"
#: The boundvault feature that tells a drive's files before serving it.
FEATURE = "inspect-files"

# Asks a question; with a count, which one (from 0), else 0 for yes.
Ask = Callable[[str, int], "int | None"]


def runtime_folder(
    runtime_dir: str | os.PathLike[str] | None = None,
) -> Path | None:
    """Where boundvault publishes files; ``None`` if nowhere."""
    runtime = runtime_dir or os.environ.get("XDG_RUNTIME_DIR")
    return Path(runtime) / "boundvault" if runtime else None


def rclone_endpoints(config) -> list:
    """The profile's enabled rclone endpoints."""
    return [e for e in config.endpoints if e.type == "rclone" and e.enabled]


def rclone_places(config, places: Iterable[str]) -> list[str]:
    """Those of a drive's file places that are rclone configurations.

    Known by their name: ``rclone.conf``, or the name of a file that
    the profile uses.
    """
    names = {FILE_NAME} | {
        endpoint.rclone_config.name
        for endpoint in config.endpoints
        if endpoint.type == "rclone" and endpoint.rclone_config is not None
    }
    return sorted({p for p in places if p.rpartition("/")[2] in names})


def rclone_bundles(shown: dict, config) -> list[str]:
    """The bundles of ``source show`` that hold an rclone config."""
    return [
        bundle["name"]
        for bundle in shown.get("bundles") or ()
        if rclone_places(config, bundle_places(bundle))
        or any(
            item.get("env") == "RCLONE_CONFIG"
            for item in bundle.get("items") or ()
        )
    ]


def bundle_places(bundle: dict) -> list[str]:
    """The file places of a bundle in ``source show``."""
    return [
        item["dest"]
        for item in bundle.get("items") or ()
        if isinstance(item.get("dest"), str)
    ]


def inspected_places(found: dict) -> list[str]:
    """The file places in ``inspect``, of what can be opened here."""
    return [
        place
        for bundle in found.get("bundles") or ()
        for place in bundle.get("files") or ()
    ]


@dataclass(frozen=True)
class Choice:
    """A published configuration that one endpoint could use."""

    endpoint: str
    path: Path
    current: Path | None = None

    @property
    def line(self) -> str:
        """The line for the endpoint in the profile's file."""
        text = json.dumps(str(self.path), ensure_ascii=False)
        return f"rclone_config = {text}"

    def describe(self) -> str:
        """The endpoint, the line, and what it would replace."""
        instead = f" (now {self.current})" if self.current else ""
        return f"endpoint {self.endpoint}: {self.line}{instead}"


def choices(config, places: Iterable[str], folder: Path) -> list[Choice]:
    """What the profile could use; empty if it uses one already."""
    paths = [folder / place for place in rclone_places(config, places)]
    endpoints = rclone_endpoints(config)
    if any(endpoint.rclone_config in paths for endpoint in endpoints):
        return []
    return [
        Choice(endpoint.name, path, endpoint.rclone_config)
        for endpoint in endpoints
        for path in paths
    ]


def _file(config) -> str:
    return str(config.source) if config.source else "the profile"


def explain(config, found: list[Choice], *, when: str = "") -> list[str]:
    """What to tell the user about ``found``; nothing if it is empty."""
    if not found:
        return []
    return [
        f"{when or 'The'} drive publishes an rclone configuration that this "
        f"profile does not use. To use it, {_file(config)} needs "
        + ("this line:" if len(found) == 1 else "one of these lines:"),
        *(f"  {choice.describe()}" for choice in found),
    ]


def write(config, choice: Choice) -> None:
    """Put the line in the profile's file, and change nothing else.

    Raises:
        ConfigError: If the file cannot be changed; it is as it was.
    """
    from kp_sync.config_edit import (
        ConfigEditError,
        edit_config,
        profile_path,
    )

    if config.source is None and not config.profile:
        raise ConfigEditError("this configuration has no file to change")

    def change(document) -> None:
        for entry in document.get("endpoints") or ():
            if entry.get("name") == choice.endpoint:
                entry["rclone_config"] = str(choice.path)
                return
        raise ConfigEditError(f"no endpoint {choice.endpoint} in the file")

    edit_config(
        config.source or profile_path(config.profile),
        change,
        profile=config.profile,
    )


def _take_effect(config, runner, restart) -> str:
    """Have a running daemon use the new line, or say what is left."""
    from kp_sync.daemon_restart import restart_when_idle
    from kp_sync.services import ServiceError

    options = f" --profile {config.profile}" if config.profile else ""
    left = (
        "it uses the new line only after a restart: run kp-sync"
        f"{options} service restart daemon"
    )
    try:
        outcome, reasons = (restart or restart_when_idle)(
            config, runner=runner
        )
    except (ServiceError, OSError, RuntimeError) as exc:
        return f"The daemon could not be restarted ({exc}); {left}."
    if outcome == "restarted":
        return "The daemon was restarted and uses it now."
    if outcome == "not running":
        return "The daemon will use it when it starts."
    return (
        f"Not finished: the daemon is busy ({'; '.join(reasons)}), and "
        f"{left} once that is over."
    )


def offer(
    config,
    found: list[Choice],
    *,
    out: Callable[[str], None],
    ask: Ask | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    restart=None,
) -> bool:
    """Show the line and write it after a yes; whether it was written.

    A no is respected: one's own configuration is a valid choice. With
    nobody to ask (``ask`` is ``None``) the line is only shown.
    """
    from kp_sync.config import ConfigError

    if not found:
        return False
    for number, line in enumerate(explain(config, found)):
        out(f"{line} [{number}]" if number and len(found) > 1 else line)
    if ask is None:
        out("Nobody to ask: the profile stays as it is.")
        return False
    answer = ask(
        (
            "Write it to the profile?"
            if len(found) == 1
            else "Which one shall be written to the profile?"
        ),
        len(found),
    )
    if answer is None:
        out("The profile stays as it is.")
        return False
    try:
        write(config, found[answer])
    except (ConfigError, OSError) as exc:
        out(f"The profile was not changed ({exc}); add the line by hand.")
        return False
    out(f"Written to {_file(config)}.")
    out(_take_effect(config, runner, restart))
    return True
