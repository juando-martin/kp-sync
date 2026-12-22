# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The relay users file: names and salted password hashes.

One user per line, ``NAME:pbkdf2_sha256$ITERATIONS$SALT_HEX$HASH_HEX``
(PBKDF2-HMAC-SHA256); blank lines and lines starting with ``#`` are
ignored. This is the format of kp-access's ``users.ini``, so a migrated
file works as it is. Passwords are never stored, logged or shown.
"""

import hashlib
import hmac
import os
import re
import secrets
import stat
import unicodedata
from pathlib import Path

from kp_sync.paths import atomic_write, ensure_private_directory

ALGORITHM = "pbkdf2_sha256"
ITERATIONS = 200_000
_HEX = re.compile(r"(?:[0-9a-f]{2})+\Z")
# Run for unknown names, so their checks take as long as known ones.
_DUMMY = f"{ALGORITHM}${ITERATIONS}${'00' * 16}${'00' * 32}"


class UsersError(ValueError):
    """The users file or a user name is invalid."""


def valid_name(name):
    """Return whether ``name`` may be a user name.

    kp-access's rules, so a migrated ``users.ini`` loads: not empty, no
    ``:`` (the field separator), control characters, line separators or
    lone surrogates (the file could not hold them), no surrounding
    spaces (lines are trimmed), not starting with ``#`` (a comment).
    Names such as ``DOMAIN\\user`` or with inner spaces are valid.
    """
    return (
        isinstance(name, str)
        and 0 < len(name) <= 256
        and name == name.strip()
        and not name.startswith("#")
        and ":" not in name
        and not any(
            unicodedata.category(c) in {"Cc", "Cs", "Zl", "Zp"} for c in name
        )
    )


def hash_password(password, *, iterations=ITERATIONS, salt=None):
    """Return the stored record for ``password``."""
    salt = secrets.token_bytes(16) if salt is None else salt
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt, iterations
    )
    return f"{ALGORITHM}${iterations}${salt.hex()}${digest.hex()}"


def _parse_record(record):
    parts = record.split("$")
    if (
        len(parts) != 4
        or parts[0] != ALGORITHM
        or not parts[1].isdigit()
        or not 1 <= int(parts[1]) <= 10_000_000
        or not _HEX.match(parts[2])
        or not _HEX.match(parts[3])
    ):
        raise UsersError("invalid password record")
    return int(parts[1]), bytes.fromhex(parts[2]), bytes.fromhex(parts[3])


def parse(text):
    """Parse the users file's text; return ``{name: record}``.

    Raises:
        UsersError: A line is malformed (named by number only).
    """
    users = {}
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, separator, record = line.partition(":")
        if not separator or not valid_name(name) or name in users:
            raise UsersError(f"users file line {number} is invalid")
        try:
            _parse_record(record)
        except UsersError:
            raise UsersError(f"users file line {number} is invalid") from None
        users[name] = record
    return users


def check_file(path):
    """Raise UsersError unless ``path`` is a safe regular file.

    It must be owned by the user and not writable by group or others.
    """
    try:
        metadata = os.lstat(path)
    except OSError as exc:
        raise UsersError(f"cannot read users file {path}: {exc}") from exc
    if not stat.S_ISREG(metadata.st_mode):
        raise UsersError(f"users file {path} is not a regular file")
    if metadata.st_uid != os.getuid():
        raise UsersError(f"users file {path} is not owned by this user")
    if metadata.st_mode & 0o022:
        raise UsersError(f"users file {path} is group/other-writable")


def load(path):
    """Read and check the users file; a missing file has no users."""
    path = Path(path)
    if not os.path.lexists(path):
        return {}
    check_file(path)
    try:
        return parse(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError) as exc:
        raise UsersError(f"cannot read users file {path}: {exc}") from exc


def verify(users, name, password):
    """Return whether ``password`` is ``name``'s, in constant time."""
    record = users.get(name) if valid_name(name) else None
    known = record is not None
    iterations, salt, expected = _parse_record(record or _DUMMY)
    actual = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8", "surrogatepass"), salt, iterations
    )
    return hmac.compare_digest(actual, expected) and known


def _write(path, users):
    path = Path(path)
    if not path.parent.exists():
        ensure_private_directory(path.parent)
    text = "".join(f"{name}:{record}\n" for name, record in users.items())
    atomic_write(path, text)


def add(path, name, password):
    """Add or replace ``name`` with a new hash of ``password``."""
    if not valid_name(name):
        raise UsersError(f"invalid user name: {name!r}")
    if not password:
        raise UsersError("empty password")
    users = load(path)
    try:
        users[name] = hash_password(password)
    except UnicodeEncodeError:
        # Its text would quote the password.
        raise UsersError("the password is not valid text") from None
    _write(path, users)


def remove(path, name):
    """Remove ``name``; return whether it was there."""
    users = load(path)
    if name not in users:
        return False
    del users[name]
    _write(path, users)
    return True
