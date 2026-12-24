# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Local ``doctor`` checks of the configured relays.

They read local files only and never contact the intermediary; ``kp-sync
relay check NAME`` is the explicit remote probe.
"""

import shutil
import ssl
import subprocess
import time

from kp_sync import drive_key
from kp_sync.relay import users
from kp_sync.relay.settings import (
    MAX_KEY_FILE,
    KeyPassphrase,
    server_context,
)

EXPIRY_WARNING = 30 * 24 * 3600


def _certificate_end(path, runner):
    """The certificate's expiry (epoch seconds), or None if unknown."""
    if not shutil.which("openssl"):
        return None
    try:
        result = runner(
            ["openssl", "x509", "-noout", "-enddate", "-in", str(path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = result.stdout.strip()
    if result.returncode != 0 or not text.startswith("notAfter="):
        return None
    try:
        return ssl.cert_time_to_seconds(text.removeprefix("notAfter="))
    except ValueError:
        return None


def relay_checks(config, *, runner=subprocess.run, now=time.time):
    """Return ``(name, ok, message)`` for each relay check."""
    checks = []
    if shutil.which("ssh"):
        checks.append(("relay:ssh", True, "ssh is installed"))
    else:
        checks.append(("relay:ssh", False, "ssh is not installed"))
    if config.key_file is not None:
        try:
            size = config.key_file.stat().st_size
            ok = size <= MAX_KEY_FILE
            checks.append(
                (
                    "relay:key-file",
                    ok,
                    (
                        "the key file can be delivered"
                        if ok
                        else "the key file is larger than 512 KiB"
                    ),
                )
            )
        except OSError as exc:
            away = drive_key.is_away(config.key_file)
            checks.append(
                (
                    "relay:key-file",
                    away,
                    (
                        "a relay starts only while the key drive is in: "
                        f"{drive_key.KeyFileAway(config.key_file)}"
                        if away
                        else str(exc)
                    ),
                )
            )
    places = {}
    for name, settings in config.relays.items():
        prefix = f"relay:{name}"
        if settings["https_port"]:
            try:
                server_context(settings["tls_cert"], settings["tls_key"])
                end = _certificate_end(settings["tls_cert"], runner)
                if end is not None and end <= now():
                    checks.append(
                        (
                            f"{prefix}:tls",
                            False,
                            "the certificate has expired (kp-sync relay cert)",
                        )
                    )
                elif end is not None and end - now() < EXPIRY_WARNING:
                    checks.append(
                        (
                            f"{prefix}:tls",
                            True,
                            "WARNING: the certificate expires within 30 "
                            "days (kp-sync relay cert)",
                        )
                    )
                else:
                    checks.append(
                        (f"{prefix}:tls", True, "certificate and key load")
                    )
            except (OSError, KeyPassphrase) as exc:
                checks.append(
                    (
                        f"{prefix}:tls",
                        False,
                        f"cannot load {settings['tls_cert']} and "
                        f"{settings['tls_key']}: {exc} (kp-sync relay cert)",
                    )
                )
            try:
                known = users.load(settings["users_file"])
                if known:
                    checks.append(
                        (
                            f"{prefix}:users",
                            True,
                            f"{len(known)} user(s) can save from KeePass",
                        )
                    )
                else:
                    checks.append(
                        (
                            f"{prefix}:users",
                            True,
                            "WARNING: no users, so KeePass cannot save "
                            "(kp-sync relay users add NAME)",
                        )
                    )
            except users.UsersError as exc:
                checks.append((f"{prefix}:users", False, str(exc)))
        if settings["http_port"] and config.key_file is not None:
            checks.append(
                (
                    f"{prefix}:http",
                    True,
                    "WARNING: plain HTTP is on: the database crosses the "
                    "network in clear; encrypt the file share (SMB3) for "
                    "the key file",
                )
            )
        if settings["reapprove_window"] > 0:
            checks.append(
                (
                    f"{prefix}:reapprove",
                    True,
                    "WARNING: reapprove_window > 0 lets the intermediary "
                    "reuse an approval by naming an approved address",
                )
            )
        if config.key_file is None and settings.get("key_dir"):
            checks.append(
                (
                    f"{prefix}:key",
                    True,
                    "WARNING: key_dir is set but the profile has no key "
                    "file; nothing is delivered",
                )
            )
        if config.key_file is not None:
            place = (settings["host"], settings["key_dir"])
            if place in places:
                checks.append(
                    (
                        f"{prefix}:key-dir",
                        True,
                        f"WARNING: relay {places[place]} uses the same host "
                        "and key_dir; only one of them can run at a time",
                    )
                )
            places.setdefault(place, name)
    return checks
