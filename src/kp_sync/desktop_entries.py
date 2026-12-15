# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Per-user, per-profile desktop entries (PLAN 38, 39).

The relays' login entry (relay chapter, "Starting at login") lives in
``~/.config/autostart``. Files are kp-sync's own names, marked with
``X-kp-sync-Profile``; a file there without our mark is never
overwritten or removed. ``--desktop``'s KeePassXC entries are
``integration.py``'s and are not touched here.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from kp_sync.integration import (
    InstallError,
    InstallPaths,
    _ensure_safe_directory,
    _read_regular_file,
    _safe_write,
    default_install_paths,
)

#: The key marking an entry as kp-sync's, valued with its profile.
MARK = "X-kp-sync-Profile"
_SAFE = re.compile(r"[A-Za-z0-9_./+-]+\Z")


def profile_key(config) -> str:
    """What ``MARK`` holds: the profile, ``default`` or the file."""
    if config.profile:
        return config.profile
    if config.source is not None and not _is_default_source(config):
        return str(config.source)
    return "default"


def _is_default_source(config) -> bool:
    default = Path.home() / ".config" / "kp-sync" / "config.toml"
    return Path(config.source) == default


def selector(config) -> list[str]:
    """The options that select ``config`` on a command line."""
    if config.profile:
        return ["--profile", config.profile]
    if config.source is not None and not _is_default_source(config):
        return ["--config", str(config.source)]
    return []


def _suffix(config) -> str:
    if config.profile:
        return f"-{config.profile}"
    if config.source is not None and not _is_default_source(config):
        # One entry per configuration file, named by its stem.
        return f"-{Path(config.source).stem}"
    return ""


def _exec(executable: str, words: list[str]) -> str:
    for word in [executable, *words]:
        if not _SAFE.match(word):
            raise InstallError(
                f"cannot put {word!r} in a desktop entry's Exec line"
            )
    return " ".join([executable, *words])


def relay_entry_path(config, paths: InstallPaths | None = None) -> Path:
    """Where the profile's relay autostart entry lives."""
    paths = paths or default_install_paths()
    return paths.autostart_dir / f"kp-sync-relays{_suffix(config)}.desktop"


def autostart_relays(config) -> list[str]:
    """Names of the relays with ``autostart = true``."""
    return sorted(
        name
        for name, settings in config.relays.items()
        if settings.get("autostart")
    )


def render_relay_entry(config, executable: str) -> str:
    """The relays' autostart entry for ``config``."""
    label = f" ({config.profile})" if config.profile else ""
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        f"Name=kp-sync relays{label}\n"
        "Comment=Start the relays marked to start at login\n"
        "Icon=kp-sync\n"
        "Terminal=false\n"
        "X-GNOME-Autostart-enabled=true\n"
        f"Exec={_exec(executable, [*selector(config), 'relay', 'autostart'])}"
        "\n"
        f"{MARK}={profile_key(config)}\n"
    )


def _ours(path: Path, config) -> bool | None:
    """True for our entry of this profile, None when absent.

    Raises:
        InstallError: A file there that is not ours (or another
            profile's), or unsafe.
    """
    if not os.path.lexists(path):
        return None
    contents = _read_regular_file(path)
    if f"\n{MARK}={profile_key(config)}\n" not in f"\n{contents}":
        raise InstallError(
            f"refusing a desktop entry kp-sync did not write: {path}"
        )
    return True


def sync_relay_entry(
    config,
    *,
    executable: str,
    paths: InstallPaths | None = None,
) -> str:
    """Write the relay entry while a relay has ``autostart``, else
    remove it.

    Returns:
        ``"written"``, ``"removed"`` or ``"absent"`` (none wanted, none
        there).

    Raises:
        InstallError: An unsafe directory or a foreign file in the way.
    """
    path = relay_entry_path(config, paths)
    _ensure_safe_directory(path.parent, create=False)
    present = _ours(path, config)
    if autostart_relays(config):
        _safe_write(path, render_relay_entry(config, executable))
        return "written"
    if present:
        path.unlink()
        return "removed"
    return "absent"


def relay_entry_problem(
    config, paths: InstallPaths | None = None
) -> str | None:
    """Why the relay entry disagrees with the profile, or None."""
    path = relay_entry_path(config, paths)
    try:
        present = _ours(path, config)
    except InstallError as exc:
        return str(exc)
    wanted = autostart_relays(config)
    if wanted and not present:
        return (
            f"{', '.join(wanted)} should start at login, but {path} is "
            "missing"
        )
    if present and not wanted:
        return f"{path} starts no relay (none has autostart = true)"
    if present:
        executable = _exec_program(_read_regular_file(path))
        if executable is None or not os.access(executable, os.X_OK):
            return f"{path} runs a missing program: {executable}"
    return None


def _exec_program(contents: str) -> str | None:
    for line in contents.splitlines():
        if line.startswith("Exec="):
            words = line[len("Exec=") :].split()
            return words[0] if words else None
    return None
