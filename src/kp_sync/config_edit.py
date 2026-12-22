# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Change a configuration file, keeping its comments and layout.

For the GUI's settings forms (see "Configuration changes and the
running daemon" in the GUI chapter). The change is made on a
``tomlkit`` document (the ``gui`` extra; imported only here, when an
edit starts), and the result is written only if ``load_config``
accepts it and the file has not changed since it was read. Any refusal
leaves the file exactly as it was. A running daemon does not see the
change until it restarts (:mod:`kp_sync.daemon_restart`).
"""

import os
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any

from kp_sync.config import Config, ConfigError, load_config
from kp_sync.paths import atomic_write


class ConfigEditError(ConfigError):
    """The change was refused; the file is unchanged."""


def profile_path(
    profile: str, *, home: str | os.PathLike[str] | None = None
) -> Path:
    """The file of a named profile, as ``load_config`` reads it."""
    base = Path(home or os.environ.get("HOME", "~")).expanduser()
    return base / ".config" / "kp-sync" / f"{profile}.toml"


def _tomlkit():
    try:
        import tomlkit
    except ImportError as exc:
        raise ConfigEditError(
            "editing the configuration needs tomlkit; install the gui "
            "extra (pip install 'kp-sync[gui]')"
        ) from exc
    return tomlkit


def edit_config(
    path: str | os.PathLike[str],
    change: Callable[[Any], None],
    *,
    profile: str | None = None,
    environ: dict[str, str] | None = None,
    home: str | os.PathLike[str] | None = None,
) -> Config:
    """Apply ``change`` to the TOML document at ``path`` and write it.

    Args:
        path: The configuration file; it must exist and be a regular
            file, not a symbolic link (edit the file it points to).
        change: Called with the parsed ``tomlkit`` document; it edits
            the document in place. An exception it raises refuses the
            edit and propagates.
        profile: The named profile ``path`` belongs to, if any: some
            defaults (the hub's path) depend on it.
        environ: Environment for validation, as ``load_config`` takes.
        home: Home directory for validation, as ``load_config`` takes.

    Returns:
        The configuration loaded from the written file (or from the
        unchanged file, when the change changed nothing).

    Raises:
        ConfigEditError: tomlkit is missing, the file is not a regular
            file, cannot be parsed, or changed while being edited.
        ConfigError: The result is not a valid configuration.
    """
    tomlkit = _tomlkit()
    target = Path(path).expanduser()
    try:
        info = target.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise ConfigEditError(f"not a regular file: {target}")
        original = target.read_bytes()
    except OSError as exc:
        raise ConfigEditError(f"cannot read {target}: {exc}") from exc
    try:
        document = tomlkit.parse(original.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise ConfigEditError(f"cannot parse {target}: {exc}") from exc
    change(document)
    candidate = tomlkit.dumps(document).encode("utf-8")

    def validate(data: bytes) -> Config:
        # As the profile it is: with the default profile's hub, one
        # that no longer loads could be written.
        return load_config(
            None if profile else target,
            profile=profile,
            environ=environ,
            home=home,
            contents=data,
        )

    loaded = validate(candidate)
    if candidate == original:
        return loaded
    try:
        current = target.read_bytes()
        unchanged = (
            current == original and target.lstat().st_ino == info.st_ino
        )
    except OSError:
        unchanged = False
    if not unchanged:
        raise ConfigEditError(
            f"{target} changed while it was being edited; nothing written"
        )
    atomic_write(target, candidate)
    os.chmod(target, stat.S_IMODE(info.st_mode))
    return loaded
