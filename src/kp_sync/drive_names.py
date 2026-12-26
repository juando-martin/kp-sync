# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The names that key drives have in boundvault and udevmon.

For display only: a drive is identified by ``SERIAL:FS_UUID``, and a
``[drives.aliases]`` name goes first. The names are a nicety, so
whatever goes wrong here only leaves them out. Both programs are asked
read-only, and neither asks for a passphrase then.
"""

from __future__ import annotations

import subprocess
from collections import Counter
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

Runner = Callable[..., subprocess.CompletedProcess]
#: Seconds to wait for each program, which answers in well under one.
TIMEOUT = 2.0


def find(*, runner: Runner | None = None) -> dict[str, str]:
    """The drives' names by ``SERIAL:FS_UUID``.

    boundvault's goes before udevmon's: where a drive is sealed, that is
    the name to give its commands, and what udevmon still has may be
    left from before. A name of two drives is not used.
    """
    run = runner or subprocess.run
    with ThreadPoolExecutor(2) as pool:
        sealed = pool.submit(_quietly, _boundvault, run)
        registered = pool.submit(_quietly, _udevmon, run)
        names = {**registered.result(), **sealed.result()}
    owners = Counter(names.values())
    return {i: name for i, name in names.items() if owners[name] == 1}


def name_drives(
    copies: dict[str, dict[str, Any]],
    ask: Callable[[], dict[str, str]] | None = None,
) -> dict[str, dict[str, Any]]:
    """``status``'s copies, with names for drives that have none.

    ``ask`` is :func:`find` unless given; it is not called if there is
    no such drive.
    """
    unnamed = {
        identity: identity.removeprefix("drive:")
        for identity, copy in copies.items()
        if copy.get("kind") == "drive"
        and copy.get("name")
        in (None, "", identity, identity.removeprefix("drive:"))
    }
    names = (ask or find)() if unnamed else {}
    return {
        identity: (
            {**copy, "name": names[unnamed[identity]]}
            if unnamed.get(identity) in names
            else copy
        )
        for identity, copy in copies.items()
    }


def _quietly(read, run: Runner) -> dict[str, str]:
    try:
        return _unambiguous(read(run))
    except Exception:  # an odd answer is no reason to fail either
        return {}


def _boundvault(run: Runner) -> Iterable[tuple]:
    """The drives of the source folder, if this computer has one."""
    from kp_sync.boundvault import Boundvault

    shown = Boundvault(run).source_show(timeout=TIMEOUT)
    return [
        (drive.get("name"), drive.get("serial"), drive.get("fs_uuid"))
        for drive in shown.get("drives") or ()
        if isinstance(drive, dict)
    ]


def _udevmon(run: Runner) -> Iterable[tuple]:
    """The devices whose match has both parts of a drive's identity."""
    from kp_sync.udevmon import Udevmon

    return [
        (device.get("name"), match.get("drive_serial"), match.get("fs_uuid"))
        for device in Udevmon(run).devices(timeout=TIMEOUT)
        if isinstance(device, dict)
        and isinstance(match := device.get("match"), dict)
    ]


def _unambiguous(found: Iterable[tuple]) -> dict[str, str]:
    """Without a name of two drives, or a drive's two names."""
    from kp_sync.drives import DriveError, drive_identity

    pairs = set()
    for name, serial, fs_uuid in found:
        if not isinstance(name, str) or not name or not name.isprintable():
            continue
        try:
            pairs.add((drive_identity(serial, fs_uuid), name))
        except DriveError:
            continue
    drives = Counter(identity for identity, _ in pairs)
    names = Counter(name for _, name in pairs)
    return {
        identity: name
        for identity, name in pairs
        if drives[identity] == 1 and names[name] == 1
    }
