# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Manage named SSH-session and relay transient units."""

import hashlib
import json
import os
import re
import signal
import socket
import stat
import subprocess
import time
from pathlib import Path

from kp_sync.log import error, info, logged

_RESOURCE_KINDS = {"ssh-session", "relay"}
_ACTIVE_STATES = {"active", "activating", "deactivating", "reloading"}
_DAEMON_READINESS_TIMEOUT = 10
_DAEMON_SOCKET_TIMEOUT = 2
_DAEMON_SYSTEMCTL_TIMEOUT = 15
_DAEMON_STOP_TIMEOUT = 180 + 15
_DAEMON_STOP_ATTEMPTS = 3
_JOURNAL_ATTEMPTS = 10
# systemd's message IDs (sd-messages.h), the same in every version.
_UNIT_STOPPED = "9d1aaa27d60140bd96365438aad20286"
_UNIT_FAILED = "d9b373ed55a64feb8242e02dbe79a49c"


class ServiceError(RuntimeError):
    """Raised when a configured transient service cannot be managed."""

    pass


def _configured(config, resource: str) -> dict:
    if resource == "ssh-session":
        return config.ssh_sessions
    return config.relays


def relay_stop_timeout(config) -> int:
    """Seconds systemd waits for a relay to stop (relay chapter).

    Saves (60), ssh (10), END's possible question and a margin.
    """
    return 60 + 10 + int(config.ui["dialog_timeout"]) + 30


def active_units(pattern: str, *, runner=subprocess.run) -> list[str]:
    """Active user units matching a ``systemctl`` glob ``pattern``."""
    result = _systemctl(
        [
            "list-units",
            "--plain",
            "--no-legend",
            "--state=active,activating,deactivating,reloading",
            pattern,
        ],
        runner=runner,
    )
    if result.returncode != 0:
        raise ServiceError(
            result.stderr.strip() or "systemctl list-units failed"
        )
    return [
        line.split()[0] for line in result.stdout.splitlines() if line.strip()
    ]


def service_unit(config, resource: str, name: str) -> str:
    """Return the transient systemd unit name for a resource."""
    if resource not in _RESOURCE_KINDS:
        raise ServiceError(f"unknown service type: {resource}")
    if name not in _configured(config, resource):
        raise ServiceError(f"no configured {resource} named {name!r}")
    return f"kp-sync-{resource}-{_profile_part(config)}-{name}.service"


def unit_glob(config, resource: str) -> str:
    """A ``systemctl`` pattern for every unit of ``resource`` of this
    profile, configured or not."""
    return f"kp-sync-{resource}-{_profile_part(config)}-*.service"


def own_units(config, resource: str, units, *, profiles_dir=None):
    """Those of ``units`` (matched by :func:`unit_glob`) that are this
    profile's: the glob of profile ``work`` also matches the units of
    profile ``work-old``, whose names extend it."""
    from types import SimpleNamespace

    mine = f"kp-sync-{resource}-{_profile_part(config)}-"
    directory = (
        Path(profiles_dir)
        if profiles_dir is not None
        else Path.home() / ".config" / "kp-sync"
    )
    others = tuple(
        prefix
        for prefix in (
            f"kp-sync-{resource}-"
            + _profile_part(SimpleNamespace(profile=path.stem, source=None))
            + "-"
            for path in directory.glob("*.toml")
            if path.stem not in (config.profile, "config")
        )
        if prefix != mine and prefix.startswith(mine)
    )
    return [
        unit
        for unit in units
        if unit.startswith(mine) and not unit.startswith(others or ("\0",))
    ]


def _profile_part(config) -> str:
    profile = f"profile-{config.profile}" if config.profile else "default"
    if config.profile is None and config.source is not None:
        digest = hashlib.sha256(
            str(config.source.resolve()).encode()
        ).hexdigest()[:8]
        profile = f"{config.source.stem[:20]}-{digest}"
    profile = re.sub(r"[^A-Za-z0-9_-]", "-", profile)
    if len(profile) > 32:
        digest = hashlib.sha256(profile.encode()).hexdigest()[:8]
        profile = f"{profile[:23]}-{digest}"
    return profile


def _systemctl(args, *, runner=subprocess.run):
    try:
        return logged(runner)(
            ["systemctl", "--user", *args],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise ServiceError(f"cannot run systemctl --user: {exc}") from exc


def _state(unit: str, *, runner=subprocess.run) -> str:
    result = _systemctl(["is-active", unit], runner=runner)
    if result.returncode not in {0, 3, 4}:
        raise ServiceError(
            result.stderr.strip() or f"systemctl failed for {unit}"
        )
    return result.stdout.strip() or "inactive"


def _daemon_unit(config) -> str:
    """Return the unit, rejecting unsupported config-file mappings."""
    from kp_sync.integration import unit_names

    if config.profile is None and config.source is not None:
        default_config = (
            Path.home() / ".config" / "kp-sync" / "config.toml"
        ).resolve()
        if config.source.resolve() != default_config:
            raise ServiceError(
                "daemon service controls do not support --config; "
                "use the default config path or a named --profile"
            )
    return unit_names(config)["service"]


def _daemon_systemctl(
    args, *, runner=subprocess.run, timeout=_DAEMON_SYSTEMCTL_TIMEOUT
):
    try:
        return logged(runner)(
            ["systemctl", "--user", *args],
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ServiceError(f"cannot run systemctl --user: {exc}") from exc


def _daemon_state(unit: str, *, runner=subprocess.run) -> str:
    result = _daemon_systemctl(
        ["is-active", unit],
        runner=runner,
    )
    if result.returncode not in {0, 3, 4}:
        raise ServiceError(
            result.stderr.strip() or f"systemctl failed for {unit}"
        )
    return result.stdout.strip() or "inactive"


def _connect_daemon_socket(client, *, timeout: float):
    """Connect with a timeout and validate the socket peer."""
    from kp_sync.daemon.protocol import Connection, peer_uid

    try:
        metadata = client.path.lstat()
    except FileNotFoundError:
        return None
    if (
        not stat.S_ISSOCK(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or metadata.st_mode & 0o077
    ):
        raise ServiceError("daemon socket must be private and user-owned")

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(str(client.path))
    except (FileNotFoundError, ConnectionRefusedError, TimeoutError):
        sock.close()
        return None
    except OSError:
        sock.close()
        raise
    try:
        uid = peer_uid(sock)
    except OSError:
        sock.close()
        raise
    if uid != os.getuid():
        sock.close()
        raise ServiceError("daemon peer belongs to another user")
    return Connection(sock)


def _wait_for_daemon_socket(config, *, timeout: float) -> bool:
    """Wait for a successful, bounded daemon status round trip."""
    from kp_sync.daemon.client import Client
    from kp_sync.daemon.protocol import ProtocolError

    client = Client(config, starter=lambda: None)
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        connection = _connect_daemon_socket(
            client,
            timeout=min(_DAEMON_SOCKET_TIMEOUT, remaining),
        )
        if connection is None:
            time.sleep(min(0.05, remaining))
            continue
        try:
            socket_timeout = min(_DAEMON_SOCKET_TIMEOUT, remaining)
            connection.socket.settimeout(socket_timeout)
            connection.send(
                {
                    "command": "status",
                    "wait": True,
                    "ui": "none",
                    "environment": {},
                }
            )
            response = connection.receive()
            response_type = response.get("type")
            if response_type == "error":
                message = response.get("message")
                if not isinstance(message, str) or not message:
                    raise ServiceError(
                        "daemon returned an invalid status error"
                    )
                raise ServiceError(f"daemon status request failed: {message}")
            if response_type != "result" or not isinstance(
                response.get("result"), dict
            ):
                raise ServiceError(
                    "daemon returned an invalid status response"
                )
            return True
        except (OSError, EOFError, ProtocolError):
            pass
        finally:
            connection.close()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.05, remaining))


def _properties(text: str) -> dict[str, str]:
    """The ``KEY=VALUE`` lines of ``systemctl show``."""
    pairs = (line.partition("=") for line in text.splitlines())
    return {key: value for key, separator, value in pairs if separator}


def _stop_daemon(unit: str, *, runner=subprocess.run) -> bool:
    """Stop the daemon and check that it ended cleanly.

    Returns:
        Whether something has started the unit again already.
    """
    # Names this run of the unit, also after the next one has begun.
    shown = _daemon_systemctl(
        ["show", "--property=InvocationID", "--no-pager", unit],
        runner=runner,
    )
    stopped = _properties(shown.stdout).get("InvocationID", "")
    result = _daemon_systemctl(
        ["stop", unit], runner=runner, timeout=_DAEMON_STOP_TIMEOUT
    )
    if result.returncode != 0:
        raise ServiceError(result.stderr.strip() or f"could not stop {unit}")
    return _check_daemon_shutdown(unit, stopped, runner=runner)


def _check_journal(unit: str, invocation: str, *, runner) -> None:
    """Reject an unclean end of an earlier run of the unit.

    systemd's properties tell only about the latest run. The journal
    has a record of each: a failure, if any, then that it stopped.
    """
    command = ["journalctl", "--user", "--quiet", "--no-pager"]
    command += ["--output=json", "--output-fields=MESSAGE_ID,UNIT_RESULT"]
    command += [f"USER_INVOCATION_ID={invocation}"]
    command += [f"MESSAGE_ID={_UNIT_FAILED}", f"MESSAGE_ID={_UNIT_STOPPED}"]
    for attempt in range(_JOURNAL_ATTEMPTS if invocation else 0):
        if attempt:
            time.sleep(0.2)  # the journal may be a little behind
        try:
            result = logged(runner)(
                command,
                capture_output=True,
                text=True,
                check=False,
                timeout=_DAEMON_SYSTEMCTL_TIMEOUT,
            )
            records = [json.loads(line) for line in result.stdout.splitlines()]
            found = {
                record["MESSAGE_ID"]: record.get("UNIT_RESULT")
                for record in records
            }
        except (
            OSError,
            subprocess.SubprocessError,
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
        ):
            break
        if _UNIT_FAILED in found:
            raise ServiceError(
                f"daemon shutdown was not clean ({found[_UNIT_FAILED]}) "
                f"for {unit}"
            )
        if _UNIT_STOPPED in found:
            return
    error(
        f"{unit} stopped, but was started again at once, and the journal "
        "does not tell whether it had ended cleanly"
    )


def _check_daemon_shutdown(
    unit: str, stopped: str, *, runner=subprocess.run
) -> bool:
    """Reject systemd stops that required abnormal termination.

    Args:
        unit: The daemon's service.
        stopped: Invocation ID of the run that was stopped, or empty.

    Returns:
        Whether something has started the unit again already.
    """
    result = _daemon_systemctl(
        [
            "show",
            "--property=Result",
            "--property=ExecMainCode",
            "--property=ExecMainStatus",
            "--property=ActiveState",
            "--property=InvocationID",
            "--no-pager",
            unit,
        ],
        runner=runner,
    )
    if result.returncode != 0:
        raise ServiceError(
            result.stderr.strip() or f"could not inspect shutdown of {unit}"
        )
    values = _properties(result.stdout)
    required = {"Result", "ExecMainCode", "ExecMainStatus"}
    if not required.issubset(values):
        raise ServiceError(f"could not verify shutdown result for {unit}")
    latest = values.get("InvocationID", "")
    if stopped and latest and latest != stopped:
        # A trigger or a client was faster: these values are not about
        # the run that was stopped.
        _check_journal(unit, stopped, runner=runner)
        return values.get("ActiveState") in _ACTIVE_STATES
    failure = values.get("Result", "")
    code = values.get("ExecMainCode", "")
    code = {
        "1": "exited",
        "2": "killed",
        "3": "dumped",
    }.get(code, code)
    status_text = values.get("ExecMainStatus", "")
    try:
        status = int(status_text)
    except ValueError as exc:
        raise ServiceError(
            f"systemd reported an invalid exit status for {unit}"
        ) from exc
    if (
        code == "0"
        and failure == "success"
        and values.get("ActiveState") == "inactive"
    ):
        # No exit record: once its triggers are stopped, nothing refers
        # to the stopped unit, so systemd unloads it at once. An unclean
        # stop leaves the unit failed, and failed units keep their
        # record, so this combination means a clean stop.
        return False
    if not failure or code not in {"exited", "killed", "dumped"}:
        raise ServiceError(f"could not verify shutdown result for {unit}")
    if failure and failure != "success":
        raise ServiceError(
            f"daemon shutdown was not clean ({failure}) for {unit}"
        )
    if code == "exited" and status != 0:
        raise ServiceError(
            f"daemon exited with status {status} while stopping {unit}"
        )
    if code == "dumped" or (code == "killed" and status != signal.SIGTERM):
        raise ServiceError(
            f"daemon was terminated by signal {status} while stopping {unit}"
        )
    return False


def manage_daemon_service(
    config,
    action: str,
    *,
    runner=subprocess.run,
    readiness=None,
    now=False,
    desktop=False,
    paths=None,
) -> int:
    """Manage the configured daemon service without using daemon IPC.

    Status only queries systemd. Starting and restarting wait up to ten
    seconds for a successful status response from the daemon protocol.
    Stopping leaves socket activation enabled, so a later request can
    start the daemon again.
    """
    if action not in {
        "start",
        "stop",
        "restart",
        "status",
        "enable",
        "disable",
        "install",
        "uninstall",
    }:
        raise ServiceError(f"unknown daemon service action: {action}")
    unit = _daemon_unit(config)
    if now and action not in {"enable", "disable"}:
        raise ServiceError("--now is only valid for enable/disable")
    if desktop and action not in {"install", "uninstall"}:
        raise ServiceError("--desktop is only valid for install/uninstall")
    if action == "install":
        from kp_sync.integration import installed_executable, install_units

        installed = install_units(
            config,
            paths=paths,
            executable=installed_executable(),
            enable=False,
            desktop=desktop,
            runner=runner,
            check_executable=True,
        )
        result = _daemon_systemctl(["daemon-reload"], runner=runner)
        if result.returncode:
            raise ServiceError(
                result.stderr.strip()
                or "files installed, but systemd daemon-reload failed"
            )
        for path in installed:
            info(f"installed {path}")
        info("activation unchanged; use service enable daemon [--now]")
        return 0
    if action in {"enable", "disable", "uninstall"}:
        return _manage_activation(
            config,
            action,
            now=now,
            desktop=desktop,
            paths=paths,
            runner=runner,
        )
    state = _daemon_state(unit, runner=runner)

    if action == "status":
        print(f"{unit}: {state}")
        from kp_sync.integration import unit_names

        names = unit_names(config)
        for kind in ("socket", "path", "timer"):
            trigger = names[kind]
            result = _daemon_systemctl(["is-enabled", trigger], runner=runner)
            enabled = result.stdout.strip()
            if result.returncode not in {0, 1, 3, 4} or not enabled:
                raise ServiceError(
                    result.stderr.strip()
                    or f"could not inspect enablement of {trigger}"
                )
            active = _daemon_state(trigger, runner=runner)
            print(f"{trigger}: {active}; {enabled}")
        return 0 if state in _ACTIVE_STATES else 1

    if action == "stop":
        if state not in _ACTIVE_STATES:
            info(f"{unit} is not running; activation settings unchanged")
            return 0
        for _ in range(_DAEMON_STOP_ATTEMPTS):
            if not _stop_daemon(unit, runner=runner):
                break
        else:
            raise ServiceError(
                f"{unit} is running: each time it stopped, something "
                "started it again"
            )
        info(
            f"stopped {unit}; activation settings unchanged; enabled "
            "triggers can start it again"
        )
        return 0

    if action == "restart":
        if state in _ACTIVE_STATES:
            # Started again already is what comes next anyway.
            _stop_daemon(unit, runner=runner)
        result = _daemon_systemctl(["start", unit], runner=runner)
        if result.returncode != 0:
            raise ServiceError(
                result.stderr.strip() or f"could not start {unit}"
            )
    elif state not in _ACTIVE_STATES:
        result = _daemon_systemctl(["start", unit], runner=runner)
        if result.returncode != 0:
            raise ServiceError(
                result.stderr.strip() or f"could not start {unit}"
            )

    check_ready = readiness or _wait_for_daemon_socket
    try:
        ready = check_ready(config, timeout=_DAEMON_READINESS_TIMEOUT)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise ServiceError(
            f"daemon socket did not become ready: {exc}"
        ) from exc
    if not ready:
        raise ServiceError(
            f"{unit} started but its control socket did not become ready "
            f"within {_DAEMON_READINESS_TIMEOUT} seconds"
        )
    info(f"{unit} is ready")
    return 0


def _manage_activation(config, action, *, now, desktop, paths, runner):
    from kp_sync.integration import (
        unit_names,
        uninstall_files,
        remove_installed_files,
    )

    names = unit_names(config)
    all_triggers = [names[kind] for kind in ("socket", "path", "timer")]
    configured = [names["socket"]]
    if config.daemon["hub_path_unit"]:
        configured.append(names["path"])
    if config.daemon["idle_sync"]:
        configured.append(names["timer"])

    def command(args, *, timeout=_DAEMON_SYSTEMCTL_TIMEOUT):
        result = _daemon_systemctl(args, runner=runner, timeout=timeout)
        if result.returncode:
            raise ServiceError(
                result.stderr.strip() or f"systemctl {' '.join(args)} failed"
            )
        return result.stdout.strip()

    files = (
        uninstall_files(config, paths=paths, desktop=desktop)
        if action == "uninstall"
        else []
    )
    loaded = {}
    for name in names.values():
        load = command(["show", "--property=LoadState", "--value", name])
        if load not in {"loaded", "not-found"}:
            raise ServiceError(f"cannot manage {name}: load state {load!r}")
        loaded[name] = load == "loaded"
    if action == "enable":
        required = [names["service"], *configured]
        if config.daemon["idle_sync"]:
            required.append(names["sync_service"])
        missing = [name for name in required if not loaded[name]]
        if missing:
            raise ServiceError(
                "units are not installed; run service install daemon first: "
                + ", ".join(missing)
            )
        command(["enable", *configured])
        if now:
            command(["start", *configured])
        info(
            "enabled daemon activation"
            + (" and started triggers" if now else "")
        )
        return 0

    triggers = [name for name in all_triggers if loaded[name]]
    if triggers:
        command(["disable", *triggers])
    if now or action == "uninstall":
        if triggers:
            command(["stop", *triggers], timeout=_DAEMON_STOP_TIMEOUT)
        if loaded[names["sync_service"]]:
            command(
                ["stop", names["sync_service"]], timeout=_DAEMON_STOP_TIMEOUT
            )
        if loaded[names["service"]]:
            manage_daemon_service(config, "stop", runner=runner)
    if action == "uninstall":
        for group in files:
            remove_installed_files(group)
        command(["daemon-reload"])
        info("removed selected-profile unit files; shared templates retained")
    info(
        "daemon activation disabled; explicit requests and desktop/udev "
        "launchers can still start it"
    )
    return 0


def manage_service(
    config,
    action: str,
    resource: str,
    name: str,
    *,
    runner=subprocess.run,
) -> int:
    """Start, stop, or report a configured transient user service.

    Commands use ``systemctl --user`` and ``systemd-run --user`` through
    ``runner``. Raises ``ServiceError`` if systemd rejects it.
    """
    unit = service_unit(config, resource, name)
    if (
        action == "start"
        and resource == "ssh-session"
        and not config.sessions["enabled"]
    ):
        raise ServiceError(
            "sessions are disabled; set enabled = true in [sessions]"
        )
    state = _state(unit, runner=runner)
    if action == "status":
        print(f"{unit}: {state}")
        if resource == "relay" and state in _ACTIVE_STATES:
            from kp_sync.paths import ensure_run_dir
            from kp_sync.relay import waiting

            why = waiting.reason(
                config, ensure_run_dir(config.profile), runner=runner
            )
            if why is not None:
                print(f"waiting: {why}")
        return 0 if state in _ACTIVE_STATES else 1
    if action == "start":
        if state in _ACTIVE_STATES:
            info(f"{unit} is already running")
            return 0
        from kp_sync.sessions.session import kp_sync_executable

        command = [kp_sync_executable()]
        if config.profile:
            command.extend(("--profile", config.profile))
        elif config.source is not None:
            command.extend(("--config", str(config.source)))
        command.extend(("service-run", resource, name))
        properties = ["--property=TimeoutStopSec=180"]
        if resource == "relay":
            from kp_sync.integration import unit_names

            properties = [
                f"--property=TimeoutStopSec={relay_stop_timeout(config)}",
                f"--property=After={unit_names(config)['service']}",
                "--property=StandardInput=null",
            ]
        result = logged(runner)(
            [
                "systemd-run",
                "--user",
                f"--unit={unit}",
                "--collect",
                f"--description=kp-sync {resource} {name}",
                "--property=Type=exec",
                "--property=KillMode=mixed",
                *properties,
                "--property=StandardOutput=null",
                "--property=StandardError=journal",
                "--",
                *command,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            raise ServiceError(
                result.stderr.strip() or f"could not start {unit}"
            )
        info(
            f"started {unit}; logs are available with "
            f"journalctl --user -u {unit}"
        )
        return 0
    if action == "stop":
        if state not in _ACTIVE_STATES:
            info(f"{unit} is not running")
            return 0
        result = _systemctl(["stop", unit], runner=runner)
        if result.returncode != 0:
            raise ServiceError(
                result.stderr.strip() or f"could not stop {unit}"
            )
        info(f"stopped {unit}")
        return 0
    raise ServiceError(f"unknown service action: {action}")


def run_service(config, resource: str, name: str) -> int:
    """Run one configured service owner in the foreground."""
    settings = _configured(config, resource).get(name)
    if settings is None:
        error(f"no configured {resource} named {name!r}")
        return 1
    try:
        if resource == "ssh-session":
            from kp_sync.sessions.session import run_session

            return run_session(
                config,
                settings["target"],
                mode=settings.get("mode"),
                mount_dir=settings.get("mount_dir"),
                unconfined=settings.get("unconfined", False),
                managed=True,
                ui="none",
            )
        if resource == "relay":
            from kp_sync.relay.service import run_relay

            return run_relay(config, name)
        error(f"unknown service type: {resource}")
        return 1
    except (OSError, RuntimeError, ValueError) as exc:
        error(str(exc))
        return 1
