# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Apply a changed configuration by restarting an idle daemon.

There is no ``reload`` request (see "Configuration changes and the
running daemon" in the GUI chapter): a daemon reads its configuration
when it starts. After a validated write, :func:`restart_when_idle`
restarts the profile's daemon only when nothing uses it, and otherwise
returns the reasons, so the change waits for the daemon's next start
(after ``idle_exit``, or a restart the user asks for later). It never
starts a daemon that is not running and never forces a restart.
"""

import subprocess
from pathlib import Path

from kp_sync.config import Config
from kp_sync.paths import ensure_run_dir
from kp_sync.services import manage_daemon_service
from kp_sync.upgrade import daemon_running, read_status, use_refusals


def restart_refusals(
    config: Config,
    directory: Path | None = None,
    *,
    runner=subprocess.run,
) -> list[str] | None:
    """The reasons not to restart the profile's daemon now.

    Returns:
        ``None`` when no daemon is running (it reads the configuration
        at its next start), else the reasons; empty means it is idle.
        The reasons are the leases, live sessions and running
        applications ``upgrade`` refuses on, a pending decision and a
        running synchronization.
    """
    directory = directory or ensure_run_dir(config.profile)
    if not daemon_running(directory):
        return None
    try:
        status = read_status(config, directory)
        # Only what uses this profile's daemon: another profile's
        # relay keeps working while this one restarts.
        reasons = use_refusals(
            config, status, runner=runner, every_profile=False
        )
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        return [f"cannot read the daemon's status: {exc}"]
    decisions = status.get("decisions", {})
    if decisions:
        reasons.insert(
            0, f"{len(decisions)} pending decision(s): run 'kp-sync resolve'"
        )
    if status.get("syncing"):
        reasons.insert(0, "a synchronization is running")
    return reasons


def restart_when_idle(
    config: Config,
    directory: Path | None = None,
    *,
    runner=subprocess.run,
    restart=manage_daemon_service,
) -> tuple[str, list[str]]:
    """Restart the profile's daemon if it is running and idle.

    Returns:
        ``("not running", [])``, ``("restarted", [])`` or
        ``("not now", reasons)``.

    Raises:
        kp_sync.services.ServiceError: If the restart fails.
    """
    reasons = restart_refusals(config, directory, runner=runner)
    if reasons is None:
        return "not running", []
    if reasons:
        return "not now", reasons
    # The stop is the daemon's graceful one: a bounded final sync.
    restart(config, "restart", runner=runner)
    return "restarted", []
