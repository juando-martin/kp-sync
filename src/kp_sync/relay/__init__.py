# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The relay: Windows KeePass access through an intermediary host.

See the relay chapter of the design (``design/relay.md``).
"""

from importlib import resources

#: The file name remote tracebacks show for the relay program.
PROGRAM_NAME = "kp-sync-relay.py"


def program_source():
    """Return the relay program's source text (``remote.py``)."""
    return resources.files(__name__).joinpath("remote.py").read_text("utf-8")
