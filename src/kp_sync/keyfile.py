# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Create a KeePass key file at a path the user chose (PLAN 26).

The only place kp-sync writes a key file ("Credentials" in the
interaction chapter): an explicit action, KeePassXC's XML v2.0 format,
mode 0600, never over an existing file and never creating folders.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import secrets
from pathlib import Path


class KeyFileError(OSError):
    """The key file cannot be created; nothing was written."""


def key_file_text(key: bytes) -> bytes:
    """KeePassXC's XML v2.0 key file holding ``key``.

    ``Hash`` is the first four bytes of the key's SHA-256, which KeePass
    readers check when they open it.
    """
    check = hashlib.sha256(key).hexdigest()[:8]
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<KeyFile>\n"
        "    <Meta>\n"
        "        <Version>2.0</Version>\n"
        "    </Meta>\n"
        "    <Key>\n"
        f'        <Data Hash="{check}">{key.hex()}</Data>\n'
        "    </Key>\n"
        "</KeyFile>\n"
    ).encode("ascii")


def create_key_file(path: str | Path) -> Path:
    """Write a new random key file at ``path``; return its path.

    Raises:
        KeyFileError: As :func:`save_key_file`.
    """
    return save_key_file(path, key_file_text(secrets.token_bytes(32)))


def save_key_file(
    path: str | Path, content: bytes, *, folder: int | None = None
) -> Path:
    """Write ``content`` as a new key file at ``path``; return its path.

    It is read back from the disk and compared. ``folder`` is the open
    folder of ``path``, for a caller that has looked at it: another one
    may be at that place by now.

    Raises:
        KeyFileError: If the path exists (or is a link), its folder is
            missing, or writing, reading back or syncing its folder
            fails. A file written in part, or not synced, is removed.
    """
    target = Path(path).expanduser()
    if folder is not None:
        return _save(target, content, folder)
    if not target.parent.is_dir():
        raise KeyFileError(f"the folder {target.parent} does not exist")
    try:
        folder = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as exc:
        raise KeyFileError(f"cannot create {target}: {exc}") from exc
    try:
        return _save(target, content, folder)
    finally:
        os.close(folder)


def _save(target: Path, content: bytes, folder: int) -> Path:
    name = target.name
    try:
        descriptor = os.open(
            name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=folder,
        )
    except FileExistsError as exc:
        raise KeyFileError(
            f"{target} exists already; choose a new file name"
        ) from exc
    except OSError as exc:
        raise KeyFileError(f"cannot create {target}: {exc}") from exc
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
    except OSError as exc:
        _discard(name, folder)
        raise KeyFileError(f"cannot write {target}: {exc}") from exc
    try:
        os.fsync(folder)
        descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=folder)
        with os.fdopen(descriptor, "rb") as written:
            # From the disk, not from memory, where the system obeys.
            os.posix_fadvise(written.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
            if written.read() != content:
                raise OSError("it reads back differently")
    except OSError as exc:
        # Not used by anything yet, and it might not survive a crash.
        _discard(name, folder)
        raise KeyFileError(f"cannot save {target}: {exc}") from exc
    return target


def _discard(name: str, folder: int) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(name, dir_fd=folder)
