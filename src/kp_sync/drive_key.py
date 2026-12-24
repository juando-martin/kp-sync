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
from pathlib import Path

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


def comes_with_drive(path: str | os.PathLike[str] | None) -> bool:
    """Whether a key file's path is in boundvault's runtime folder."""
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if path is None or not runtime:
        return False
    folder = Path(os.path.normpath(Path(runtime) / "boundvault"))
    return folder in Path(os.path.normpath(path)).parents


def is_away(path: str | os.PathLike[str] | None) -> bool:
    """Whether a key file that comes with a drive is absent now."""
    return comes_with_drive(path) and not os.path.isfile(path)


def require(path: str | os.PathLike[str] | None) -> None:
    """Raise :class:`KeyFileAway` if the key file waits for a drive.

    Also asked after a failure to open a database: the file may have
    left while it was read, and then the failure says nothing about the
    password or the copy.
    """
    if is_away(path):
        raise KeyFileAway(path)
