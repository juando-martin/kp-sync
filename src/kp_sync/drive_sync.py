# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Submit udevmon drive events to the kp-sync daemon.

This is the KeePass half of the former external ``keydisk.py`` hook. It
never reads, writes or deletes rclone credentials.
"""

import fcntl
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Sequence

from kp_sync.daemon.protocol import STAYING
from kp_sync.daemon.systemd import SystemdError, SystemdUser
from kp_sync.drives import (
    DriveError,
    identify_drive,
    pending_attach_path,
    raw_drive_identity,
)
from kp_sync.log import error, info
from kp_sync.paths import atomic_write, ensure_run_dir, run_dir

MODES = ("main", "secondary")
#: What boundvault may give as ``--reason``. Without one, udevmon's
#: actions mean "mounted" and "unmounted".
REASONS = {
    "up": ("mounted", "login", "resealed", "recovered"),
    "down": ("unmounted", "logout", "stopped", "resealed", "recovered"),
}
COMMANDS = {
    ("main", "up"): "up",
    ("main", "down"): "down",
    ("secondary", "up"): "attach",
    ("secondary", "down"): "detach",
}


@contextmanager
def _keydisk_lock() -> Iterator[None]:
    descriptor = os.open(
        ensure_run_dir() / "keydisk.lock",
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
        0o600,
    )
    try:
        metadata = os.fstat(descriptor)
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_uid != os.getuid()
        ):
            raise ValueError("keydisk lock must be a user-owned regular file")
        os.fchmod(descriptor, 0o600)
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def _stopping() -> bool:
    try:
        return SystemdUser().is_stopping()
    except (SystemdError, OSError):
        return False


def _running(profile: str | None, running=None) -> bool:
    from kp_sync.upgrade import lock_held

    if running is not None:
        return running()
    try:
        return lock_held(run_dir(profile) / "daemon.lock")
    except OSError:
        return True  # not known: ask it


def drive_sync(
    action: str,
    mode: str,
    identity: str,
    mountpoint: str | None,
    *,
    profile: str | None,
    config: str | None,
    submit: Callable[[Sequence[str]], int],
    identify: Callable[[str], str] | None = None,
    reason: str | None = None,
    running: Callable[[], bool] | None = None,
    stopping: Callable[[], bool] | None = None,
) -> int:
    """Validate a drive event and submit it with ``--no-wait``.

    On ``up`` the mounted filesystem identity is verified first and a
    pending-up marker is written under the shared ``keydisk.lock``; the
    daemon removes it after registering the drive. A failed submission
    keeps the marker so an older ``down`` cannot remove the hub; retry
    ``up`` to complete it. ``down`` does not inspect the vanished drive.

    With a ``reason`` for which the drive may still be mounted, the
    daemon decides what to do. No daemon is started only to be told
    that a drive stays, nor any while the user's systemd is stopping.
    A running one is still told of a ``logout`` then: from that moment
    it keeps the credentials for its final sync. ``stopped`` comes
    after that sync, as the units are ordered. A failure of either is
    none if systemd has begun to stop meanwhile.

    Returns the submitted command's exit status.
    """
    if action not in {"up", "down"} or mode not in MODES:
        raise ValueError("action must be up|down and mode main|secondary")
    if reason is not None and reason not in REASONS[action]:
        raise ValueError(
            f"--reason for {action} must be one of "
            + ", ".join(REASONS[action])
        )
    # udevmon passes the raw {drive_serial}:{fs_uuid}; encode it.
    try:
        identity = raw_drive_identity(identity)
    except DriveError as exc:
        raise ValueError(
            f"a drive identity SERIAL:FS_UUID is required ({exc})"
        ) from exc
    command = COMMANDS[(mode, action)]
    ending = False
    argv = []
    if config:
        argv.extend(("--config", config))
    elif profile:
        argv.extend(("--profile", profile))
    argv.extend(("--no-wait", command, "--drive-id", identity))
    if action == "down":
        if reason in {"logout", "stopped"}:
            ending = (stopping or _stopping)()
        if ending and reason == "stopped":
            return 0
        if ending or reason in STAYING:
            if not _running(None if config else profile, running):
                return 0
        if reason in {None, "unmounted"}:
            argv.append("--drive-event")
        else:
            argv.extend(("--reason", reason))
    elif command == "up" and reason in STAYING:
        argv.extend(("--reason", reason))
    with _keydisk_lock():
        if action == "up":
            if not mountpoint:
                raise ValueError("up requires a mount point")
            mount = Path(mountpoint).resolve()
            try:
                actual = (identify or identify_drive)(mount)
            except DriveError as exc:
                raise ValueError(str(exc)) from exc
            if actual != identity:
                raise ValueError(
                    "drive identity does not match the mounted filesystem"
                )
            atomic_write(
                pending_attach_path(profile, identity), "attachment pending\n"
            )
            argv.append(str(mount))
        status = submit(argv)
    if status and reason in {"logout", "stopped"} and not ending:
        # It may have begun to stop, the daemon too, since it was asked.
        ending = (stopping or _stopping)()
    if status and ending:
        info("the daemon has ended; it did its final sync itself")
        return 0
    if status:
        error(f"kp-sync {command} failed ({status})")
    return status
