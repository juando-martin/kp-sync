# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The ``[relays.NAME]`` configuration tables, checked and completed.

``config.py`` calls :func:`parse_relay` for each table and turns its
``ValueError`` into a ``ConfigError``. Keys and defaults: the
configuration chapter; rules: the relay chapter.
"""

import posixpath
import re
import ssl
from pathlib import Path

from kp_sync.relay import hosts

#: Most bytes of a key file the relay delivers.
MAX_KEY_FILE = 512 * 1024

DEFAULTS = {
    "remote_python": "python3",
    "listen_address": "0.0.0.0",
    "https_port": 8443,
    "http_port": 0,
    "key_wait": 180,
    "approve_timeout": 30,
    "reapprove_window": 0,
    "anonymous_get": "ask",
    "challenge_basic_auth": True,
    "autostart": False,
    "challenge_window": 10,
    "max_put_bytes": 64 * 1024 * 1024,
}
KEYS = set(DEFAULTS) | {
    "host",
    "allowed_hosts",
    "key_dir",
    "key_name",
    "tls_cert",
    "tls_key",
    "users_file",
}
_HOST = re.compile(r"[^\s\x00-\x1f\x7f-][^\s\x00-\x1f\x7f]*\Z")
_PYTHON = re.compile(r"[A-Za-z0-9._/+][A-Za-z0-9._/+-]*\Z")
_KEY_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")


def python_hint(name: str, python: str) -> str:
    """How to point relay ``name`` at another Python on the
    intermediary, after ``python`` could not run the relay."""
    return (
        f"{python} on the intermediary is missing or older than 3.7: set "
        f"remote_python in [relays.{name}] to another one there, e.g. "
        f'"python3.12" or a full path'
    )


class KeyPassphrase(ValueError):
    """The TLS key needs a passphrase, which a relay cannot ask for."""


def _no_passphrase():
    raise KeyPassphrase(
        "the key needs a passphrase; the relay needs an unencrypted key "
        "(openssl pkey -in KEY -out NEW_KEY)"
    )


def server_context(cert, key):
    """A server TLS context with this PEM certificate and key.

    Raises:
        KeyPassphrase: The key is encrypted (never asked on a terminal).
        OSError: They cannot be read or do not match (``ssl.SSLError``).
    """
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(cert), str(key), password=_no_passphrase)
    return context


def relay_directory(home):
    """``~/.config/kp-sync/relay``, the relay's private files."""
    return Path(home) / ".config" / "kp-sync" / "relay"


def _path(value, home, key):
    if not isinstance(value, str) or not value or "\0" in value:
        raise ValueError(f"{key} must be a non-empty path")
    if value == "~" or value.startswith("~/"):
        return Path(home) / value[2:]
    path = Path(value)
    if not path.is_absolute():
        raise ValueError(f"{key} must be an absolute path or start with ~/")
    return path


def _integer(options, key, minimum, maximum=None):
    value = options[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{key} must be an integer")
    if value < minimum or (maximum is not None and value > maximum):
        raise ValueError(f"{key} is out of range")
    return value


def parse_relay(name, options, *, home, has_key_file):
    """Check one relay's options; return them with defaults filled in.

    Args:
        name: The table's name (already a valid service name).
        options: The table's values.
        home: The home directory for ``~`` and the default paths.
        has_key_file: Whether the profile uses a key file.

    Raises:
        ValueError: Naming the key that is wrong.
    """
    unknown = set(options) - KEYS
    if unknown:
        raise ValueError(f"unknown key(s): {', '.join(sorted(unknown))}")
    values = dict(DEFAULTS)
    values.update(options)
    host = values.get("host")
    if not isinstance(host, str) or not _HOST.match(host):
        raise ValueError("host must be an ssh destination")
    python = values["remote_python"]
    if not isinstance(python, str) or not _PYTHON.match(python):
        raise ValueError("remote_python must be a program name or path")
    try:
        kind, _ = hosts.parse_entry(values["listen_address"])
    except ValueError:
        kind = None
    if kind != "address":
        raise ValueError("listen_address must be an IP address")
    https = _integer(values, "https_port", 0, 65535)
    plain = _integer(values, "http_port", 0, 65535)
    for port, key in ((https, "https_port"), (plain, "http_port")):
        if 0 < port < 1024:
            raise ValueError(f"{key} must be 0 or 1024-65535")
    if not https and not plain:
        raise ValueError("https_port or http_port must be set")
    if https and https == plain:
        raise ValueError("https_port and http_port must differ")
    if values["anonymous_get"] not in {"ask", "deny"}:
        raise ValueError("anonymous_get must be ask or deny")
    if not https and values["anonymous_get"] == "deny":
        raise ValueError(
            "HTTP only with anonymous_get = deny would serve nothing"
        )
    try:
        hosts.parse_entries(values.get("allowed_hosts"))
        values["allowed_hosts"] = list(values["allowed_hosts"])
    except ValueError as exc:
        raise ValueError(f"allowed_hosts: {exc}") from None
    for key, minimum in (
        ("key_wait", 1),
        ("approve_timeout", 1),
        ("reapprove_window", 0),
        ("challenge_window", 1),
        ("max_put_bytes", 1),
    ):
        _integer(values, key, minimum)
    for key in ("challenge_basic_auth", "autostart"):
        if not isinstance(values[key], bool):
            raise ValueError(f"{key} must be true or false")
    if has_key_file:
        key_dir, key_name = values.get("key_dir"), values.get("key_name")
        if (
            not isinstance(key_dir, str)
            or not key_dir.startswith("/")
            or "\0" in key_dir
            or ".." in key_dir.split("/")
        ):
            raise ValueError("key_dir must be an absolute remote path")
        values["key_dir"] = posixpath.normpath(key_dir)
        if not isinstance(key_name, str) or not _KEY_NAME.match(key_name):
            raise ValueError("key_name must be a plain file name")
    directory = relay_directory(home)
    values["tls_cert"] = _path(
        values.get("tls_cert", str(directory / f"{name}.crt")),
        home,
        "tls_cert",
    )
    values["tls_key"] = _path(
        values.get("tls_key", str(directory / f"{name}.key")),
        home,
        "tls_key",
    )
    values["users_file"] = _path(
        values.get("users_file", str(directory / "users")),
        home,
        "users_file",
    )
    return values
