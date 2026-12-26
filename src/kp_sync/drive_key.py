# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""A key file that is there only while a key drive is plugged in.

boundvault can publish the decrypted key file in its runtime folder
while the drive is in, and takes it away with the drive. An absent key
file there is nothing to repair or to ask about: what needs it waits
for the drive. See "A key file that comes with a drive" in the
interaction chapter.
"""

import os
import subprocess
from pathlib import Path
from typing import Callable

#: The pending decision that means only that the drive is awaited.
DECISION = "key-file"


class KeyFileAway(RuntimeError):
    """The key file comes with a key drive that is not plugged in.

    Not an error of the credentials: neither the password nor any copy
    has been judged. It may also leave in the middle of a run.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        super().__init__(
            f"the key file {path} comes with a key drive; plug it in"
        )
        self.path = Path(path)


def folder() -> Path | None:
    """Where boundvault publishes files; ``None`` if nowhere."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime:
        return None
    return Path(os.path.normpath(Path(runtime) / "boundvault"))


def comes_with_drive(path: str | os.PathLike[str] | None) -> bool:
    """Whether a key file's path is in boundvault's runtime folder."""
    place = folder()
    if path is None or place is None:
        return False
    return place in Path(os.path.normpath(path)).parents


def is_away(path: str | os.PathLike[str] | None) -> bool:
    """Whether a key file that comes with a drive is absent now."""
    return comes_with_drive(path) and not os.path.isfile(path)


def explain(
    path: str | os.PathLike[str],
    run_directory: str | os.PathLike[str],
    *,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    identify: Callable[..., str] | None = None,
) -> str:
    """Why an absent key file is not there, for the user.

    Without a key drive, that it comes with one. With one plugged in,
    plugging it in is no advice: then what boundvault says of it.
    """
    from kp_sync.drives import DriveError, identify_drive, list_drives

    away = str(KeyFileAway(path))
    try:
        attached = list_drives(
            run_directory,
            remove_stale=False,
            identity_resolver=identify or identify_drive,
        )
    except (DriveError, OSError):
        return away
    if not attached:
        return away
    return (
        f"the key file {path} is absent although a key drive is plugged in: "
        + _problem(Path(path), runner)
    )


def _problem(path: Path, runner) -> str:
    """What ``boundvault status`` says about the file at ``path``."""
    from kp_sync.boundvault import Boundvault, BoundvaultError, undecided

    look = "see boundvault status"
    try:
        status = Boundvault(runner).json("status", "--json")
        dest = str(Path(os.path.normpath(path)).relative_to(folder()))
        found = [
            item
            for drive in status.get("drives") or ()
            for item in drive.get("locked") or ()
            if item.get("dest") == dest
        ]
        said = next((i["problem"] for i in found if i.get("problem")), None)
        if not found:
            said = undecided(status)
        if said:
            return f"{said} ({look})"
        if found or not any(
            "locked" in drive for drive in status.get("drives") or ()
        ):
            return look
        return f"the drive does not bring the key that opens it ({look})"
    except (BoundvaultError, AttributeError, TypeError, ValueError):
        return look


def require(path: str | os.PathLike[str] | None) -> None:
    """Raise :class:`KeyFileAway` if the key file waits for a drive.

    Also asked after a failure to open a database: the file may have
    left while it was read, and then the failure says nothing about the
    password or the copy.
    """
    if is_away(path):
        raise KeyFileAway(path)
