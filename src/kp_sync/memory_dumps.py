# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Keep this process's memory off the disk if it crashes.

A crash report (core dump) is a copy of the memory on permanent storage,
and kp-sync's can hold passwords and database contents. See "Error
handling and safety" in the architecture design chapter.
"""

import ctypes
import os
from collections.abc import Mapping

#: Allows crash reports again, to debug a crash.
VARIABLE = "KP_SYNC_CORE_DUMPS"
_PR_SET_DUMPABLE = 4


def allowed(environ: Mapping[str, str] | None = None) -> bool:
    """Whether the user asked for crash reports."""
    value = (os.environ if environ is None else environ).get(VARIABLE, "")
    return value.strip().lower() not in {"", "0", "false", "no", "off"}


def forbid() -> None:
    """Have the kernel write no crash report of this process.

    Programs started later are not covered: ``exec`` clears it. Other
    processes of the user can then neither trace this one nor read
    its ``/proc`` entries beyond ``stat``, ``cmdline`` and the like.
    """
    if allowed():
        return
    try:
        ctypes.CDLL(None).prctl(_PR_SET_DUMPABLE, 0, 0, 0, 0)
    except (AttributeError, OSError):
        pass  # no prctl in this C library: as before
