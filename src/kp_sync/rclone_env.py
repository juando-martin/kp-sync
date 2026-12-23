# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The environment that rclone runs with.

An endpoint's ``rclone_config`` alone decides which configuration its
rclone uses. ``--config`` beats ``RCLONE_CONFIG``, but a variable
``RCLONE_CONFIG_NAME_KEY`` beats the file that ``--config`` names, so a
user's own variable could switch the account.
"""

import os
from collections.abc import Mapping

#: The password of an encrypted configuration file, no remote's setting.
PASSWORD = "RCLONE_CONFIG_PASS"


def rclone_environment(
    config: object | None, environ: Mapping[str, str] | None = None
) -> dict[str, str] | None:
    """What to run rclone with when it is given the file ``config``.

    Returns:
        ``environ`` (default this process's) without the variables that
        choose or change a configuration, or ``None``, the unchanged
        environment, without a file.
    """
    if config is None:
        return None
    source = os.environ if environ is None else environ
    return {
        name: value
        for name, value in source.items()
        if name == PASSWORD
        or not (name == "RCLONE_CONFIG" or name.startswith("RCLONE_CONFIG_"))
    }
