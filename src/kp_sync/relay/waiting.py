# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Whether a running relay still waits for its key drive.

Nothing records it: a relay serves from its socket, which it removes
when it starts and creates once it has the key file.
"""

import subprocess
from pathlib import Path

from kp_sync import drive_key


def socket_path(run_dir) -> Path:
    """The unix socket of the profile's one running relay."""
    return Path(run_dir) / "relay" / "http.sock"


def reason(config, run_dir, *, runner=subprocess.run) -> str | None:
    """Why the profile's active relay waits; ``None`` if it does not.

    Only for a relay whose unit is active.
    """
    if not drive_key.is_away(config.key_file) or socket_path(run_dir).exists():
        return None
    return drive_key.explain(config.key_file, run_dir, runner=runner)
