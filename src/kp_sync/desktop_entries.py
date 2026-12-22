# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Per-user, per-profile desktop entries (PLAN 38, 39).

The relays' login entry (relay chapter, "Starting at login") lives in
``~/.config/autostart``; the window's menu and login entries and
kp-sync's icon (GUI chapter, "Desktop entries and icon") beside the
user's other applications. Files are kp-sync's own names, marked with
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
    _create_missing,
    _ensure_safe_directory,
    _read_regular_file,
    _safe_write,
    default_install_paths,
)
from kp_sync.log import error
from kp_sync.services import _profile_part

#: The key marking an entry as kp-sync's, valued with its profile.
MARK = "X-kp-sync-Profile"
_SAFE = re.compile(r"[A-Za-z0-9_./+-]+\Z")
#: The desktop's own switches of an entry (a login entry turned off in
#: its settings), which a refresh keeps.
_SWITCHES = ("Hidden=", "X-GNOME-Autostart-enabled=")


def profile_key(config) -> str:
    """What ``MARK`` holds: the profile, ``default`` or the file."""
    if config.profile:
        return config.profile
    if config.source is not None and not _is_default_source(config):
        return _source(config)
    return "default"


def _source(config) -> str:
    """The configuration file as an absolute path: an entry runs from
    the home directory, not from where it was installed."""
    return str(Path(config.source).absolute())


def _is_default_source(config) -> bool:
    default = Path.home() / ".config" / "kp-sync" / "config.toml"
    return Path(_source(config)) == default


def selector(config) -> list[str]:
    """The options that select ``config`` on a command line."""
    if config.profile:
        return ["--profile", config.profile]
    if config.source is not None and not _is_default_source(config):
        return ["--config", _source(config)]
    return []


def _suffix(config) -> str:
    if config.profile:
        return f"-{config.profile}"
    if config.source is not None and not _is_default_source(config):
        # One entry per configuration file, tagged like its units (its
        # stem and a hash of its path), so that neither a profile of
        # that name nor another file with that stem shares the entry.
        return f"-{_profile_part(config)}"
    return ""


def _make_directories(directory: Path) -> None:
    """Create ``directory`` and its missing parents at 0755, after the
    installer's checks of what already exists."""
    _ensure_safe_directory(directory, create=False)
    _create_missing(directory, mode=0o755)
    _ensure_safe_directory(directory, create=False)


def _write(path: Path, contents: str) -> Path:
    _make_directories(path.parent)
    return _safe_write(path, contents)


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
    if f"\n{MARK}={profile_key(config)}\n" in f"\n{contents}":
        return True
    for line in contents.splitlines():
        if line.startswith(f"{MARK}="):
            raise InstallError(
                f"{path} belongs to another kp-sync configuration "
                f"({line[len(MARK) + 1:]}); leaving it alone"
            )
    raise InstallError(
        f"refusing a desktop entry kp-sync did not write: {path} (move "
        "it away to let kp-sync write its own)"
    )


def sync_relay_entry(
    config,
    *,
    executable: str,
    paths: InstallPaths | None = None,
    keep_switches: bool = False,
) -> str:
    """Write the relay entry while a relay has ``autostart``, else
    remove it.

    Args:
        config: The profile.
        executable: The kp-sync the entry runs.
        paths: Where entries are installed.
        keep_switches: Leave an entry the desktop turned off so.

    Returns:
        ``"written"``, ``"off"`` (written, but still turned off by the
        desktop's settings), ``"removed"`` or ``"absent"`` (none wanted,
        none there).

    Raises:
        InstallError: An unsafe directory or a foreign file in the way.
    """
    path = relay_entry_path(config, paths)
    _ensure_safe_directory(path.parent, create=False)
    present = _ours(path, config)
    if autostart_relays(config):
        rendered = render_relay_entry(config, executable)
        if keep_switches:
            rendered = _keep_switches(path, rendered)
        _write(path, rendered)
        _install_icon(paths)
        return "off" if _turned_off(rendered) else "written"
    if present:
        path.unlink()
        _remove_icon_if_unused(paths)
        return "removed"
    return "absent"


def relay_entry_problem(
    config, paths: InstallPaths | None = None
) -> str | None:
    """Why the relay entry disagrees with the profile, or None; with
    what to run when ``service install relays`` would fix it."""
    path = relay_entry_path(config, paths)
    try:
        present = _ours(path, config)
    except InstallError as exc:
        return str(exc)  # a file that command would refuse too
    hint = "; run kp-sync service install relays"
    wanted = autostart_relays(config)
    if wanted and not present:
        return (
            f"{', '.join(wanted)} should start at login, but {path} is "
            f"missing{hint}"
        )
    if present and not wanted:
        return f"{path} starts no relay (none has autostart = true){hint}"
    if present:
        executable = _exec_program(_read_regular_file(path))
        if executable is None or not os.access(executable, os.X_OK):
            return f"{path} runs a missing program: {executable}{hint}"
    return None


def _exec_program(contents: str) -> str | None:
    for line in contents.splitlines():
        if line.startswith("Exec="):
            words = line[len("Exec=") :].split()
            return words[0] if words else None
    return None


# The window's entries and kp-sync's icon (PLAN 38).

#: The icon in the package, and the line that marks a copy as ours.
ICON_SOURCE = Path(__file__).resolve().parent / "gui" / "icons" / "kp-sync.svg"
_ICON_MARK = "<!-- kp-sync's icon:"


def icon_path(paths: InstallPaths | None = None) -> Path:
    """Where the icon is installed (the user's hicolor theme)."""
    paths = paths or default_install_paths()
    return (
        paths.applications_dir.parent
        / "icons"
        / "hicolor"
        / "scalable"
        / "apps"
        / "kp-sync.svg"
    )


def gui_entry_paths(config, paths: InstallPaths | None = None) -> dict:
    """``menu`` and ``autostart``: where the window's entries live."""
    paths = paths or default_install_paths()
    name = f"kp-sync-gui{_suffix(config)}.desktop"
    return {
        "menu": paths.applications_dir / name,
        "autostart": paths.autostart_dir / name,
    }


def render_gui_entry(config, executable: str, *, autostart: bool) -> str:
    """The window's menu entry, or with ``autostart`` its login entry
    (which starts in the tray)."""
    label = f" ({config.profile})" if config.profile else ""
    words = [*selector(config), "gui"] + (["--tray"] if autostart else [])
    lines = [
        "[Desktop Entry]",
        "Type=Application",
        f"Name=KeePass sync{label}",
        "Comment=Synchronization status, drives and pending decisions",
        "Icon=kp-sync",
        "Terminal=false",
        "Categories=Utility;Security;",
        "StartupWMClass=kp-sync",
        f"Exec={_exec(executable, words)}",
    ]
    if autostart:
        lines.append("X-GNOME-Autostart-enabled=true")
    lines.append(f"{MARK}={profile_key(config)}")
    return "\n".join(lines) + "\n"


def gui_entries(config, paths: InstallPaths | None = None) -> dict:
    """Which of the window's entries exist (ours): ``menu``,
    ``autostart`` (booleans).

    Raises:
        InstallError: A file kp-sync did not write is in the way.
    """
    return {
        kind: bool(_ours(path, config))
        for kind, path in gui_entry_paths(config, paths).items()
    }


def _install_icon(paths: InstallPaths | None) -> None:
    """Install the icon; a failure is reported, not raised: the
    entries, already written, work without it."""
    target = icon_path(paths)
    try:
        if os.path.lexists(target):
            if _ICON_MARK not in _read_regular_file(target):
                return  # someone else's kp-sync.svg: keep it
        _write(target, ICON_SOURCE.read_text(encoding="utf-8"))
    except (InstallError, OSError) as exc:
        error(f"kp-sync's icon not installed: {exc}")


def _keep_switches(path: Path, contents: str) -> str:
    """``contents`` with the desktop's switches (``_SWITCHES``) of the
    entry now at ``path``: a login entry turned off stays off."""
    try:
        kept = [
            line
            for line in _read_regular_file(path).splitlines()
            if line.startswith(_SWITCHES)
        ]
    except InstallError:
        return contents
    if not kept:
        return contents
    lines = [
        line
        for line in contents.splitlines()
        if not line.startswith(_SWITCHES)
    ]
    mark = next(
        (i for i, line in enumerate(lines) if line.startswith(f"{MARK}=")),
        len(lines),
    )
    return "\n".join([*lines[:mark], *kept, *lines[mark:]]) + "\n"


def _turned_off(contents: str) -> bool:
    lines = contents.splitlines()
    return "Hidden=true" in lines or "X-GNOME-Autostart-enabled=false" in lines


def _remove_icon_if_unused(paths: InstallPaths | None) -> None:
    paths = paths or default_install_paths()
    for directory in (paths.applications_dir, paths.autostart_dir):
        for entry in directory.glob("kp-sync-*.desktop"):
            try:
                if f"\n{MARK}=" in f"\n{_read_regular_file(entry)}":
                    return
            except InstallError:
                continue
    target = icon_path(paths)
    try:
        ours = os.path.lexists(target) and _ICON_MARK in _read_regular_file(
            target
        )
    except InstallError:
        return  # not a file kp-sync wrote; the entry is removed anyway
    if ours:
        target.unlink()


def install_gui(
    config,
    *,
    executable: str,
    kinds=("menu",),
    paths: InstallPaths | None = None,
) -> list[Path]:
    """Write the window's entries named in ``kinds`` (``menu``,
    ``autostart``) and the icon.

    Raises:
        InstallError: An unsafe directory or a foreign file in the way.
    """
    targets = gui_entry_paths(config, paths)
    for kind in kinds:
        _ensure_safe_directory(targets[kind].parent, create=False)
        _ours(targets[kind], config)
    written = []
    for kind in kinds:
        written.append(
            _write(
                targets[kind],
                render_gui_entry(
                    config, executable, autostart=kind == "autostart"
                ),
            )
        )
    _install_icon(paths)
    return written


def uninstall_gui(
    config,
    *,
    kinds=("menu", "autostart"),
    paths: InstallPaths | None = None,
) -> list[Path]:
    """Remove the window's entries named in ``kinds``; the icon goes
    with kp-sync's last entry."""
    targets = gui_entry_paths(config, paths)
    removed = []
    for kind in kinds:
        if _ours(targets[kind], config):
            targets[kind].unlink()
            removed.append(targets[kind])
    _remove_icon_if_unused(paths)
    return removed


def refresh_executable(
    config, executable: str, paths: InstallPaths | None = None
) -> list[Path]:
    """Rewrite the ``Exec`` of this profile's existing entries for
    ``executable`` (``post-install``); nothing is added or removed, and
    an entry the desktop turned off stays off."""
    refreshed = []
    existing = gui_entries(config, paths)
    for kind, present in existing.items():
        if present:
            path = gui_entry_paths(config, paths)[kind]
            rendered = render_gui_entry(
                config, executable, autostart=kind == "autostart"
            )
            refreshed.append(_write(path, _keep_switches(path, rendered)))
    relay = relay_entry_path(config, paths)
    if _ours(relay, config):
        if autostart_relays(config):
            rendered = render_relay_entry(config, executable)
            _write(relay, _keep_switches(relay, rendered))
        else:
            sync_relay_entry(config, executable=executable, paths=paths)
        refreshed.append(relay)
    if refreshed:
        _install_icon(paths)
    return refreshed


def gui_entry_problem(config, paths: InstallPaths | None = None) -> str | None:
    """Why the window's entries would not start it, or None; with what
    to run when ``service install gui`` would fix it."""
    try:
        existing = gui_entries(config, paths)
    except InstallError as exc:
        return str(exc)  # a file that command would refuse too
    for kind, present in existing.items():
        if not present:
            continue
        path = gui_entry_paths(config, paths)[kind]
        executable = _exec_program(_read_regular_file(path))
        if executable is None or not os.access(executable, os.X_OK):
            return (
                f"{path} runs a missing program: {executable}; run "
                "kp-sync service install gui"
            )
    return None
