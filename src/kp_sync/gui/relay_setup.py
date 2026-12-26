# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Relays in the profile: read, add, edit, remove, users; no Qt.

The window's Relays page (PLAN 31; "Relays" in the GUI chapter).
Settings are written with :func:`kp_sync.config_edit.edit_config`
(validated, comments kept, the file untouched on any refusal). A relay
reads its settings when it starts, so nothing here restarts the daemon
or a relay. Users are written in process with
:mod:`kp_sync.relay.users`, as ``relay users add`` does: a password
stays in memory and is never put on a command line, in the environment
or in a log.
"""

from __future__ import annotations

import os
import re
import secrets
import subprocess
from pathlib import Path

from kp_sync.config import ConfigError
from kp_sync.relay import users
from kp_sync.relay.settings import DEFAULTS

#: The names ``[relays.NAME]`` accepts (as ``load_config``).
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,47}\Z")

#: The form's fields in order, as (key, label, kind) with the kinds
#: ``text``, ``int``, ``bool``, ``list`` (comma-separated) and
#: ``anonymous``.
FIELDS = (
    ("host", "Intermediary (ssh destination)", "text"),
    ("autostart", "Start when the desktop session starts", "bool"),
    ("allowed_hosts", "Allowed clients (comma-separated)", "list"),
    ("key_dir", "Key file folder on the intermediary", "text"),
    ("key_name", "Key file name", "text"),
    ("https_port", "HTTPS port", "int"),
    ("http_port", "HTTP port (0 = off)", "int"),
    ("listen_address", "Listen address", "text"),
    ("remote_python", "Python on the intermediary", "text"),
    ("key_wait", "Key file kept (seconds)", "int"),
    ("approve_timeout", "Approval dialog timeout (seconds)", "int"),
    ("anonymous_get", "Opening without credentials", "anonymous"),
    ("challenge_basic_auth", "Ask clients for credentials", "bool"),
    ("challenge_window", "Credential request window (seconds)", "int"),
    ("reapprove_window", "Reuse an approval for (seconds)", "int"),
    ("max_put_bytes", "Largest upload (bytes)", "int"),
    ("tls_cert", "Certificate file", "text"),
    ("tls_key", "Certificate key file", "text"),
    ("users_file", "Users file", "text"),
)
KINDS = {key: kind for key, _label, kind in FIELDS}


class RelaySetupError(RuntimeError):
    """Refused; the profile or users file is unchanged."""


def default_text(key: str, name: str = "NAME") -> str:
    """What the form shows for a key left at its default."""
    if key in DEFAULTS:
        value = DEFAULTS[key]
        if isinstance(value, bool):
            return "true" if value else "false"
        return str(value)
    return {
        "tls_cert": f"~/.config/kp-sync/relay/{name}.crt",
        "tls_key": f"~/.config/kp-sync/relay/{name}.key",
        "users_file": "~/.config/kp-sync/relay/users",
    }.get(key, "")


def option_texts(options: dict) -> dict[str, str]:
    """The form's texts for a relay's options as written in the file."""
    texts = {}
    for key, value in options.items():
        if isinstance(value, bool):
            texts[key] = "true" if value else "false"
        elif isinstance(value, list):
            texts[key] = ", ".join(map(str, value))
        else:
            texts[key] = str(value)
    return texts


def form_options(texts: dict[str, str]) -> dict:
    """The options to write from the form's texts; empty means default.

    Raises:
        RelaySetupError: A number or a choice is not one.
    """
    options: dict = {}
    for key, text in texts.items():
        kind = KINDS.get(key)
        if kind is None:
            raise RelaySetupError(f"unknown relay setting: {key}")
        text = text.strip()
        if not text:
            continue
        if kind == "int":
            try:
                options[key] = int(text)
            except ValueError:
                raise RelaySetupError(
                    f"{key} must be a whole number"
                ) from None
        elif kind == "bool":
            if text not in {"true", "false"}:
                raise RelaySetupError(f"{key} must be true or false")
            options[key] = text == "true"
        elif kind == "list":
            options[key] = [
                item.strip() for item in text.split(",") if item.strip()
            ]
        else:
            options[key] = text
    return options


def config_path(config) -> Path:
    """The profile's file, as it was read."""
    from kp_sync.gui.session_setup import SessionSetupError
    from kp_sync.gui.session_setup import config_path as path

    try:
        return path(config)
    except SessionSetupError as exc:
        raise RelaySetupError(str(exc)) from exc


def written_relays(config) -> dict[str, dict]:
    """Each ``[relays.NAME]`` table as the file has it (no defaults)."""
    import tomllib

    try:
        with open(config_path(config), "rb") as stream:
            data = tomllib.load(stream)
    except (OSError, ValueError) as exc:
        raise RelaySetupError(f"cannot read the profile: {exc}") from exc
    relays = data.get("relays") or {}
    return {
        name: dict(table)
        for name, table in relays.items()
        if isinstance(table, dict)
    }


def _edit(config, change, *, edit=None):
    from kp_sync.config_edit import edit_config

    try:
        return (edit or edit_config)(
            config_path(config), change, profile=config.profile
        )
    except ConfigError as exc:
        raise RelaySetupError(str(exc)) from exc


def _plain(table) -> dict:
    return dict(table.unwrap()) if hasattr(table, "unwrap") else dict(table)


def _set_db_path(document, db_path: str | None) -> None:
    import tomlkit

    if db_path is None:
        return
    access = document.get("access")
    if access is None:
        if not db_path:
            return
        access = tomlkit.table()
        document["access"] = access
    if not db_path:
        if "db_path" in access:
            del access["db_path"]
        return
    if access.get("db_path") != db_path:
        access["db_path"] = db_path


def _fill(table, options: dict) -> None:
    # In place, so comments on the keys that stay are kept.
    for key in [key for key in table if key not in options]:
        del table[key]
    for key, value in options.items():
        current = table.get(key)
        if hasattr(current, "unwrap"):
            current = current.unwrap()
        if key not in table or current != value:
            table[key] = value


def add_relay(
    config, name: str, options: dict, db_path: str | None = None, *, edit=None
):
    """Add ``[relays.NAME]``; ``db_path`` sets ``[access] db_path``.

    Returns:
        The configuration as written.

    Raises:
        RelaySetupError: The name is invalid or taken, or the profile
            would not load with it (its message says why).
    """
    if not NAME.fullmatch(name):
        raise RelaySetupError(
            "the name must start with a letter or digit and use only "
            "letters, digits, - and _ (48 at most)"
        )

    def change(document):
        import tomlkit

        relays = document.get("relays")
        if relays is not None and name in relays:
            raise RelaySetupError(f"a relay named {name} exists already")
        if relays is None:
            relays = tomlkit.table(is_super_table=True)
            document["relays"] = relays
        table = tomlkit.table()
        _fill(table, options)
        relays[name] = table
        _set_db_path(document, db_path)

    return _edit(config, change, edit=edit)


def _find(document, name: str, original: dict):
    relays = document.get("relays")
    if relays is None or name not in relays:
        raise RelaySetupError(f"there is no relay named {name} any more")
    if _plain(relays[name]) != original:
        raise RelaySetupError(
            f"the relay {name} changed in the file since this window "
            "opened; nothing written"
        )
    return relays


def edit_relay(
    config,
    name: str,
    original: dict,
    options: dict,
    *,
    new_name: str | None = None,
    db_path: str | None = None,
    edit=None,
):
    """Change ``[relays.NAME]``, found by its name and ``original``.

    ``original`` is the table as the file had it when the form opened:
    a table changed or removed meanwhile is refused, never another one
    changed. ``new_name`` renames it (the caller refuses that while the
    relay runs).

    Raises:
        RelaySetupError: As :func:`add_relay`, or the table changed.
    """
    target = new_name or name
    if not NAME.fullmatch(target):
        raise RelaySetupError(
            "the name must start with a letter or digit and use only "
            "letters, digits, - and _ (48 at most)"
        )

    def change(document):
        import tomlkit

        relays = _find(document, name, original)
        if target != name:
            if target in relays:
                raise RelaySetupError(f"a relay named {target} exists already")
            table = tomlkit.table()
            _fill(table, options)
            del relays[name]
            relays[target] = table
        else:
            _fill(relays[name], options)
        _set_db_path(document, db_path)

    return _edit(config, change, edit=edit)


def allow_host(config, name: str, original: dict, peer: str, *, edit=None):
    """Add the IP address ``peer`` to ``[relays.NAME] allowed_hosts``
    (PLAN 40), refusing a table changed since ``original`` was read.
    A running relay applies it when restarted.

    Raises:
        RelaySetupError: Not an address, or the table changed.
    """
    import ipaddress

    try:
        address = str(ipaddress.ip_address(peer))
    except ValueError as exc:
        raise RelaySetupError(f"not an IP address: {peer!r}") from exc

    def change(document):
        import tomlkit

        relays = _find(document, name, original)
        hosts = relays[name].get("allowed_hosts")
        if hosts is None:
            hosts = tomlkit.array()
            relays[name]["allowed_hosts"] = hosts
        if address not in [str(item) for item in hosts]:
            hosts.append(address)

    return _edit(config, change, edit=edit)


def remove_relay(config, name: str, original: dict, *, edit=None):
    """Remove ``[relays.NAME]``; its certificate, key and users stay.

    Raises:
        RelaySetupError: It changed or went since the page read it.
    """

    def change(document):
        relays = _find(document, name, original)
        del relays[name]
        if not relays:
            del document["relays"]

    return _edit(config, change, edit=edit)


def certificate(path, *, runner=subprocess.run) -> dict:
    """The certificate's subject, names and expiry, for display only.

    Returns:
        A dict whose ``state`` is ``missing``, ``unreadable`` (with
        ``error``) or ``ok`` (with ``subject``, ``names`` and
        ``expires``).
    """
    path = Path(path)
    if not os.path.lexists(path):
        return {"state": "missing"}
    try:
        result = runner(
            [
                "openssl",
                "x509",
                "-noout",
                "-subject",
                "-enddate",
                "-ext",
                "subjectAltName",
                "-in",
                str(path),
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"state": "unreadable", "error": str(exc)}
    if result.returncode != 0:
        detail = (result.stderr or "").strip().splitlines()
        return {
            "state": "unreadable",
            "error": detail[-1] if detail else "openssl failed",
        }
    subject = expires = ""
    names = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if line.startswith("subject="):
            subject = line.removeprefix("subject=").strip()
        elif line.startswith("notAfter="):
            expires = line.removeprefix("notAfter=").strip()
        elif line.startswith(("DNS:", "IP Address:", "IP:")):
            names = [part.strip() for part in line.split(",")]
    return {
        "state": "ok",
        "subject": subject,
        "names": names,
        "expires": expires,
    }


def relays(config, *, runner=subprocess.run) -> list[dict]:
    """The configured relays, for the page; read-only, contacts nothing.

    Each has ``name``, ``host``, ``https_port``, ``http_port``,
    ``db_path``, ``state`` (its unit's, or ``unknown``),
    ``certificate`` (:func:`certificate`), ``users_file``, ``users``
    (a count, or ``None`` when the file cannot be read),
    ``users_error``, ``waiting`` (why an active one does not serve yet,
    or ``None``), ``written`` (the table as the file has it) and
    ``refused`` (recent refusals not yet allowed, from
    :func:`kp_sync.relay.refusals.recent`).
    """
    from kp_sync.paths import ensure_run_dir
    from kp_sync.relay import hosts, refusals, waiting
    from kp_sync.services import ServiceError, _state, service_unit

    run_dir = ensure_run_dir(config.profile)

    try:
        written = written_relays(config)
    except RelaySetupError:
        written = {}
    rows = []
    for name, settings in sorted(config.relays.items()):
        try:
            state = _state(service_unit(config, "relay", name), runner=runner)
        except ServiceError:
            state = "unknown"
        waits = (
            waiting.reason(config, run_dir, runner=runner)
            if state == "active"
            else None
        )
        try:
            count, problem = len(users.load(settings["users_file"])), None
        except users.UsersError as exc:
            count, problem = None, str(exc)
        rows.append(
            {
                "name": name,
                "host": settings["host"],
                "https_port": settings["https_port"],
                "http_port": settings["http_port"],
                "db_path": config.access.get("db_path"),
                "state": state,
                "waiting": waits,
                "certificate": certificate(
                    settings["tls_cert"], runner=runner
                ),
                "users_file": str(settings["users_file"]),
                "users": count,
                "users_error": problem,
                "written": written.get(name, {}),
                "refused": [
                    item
                    for item in refusals.recent(run_dir, name)
                    if not hosts.covers(
                        settings["allowed_hosts"], item["peer"]
                    )
                ],
            }
        )
    return rows


def user_names(path) -> list[str]:
    """The names in a users file (never its hashes).

    Raises:
        RelaySetupError: The file cannot be read or is invalid.
    """
    try:
        return sorted(users.load(path))
    except users.UsersError as exc:
        raise RelaySetupError(str(exc)) from exc


def add_user(path, name: str, password: str) -> None:
    """Add ``name`` or replace its password; written 0600 atomically.

    Raises:
        RelaySetupError: The name or password is not accepted.
    """
    try:
        users.add(path, name, password)
    except users.UsersError as exc:
        raise RelaySetupError(str(exc)) from exc


def remove_user(path, name: str) -> None:
    """Remove ``name``.

    Raises:
        RelaySetupError: It is not in the file, or the file is invalid.
    """
    try:
        removed = users.remove(path, name)
    except users.UsersError as exc:
        raise RelaySetupError(str(exc)) from exc
    if not removed:
        raise RelaySetupError(f"there is no user {name} in {path}")


def generate_password() -> str:
    """20 random URL-safe characters (120 bits)."""
    return secrets.token_urlsafe(15)
