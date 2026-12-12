# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Unit tests for kp-sync.

Importing this package points ``HOME``, the XDG base directories and
``XDG_RUNTIME_DIR`` at a private temporary directory, so no test can
read or change the real home (production profiles, ``~/.ssh``,
KeePassXC association metadata) or reach the real runtime directory
(daemon sockets, hubs, pending decisions). ``tests/test_isolation.py``
imports it, so it also applies under ``unittest discover -s tests``,
which imports every test module before running any test. ``TMPDIR`` is
left as the caller set it (runtime storage, by the documented command).
"""

import atexit
import os
import shutil
import tempfile
from pathlib import Path

REAL_HOME = os.environ.get("HOME")
REAL_RUNTIME_DIR = os.environ.get("XDG_RUNTIME_DIR")
ROOT = Path(tempfile.mkdtemp(prefix="kp-sync-tests-"))
atexit.register(shutil.rmtree, ROOT, ignore_errors=True)

HOME = ROOT / "home"
RUNTIME_DIR = ROOT / "run"
for _directory in (HOME, RUNTIME_DIR):
    _directory.mkdir(mode=0o700)
os.environ["HOME"] = str(HOME)
os.environ["XDG_RUNTIME_DIR"] = str(RUNTIME_DIR)
for _name, _relative in (
    ("XDG_CONFIG_HOME", ".config"),
    ("XDG_DATA_HOME", ".local/share"),
    ("XDG_STATE_HOME", ".local/state"),
    ("XDG_CACHE_HOME", ".cache"),
):
    os.environ[_name] = str(HOME / _relative)

# Never a Qt window on the real display: a Qt dialog a test reaches
# (the default GUI backend is qt when PySide6 is installed) renders
# offscreen. Tests of the windows set this too.
os.environ["QT_QPA_PLATFORM"] = "offscreen"

# Never the real machine's ID: hubs are named by their host, as on a
# machine without one. Tests of the identity write their own.
from kp_sync import host_identity as _host_identity  # noqa: E402

_host_identity.MACHINE_ID = ROOT / "machine-id"

# Never ask the real NetworkManager or open network connections from
# the cloud reach check: report "unknown" and a successful connect,
# so endpoints behave as without the check. Tests of the check inject
# their own probes.
from kp_sync import reach as _reach  # noqa: E402

_reach.PROBES = _reach.Probes(
    connectivity=lambda timeout: "unknown",
    connect=lambda host, port, timeout: None,
)

# Never ask the real systemd whether a test daemon's service failed:
# a client waiting for a reply counts the daemon as there. Tests of the
# watch inject their own check.
from kp_sync.daemon import client as _client  # noqa: E402

_client.Client._daemon_gone = lambda self: False
# Nor whether the installed release's units serve a profile (tests run
# from a checkout): tests/test_client_start.py tests the real check.
_client.REAL_REFUSE_RELEASE_DAEMON = _client.Client._refuse_release_daemon
_client.Client._refuse_release_daemon = lambda self: None
