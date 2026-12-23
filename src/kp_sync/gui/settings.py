# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Validated GUI edits to one profile configuration; no Qt."""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from kp_sync.config import ConfigError


@dataclass(frozen=True)
class Setting:
    """One scalar setting shown by the Settings page."""

    key: str
    kind: str
    label: str
    choices: tuple[str, ...] = ()
    minimum: int | float | None = None
    maximum: int | float | None = None
    path: bool = False


SCALARS: dict[str, tuple[Setting, ...]] = {
    "profile": (Setting("key_file", "path", "Key file", path=True),),
    "ui": (
        Setting(
            "mode", "choice", "Prompt mode", ("auto", "tty", "gui", "none")
        ),
        Setting("gui", "text_or_json", "Dialog backend"),
        Setting("ask_first", "bool", "Ask before choosing a safe fallback"),
        Setting(
            "dialog_timeout", "int", "Dialog timeout (seconds)", minimum=1
        ),
        Setting("notify", "bool", "Desktop notifications"),
        Setting("progress", "bool", "Progress window"),
    ),
    "credentials": (
        Setting("cache_timeout", "int", "Password cache (seconds)", minimum=1),
    ),
    "daemon": (
        Setting("debounce", "float", "Save debounce (seconds)", minimum=0),
        Setting("poll_interval", "int", "Poll interval (seconds)", minimum=0),
        Setting("idle_exit", "int", "Idle exit (seconds)", minimum=0),
        Setting(
            "prestart_timeout",
            "int",
            "Prestart timeout (seconds)",
            minimum=0,
        ),
        Setting("access_lease_ttl", "int", "Access lease TTL", minimum=1),
        Setting("hub_path_unit", "bool", "Watch the hub path"),
        Setting("idle_sync", "bool", "Periodic idle sync"),
        Setting(
            "idle_sync_interval",
            "int",
            "Idle sync interval (seconds)",
            minimum=1,
        ),
        Setting("rescue_wait", "int", "Shutdown rescue wait", minimum=0),
        Setting(
            "cloud_warning_hours",
            "int",
            "Offline warning age (hours)",
            minimum=0,
        ),
    ),
    "sync": (
        Setting("lock_timeout", "int", "Lock timeout (seconds)", minimum=0),
        Setting("max_restarts", "int", "Maximum restarts", minimum=0),
    ),
    "launch": (
        Setting("default_app", "str", "Default application"),
        Setting("confirm_without_cloud", "bool", "Confirm launch offline"),
        Setting("quit_on_last_drive", "bool", "Quit daemon with last drive"),
    ),
    "verify": (
        Setting(
            "max_entry_drop",
            "float",
            "Maximum entry-drop ratio",
            minimum=0,
            maximum=1,
        ),
        Setting("min_entry_drop", "int", "Minimum entry drop", minimum=0),
        Setting(
            "foreign_check",
            "choice",
            "Foreign-writer check",
            ("always", "merge-only"),
        ),
    ),
    "merge": (
        Setting("engine", "choice", "Merge engine", ("kp-sync", "keepassxc")),
        Setting(
            "review",
            "choice",
            "Conflict review",
            ("interactive", "auto-hub", "auto-other", "defer"),
        ),
    ),
    "backups": (Setting("keep", "int", "Backups to keep", minimum=1),),
    "baseline": (
        Setting("dir", "str", "History folder"),
        Setting("keep_days", "int", "History retention (days)", minimum=0),
    ),
    "drives": (
        Setting("notify_stale", "bool", "Notify for stale drives"),
        Setting("directory", "str", "Database folder on a drive"),
        Setting(
            "mode",
            "choice",
            "What a key drive does here",
            ("main", "secondary"),
        ),
    ),
    "sessions": (
        Setting("enabled", "bool", "Enable named SSH sessions"),
        Setting("mount_dir", "str", "Default remote folder"),
        Setting("tunnel_port", "int", "Tunnel port", minimum=1, maximum=65535),
        Setting(
            "default_mode",
            "choice",
            "Default access",
            ("ro", "rw"),
        ),
        Setting("session_key_ttl", "int", "Session key TTL", minimum=1),
    ),
}


class SettingsError(ConfigError):
    """A settings edit or table value was refused."""


def config_path(config) -> Path:
    """The one profile file these GUI forms may edit."""
    from kp_sync.gui.session_setup import (
        SessionSetupError,
        config_path as path,
    )

    try:
        return path(config)
    except SessionSetupError as exc:
        raise SettingsError(str(exc)) from exc


def raw_config(config) -> dict[str, Any]:
    """Read the current TOML locally, without contacting endpoints."""
    path = config_path(config)
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise SettingsError(f"cannot read {path}: {exc}") from exc


def scalar_values(config) -> dict[str, dict[str, Any]]:
    """Normalized values, including defaults, for every scalar form."""
    values = {
        # Empty: no key file, key_file = false (PLAN 26).
        "profile": {
            "key_file": (
                "" if config.key_file is None else str(config.key_file)
            )
        },
        **{
            section: {
                setting.key: getattr(config, section)[setting.key]
                for setting in settings
            }
            for section, settings in SCALARS.items()
            if section != "profile"
        },
    }
    return values


def table_data(config) -> dict:
    """Raw endpoint, application and alias tables."""
    raw = raw_config(config)
    endpoints = list(raw.get("endpoints") or ())
    apps = {
        name: dict(value) for name, value in (raw.get("apps") or {}).items()
    }
    aliases = dict((raw.get("drives") or {}).get("aliases") or {})
    return {"endpoints": endpoints, "apps": apps, "aliases": aliases}


def save_scalars(config, values: dict[str, dict[str, Any]]):
    """Validate and atomically write only the supplied scalar values."""
    from kp_sync.config_edit import edit_config

    path = config_path(config)

    def change(document):
        import tomlkit

        for section, settings in SCALARS.items():
            changed = values.get(section)
            if not changed:
                continue
            target = (
                document if section == "profile" else document.get(section)
            )
            if target is None:
                target = tomlkit.table()
                document[section] = target
            for setting in settings:
                if setting.key in changed:
                    value = changed[setting.key]
                    if setting.key == "key_file" and not value.strip():
                        value = False  # the password alone opens it
                    target[setting.key] = value

    return edit_config(path, change, profile=config.profile)


def _plain(item):
    return item.unwrap() if hasattr(item, "unwrap") else item


def _update(table, value: dict) -> None:
    """Make ``table`` hold ``value``, touching only changed keys, so
    comments and formatting of the others stay."""
    for key in [key for key in table if key not in value]:
        del table[key]
    for key, item in value.items():
        if key not in table or _plain(table[key]) != item:
            table[key] = item


def _same_trivia(item, old):
    """``item`` with ``old``'s indentation, comment and line ending."""
    for attribute in ("indent", "comment_ws", "comment", "trail"):
        setattr(item.trivia, attribute, getattr(old.trivia, attribute))
    return item


CHANGED = "it changed since this window opened it; close it and edit again"


def save_record(
    config, kind: str, original, name, value, *, remove: bool = False
):
    """Change one record of an approved table in place, then validate.

    The record is found by what it was when its window opened
    (``original``: the endpoint's table, or the application's or
    alias's ``(name, content)``, its table or its name for the drive;
    ``None`` adds one), in the file as it is now, so a record that
    changed or moved meanwhile is refused, never another one edited or
    an edit made elsewhere overwritten. Other records keep their
    comments.

    Raises:
        SettingsError: The record changed, or the name exists already.
    """
    from kp_sync.config_edit import edit_config

    path = config_path(config)

    def change(document):
        import tomlkit

        if kind == "endpoints":
            rows = document.get("endpoints")
            if rows is None:
                rows = tomlkit.aot()
                document["endpoints"] = rows
            if original is None:
                if isinstance(rows, tomlkit.items.Array):
                    # endpoints = [{...}]: a table there is inline.
                    entry = tomlkit.inline_table()
                    entry.update(value)
                    rows.append(entry)
                else:
                    rows.append(tomlkit.item(value))
                return
            for index, entry in enumerate(rows):
                if _plain(entry) == original:
                    break
            else:
                raise SettingsError(f"endpoint not saved: {CHANGED}")
            if remove:
                del rows[index]
            else:
                _update(rows[index], value)
            if not len(rows):
                document.pop("endpoints", None)
            return
        if kind not in {"apps", "aliases"}:
            raise SettingsError(f"unknown settings table {kind}")
        if kind == "apps":
            parent, key = document, "apps"
        else:
            parent = document.get("drives")
            if parent is None:
                parent = tomlkit.table()
                document["drives"] = parent
            key = "aliases"
        rows = parent.get(key)
        if rows is None:
            rows = tomlkit.table()
            parent[key] = rows
        if not remove and not name:
            raise SettingsError(
                "an application name is required"
                if kind == "apps"
                else "a drive identity is required"
            )
        was = None
        if original is not None:
            was, content = original
            if was not in rows or _plain(rows[was]) != content:
                raise SettingsError(f"{was} not saved: {CHANGED}")
        if remove:
            del rows[was]
            if not len(rows):
                parent.pop(key, None)
            return
        if name != was and name in rows:
            raise SettingsError(f"{name} exists already")
        item = value if kind == "apps" else str(value.get("name", ""))
        if was == name and kind == "apps":
            _update(rows[name], item)
        elif was == name:
            # In place: the alias keeps its line and its comment.
            rows[name] = _same_trivia(tomlkit.item(item), rows[name])
        else:
            if was is not None:
                del rows[was]
            rows[name] = item
        if not len(rows):
            parent.pop(key, None)

    return edit_config(path, change, profile=config.profile)


def save_table(config, kind: str, rows):
    """Replace one approved table after full validation."""
    from kp_sync.config_edit import edit_config

    path = config_path(config)

    def change(document):
        import tomlkit

        if kind == "endpoints":
            document["endpoints"] = rows
            return
        if kind == "apps":
            if rows:
                document["apps"] = rows
            else:
                document.pop("apps", None)
            return
        if kind == "aliases":
            drives = document.get("drives")
            if drives is None:
                drives = tomlkit.table()
                document["drives"] = drives
            if rows:
                drives["aliases"] = rows
            else:
                drives.pop("aliases", None)
            return
        raise SettingsError(f"unknown settings table {kind}")

    return edit_config(path, change, profile=config.profile)


def after_change(config, run_directory=None, *, setup=None):
    """Return the daemon follow-up after a validated edit."""
    from kp_sync.gui import session_setup

    setup = setup or session_setup
    return setup.daemon_after_change(config, run_directory)


def restart(config, run_directory=None, *, setup=None) -> str:
    """Restart an idle daemon, rechecking all refusals."""
    from kp_sync.gui import session_setup

    setup = setup or session_setup
    return setup.restart_daemon(config, run_directory)
