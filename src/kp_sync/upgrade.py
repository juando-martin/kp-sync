# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Install a release from PyPI and bring the installation up to date.

``kp-sync upgrade`` replaces the package with the daemon stopped, then
runs the new release's ``kp-sync post-install``, which refreshes the
units and restarts the daemon (rules in "Upgrading an installation",
configuration and commands chapter).

Everything :func:`upgrade` needs after pip has run is imported here, at
the top: a later import would load the new release into this process.
"""

import contextlib
import fcntl
import hashlib
import importlib.metadata
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import kp_sync
from kp_sync.config import Config
from kp_sync.daemon.client import Client
from kp_sync.engine import SyncEngine
from kp_sync.integration import (
    _kp_sync_target,
    default_install_paths,
    installed_executable,
    unit_names,
)
from kp_sync.lock import LockTimeout, file_lock
from kp_sync.log import error, logged
from kp_sync.paths import ensure_run_dir
from kp_sync.pending import _read_private_json
from kp_sync.services import (
    _ACTIVE_STATES,
    _DAEMON_STOP_TIMEOUT,
    ServiceError,
    _daemon_state,
    _daemon_systemctl,
    _daemon_unit,
    manage_daemon_service,
)
from kp_sync.ui.none import NoneUI

PYPI_JSON = "https://pypi.org/pypi/kp-sync/json"
PYPI_VERSION_JSON = "https://pypi.org/pypi/kp-sync/{version}/json"
WHEEL_HOST = "files.pythonhosted.org"
VERSION = re.compile(r"\d+\.\d+\.\d+\Z")
#: The first release with ``post-install``.
FIRST_VERSION = "0.10.0"
MAX_JSON = 16 * 1024 * 1024
MAX_WHEEL = 64 * 1024 * 1024
DAEMON_LOCK_TIMEOUT = 5
TRIGGERS = ("socket", "path", "timer")


class UpgradeError(RuntimeError):
    """Raised when an upgrade is refused or fails."""


@dataclass(frozen=True)
class Release:
    """One release's wheel on PyPI."""

    version: str
    url: str
    filename: str
    sha256: str


def version_key(version: str) -> tuple[int, ...]:
    """Return the comparable form of an ``X.Y.Z`` version."""
    return tuple(int(part) for part in version.split("."))


# Environment ----------------------------------------------------------


def check_environment(*, pip: bool = True, runner=subprocess.run) -> str:
    """Return the path of this installed kp-sync program.

    Args:
        pip: Also require a pip that can install into the environment.
        runner: Runs external commands.

    Raises:
        UpgradeError: If this is not an ordinary installation in its own
            virtual environment.
    """
    if sys.prefix == sys.base_prefix:
        raise UpgradeError(
            "kp-sync is not installed in a virtual environment; "
            "upgrade it the way it was installed"
        )
    try:
        distribution = importlib.metadata.distribution("kp-sync")
    except importlib.metadata.PackageNotFoundError:
        raise UpgradeError("kp-sync runs from a checkout") from None
    installed = Path(distribution.locate_file("kp_sync/__init__.py"))
    running = Path(kp_sync.__file__)
    try:
        origin = json.loads(distribution.read_text("direct_url.json") or "{}")
        editable = bool(origin.get("dir_info", {}).get("editable"))
    except (ValueError, AttributeError):
        raise UpgradeError("unreadable kp-sync installation record") from None
    if editable:
        raise UpgradeError("kp-sync is an editable installation")
    if os.path.realpath(installed) != os.path.realpath(running):
        raise UpgradeError("kp-sync runs from a checkout")
    program = Path(sys.prefix) / "bin" / "kp-sync"
    command = installed_executable()
    if not os.path.isabs(command) or os.path.realpath(
        command
    ) != os.path.realpath(program):
        raise UpgradeError(
            f"{command} is not this environment's kp-sync ({program})"
        )
    if pip:
        result = _pip(["--version"], runner=runner)
        if result.returncode != 0:
            raise UpgradeError(
                "this environment has no pip; upgrade kp-sync with the "
                "tool that installed it, then run "
                f"'{command} post-install'"
            )
    return command


def _pip(args, *, runner=subprocess.run):
    """Run this environment's pip, capturing its output."""
    argv = [sys.executable, "-I", "-m", "pip", *args]
    return logged(runner)(argv, capture_output=True, text=True, check=False)


# State ----------------------------------------------------------------


def lock_held(path: Path) -> bool:
    """Whether a process holds the flock at ``path``."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return False
    except BlockingIOError:
        return True
    finally:
        os.close(fd)


def read_status(config: Config, directory: Path, *, ask: bool = True) -> dict:
    """Return the cached status and leases, never starting a daemon.

    The socket unit would start one on connecting, so the daemon is
    asked only when its lock is held. ``ask=False`` uses the files.
    """
    if ask and lock_held(directory / "daemon.lock"):
        return Client(config, directory).request("status", activate=False)
    result = (
        SyncEngine(config, (), run_directory=directory, ui=NoneUI())
        .status()
        .to_dict()
    )
    leases = {}
    path = directory / "leases.json"
    if os.path.lexists(path):
        payload = _read_private_json(path)
        if not isinstance(payload, dict) or not isinstance(
            payload.get("leases"), list
        ):
            raise ValueError("invalid leases file")
        leases = {row["name"]: row for row in payload["leases"]}
    result["leases"] = leases
    return result


def lease_refusals(status: dict) -> list[str]:
    """Reasons the leases and live sessions in ``status`` give.

    A pending decision's own lease is not one: ``post-install`` must
    work while a release that fixes the decision is being installed.
    """
    reasons = [
        f"in use: {name}"
        + {
            "app": " (quit the application)",
            "drive": " (unplug the key drive)",
            "session": " (end the session)",
            "access": " (end the remote access)",
        }.get(lease.get("kind"), "")
        for name, lease in sorted(status.get("leases", {}).items())
        if lease.get("kind") != "pending"
    ]
    reasons += [
        f"live session: {session.get('name', identity)}"
        for identity, session in sorted(status.get("sessions", {}).items())
        if session.get("lifecycle") == "live"
    ]
    return reasons


def refusals(config: Config, directory: Path, *, ask: bool = True):
    """Every reason not to replace the program now.

    Args:
        config: Loaded profile configuration.
        directory: The profile's runtime directory.
        ask: Ask a running daemon; otherwise read only the files.
    """
    reasons = []
    try:
        status = read_status(config, directory, ask=ask)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        return [f"cannot read the status: {exc}"]
    decisions = status.get("decisions", {})
    if decisions:
        reasons.append(
            f"{len(decisions)} pending decision(s): run 'kp-sync resolve'"
        )
    if status.get("summary", {}).get("hub_unsynced"):
        reasons.append("the hub was saved since the last sync")
    if status.get("rescue_needed"):
        reasons.append("the hub is the only copy of its content")
    reasons += lease_refusals(status)
    runtime = ensure_run_dir()
    if any(runtime.glob("keydisk-up-*.pending")):
        reasons.append("a key drive's attachment is not finished")
    for lock in sorted(
        {
            runtime / "daemon.lock",
            *runtime.parent.glob("kp-sync-*/daemon.lock"),
        }
    ):
        if lock.parent != directory and lock_held(lock):
            reasons.append(
                f"another profile's daemon is running ({lock.parent.name})"
            )
    return reasons


def _refuse_private_daemon(config, directory, runner) -> None:
    """Refuse a daemon systemd does not manage: it cannot be stopped."""
    if lock_held(directory / "daemon.lock") and (
        _daemon_state(_daemon_unit(config), runner=runner)
        not in _ACTIVE_STATES
    ):
        raise UpgradeError(
            "a daemon not managed by systemd is running; it exits when idle"
        )


# Package --------------------------------------------------------------


def _read(url: str, limit: int, opener, timeout: float) -> bytes:
    """Read at most ``limit`` bytes from ``url``."""
    with opener(url, timeout=timeout) as reply:
        data = reply.read(limit + 1)
    if len(data) > limit:
        raise UpgradeError(f"{url} is larger than expected")
    return data


def find_release(version: str | None, *, opener=None) -> Release:
    """Return ``version``'s wheel, or the newest final release's.

    Raises:
        UpgradeError: If PyPI cannot be read or has no such wheel.
    """
    opener = opener or urllib.request.urlopen
    if version is not None and not VERSION.match(version):
        raise UpgradeError("VERSION must look like X.Y.Z")
    try:
        if version is None:
            listing = json.loads(_read(PYPI_JSON, MAX_JSON, opener, 30))
            final = [
                name
                for name, files in listing["releases"].items()
                if VERSION.match(name)
                and any(not item.get("yanked") for item in files)
            ]
            if not final:
                raise UpgradeError("PyPI has no final kp-sync release")
            version = max(final, key=version_key)
        listing = json.loads(
            _read(
                PYPI_VERSION_JSON.format(version=version),
                MAX_JSON,
                opener,
                30,
            )
        )
        filename = f"kp_sync-{version}-py3-none-any.whl"
        for item in listing["urls"]:
            if item["filename"] != filename:
                continue
            url, digest = item["url"], item["digests"]["sha256"]
            parts = urlsplit(url)
            if parts.scheme != "https" or parts.hostname != WHEEL_HOST:
                raise UpgradeError(f"unexpected download location: {url}")
            return Release(version, url, filename, digest)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise UpgradeError(
            f"cannot read kp-sync {version or ''} from PyPI: {exc}"
        ) from exc
    raise UpgradeError(f"PyPI has no wheel of kp-sync {version}")


def download(
    release: Release,
    directory: Path,
    *,
    sha256: str | None = None,
    opener=None,
) -> Path:
    """Download and verify a release's wheel into ``directory``.

    Raises:
        UpgradeError: If it cannot be read or a checksum differs.
    """
    opener = opener or urllib.request.urlopen
    try:
        data = _read(release.url, MAX_WHEEL, opener, 300)
    except OSError as exc:
        raise UpgradeError(f"cannot download {release.url}: {exc}") from exc
    digest = hashlib.sha256(data).hexdigest()
    if digest != release.sha256:
        raise UpgradeError(
            f"kp-sync {release.version} from PyPI fails its checksum"
        )
    if sha256 is not None and digest != sha256.lower():
        raise UpgradeError(
            f"kp-sync {release.version} has SHA-256 {digest}, not the given "
            "one"
        )
    path = directory / release.filename
    path.write_bytes(data)
    return path


def _install_args(config: Config, wheel: Path) -> list[str]:
    extra = "[keepassxc]" if config.credentials.get("keepassxc") else ""
    return [
        "install",
        "--no-input",
        "--disable-pip-version-check",
        "--upgrade-strategy",
        "only-if-needed",
        f"{wheel}{extra}",
    ]


def _planned(config, wheel, *, runner) -> list[str]:
    """What pip would install; raise when it could not."""
    report = wheel.parent / "report.json"
    result = _pip(
        [
            *_install_args(config, wheel),
            "--dry-run",
            "--quiet",
            "--report",
            str(report),
        ],
        runner=runner,
    )
    if result.returncode != 0:
        raise UpgradeError(
            "pip cannot install the release; nothing was changed: "
            + (result.stderr.strip() or f"exit {result.returncode}")
        )
    try:
        rows = json.loads(report.read_text(encoding="utf-8"))["install"]
        return [
            f"{row['metadata']['name']} {row['metadata']['version']}"
            for row in rows
        ]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise UpgradeError(f"unreadable pip report: {exc}") from exc


def _install(config, wheel, release, command, *, runner) -> None:
    """Install the wheel and check what resulted."""
    result = _pip([*_install_args(config, wheel), "--quiet"], runner=runner)
    if result.returncode != 0:
        raise UpgradeError(
            "pip install failed: "
            + (result.stderr.strip() or f"exit {result.returncode}")
        )
    result = _pip(["check"], runner=runner)
    broken = [
        line
        for line in (result.stdout or "").splitlines()
        if line.lower().startswith("kp-sync ")
    ]
    if broken:
        raise UpgradeError(
            "kp-sync's requirements are broken: " + "; ".join(broken)
        )
    installed = _version(command, runner)
    if installed != release.version:
        raise UpgradeError(
            f"{command} reports {installed}, expected {release.version}"
        )


def _version(command: str, runner) -> str:
    """The version the installed program reports."""
    try:
        result = logged(runner)(
            [command, "--version"], capture_output=True, text=True, timeout=60
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return f"unknown ({type(exc).__name__})"
    return result.stdout.strip().removeprefix("kp-sync ") or "unknown"


# Units ----------------------------------------------------------------


def _systemctl(args, runner, *, timeout=None) -> str:
    extra = {} if timeout is None else {"timeout": timeout}
    result = _daemon_systemctl(args, runner=runner, **extra)
    if result.returncode != 0:
        raise ServiceError(
            result.stderr.strip() or f"systemctl {' '.join(args)} failed"
        )
    return result.stdout.strip()


def _reset_failed(config, runner) -> None:
    """Forget a start limit reached while the locks were held.

    It fails for units that are not loaded, which need nothing.
    """
    names = unit_names(config)
    for kind in ("service", *TRIGGERS):
        _daemon_systemctl(["reset-failed", names[kind]], runner=runner)


def _active_triggers(config, runner) -> list[str]:
    names = unit_names(config)
    return [
        names[kind]
        for kind in TRIGGERS
        if _daemon_state(names[kind], runner=runner) in _ACTIVE_STATES
    ]


def _stop(config, triggers, runner) -> None:
    """Stop the triggers, the idle sync client and the daemon."""
    if triggers:
        _systemctl(["stop", *triggers], runner, timeout=_DAEMON_STOP_TIMEOUT)
    client = unit_names(config)["sync_service"]
    if _daemon_state(client, runner=runner) in _ACTIVE_STATES:
        _systemctl(["stop", client], runner, timeout=_DAEMON_STOP_TIMEOUT)
    manage_daemon_service(config, "stop", runner=runner)


def _restart_triggers(config, triggers, runner) -> None:
    """Undo :func:`_stop` after a failure; report what cannot be."""
    try:
        _reset_failed(config, runner)
        if triggers:
            _systemctl(["start", *triggers], runner)
    except ServiceError as exc:
        error(f"could not start {', '.join(triggers)} again: {exc}")


@contextlib.contextmanager
def _locks(config, directory: Path):
    """Keep daemons, syncs and access operations from starting."""
    timeout = config.sync["lock_timeout"]
    try:
        with (
            file_lock(directory / "daemon.lock", DAEMON_LOCK_TIMEOUT),
            file_lock(directory / "access-op.lock", timeout),
            file_lock(directory / "lock", timeout),
        ):
            yield
    except LockTimeout:
        raise UpgradeError("kp-sync is busy; try again") from None


def _profile_args(config) -> list[str]:
    return ["--profile", config.profile] if config.profile else []


# Commands -------------------------------------------------------------


def upgrade(
    config: Config,
    version: str | None = None,
    *,
    check: bool = False,
    yes: bool = False,
    sha256: str | None = None,
    interactive: bool = False,
    runner: Callable = subprocess.run,
    opener=None,
    ask: Callable[[str], str] = input,
) -> int:
    """Install a release and run its ``post-install``.

    Args:
        config: Loaded profile configuration.
        version: ``X.Y.Z``, or None for the newest final release.
        check: Only report what would happen.
        yes: Do not ask for confirmation.
        sha256: Expected hash of the wheel, from another source.
        interactive: Whether a terminal can confirm.
        runner: Runs external commands.
        opener: Opens URLs, as ``urllib.request.urlopen``.
        ask: Asks the confirmation.

    Returns:
        The exit status.

    Raises:
        UpgradeError: If refused or failed; units that were stopped have
            been started again.
        ServiceError: If systemd cannot manage the units.
    """
    _daemon_unit(config)  # refuses a custom --config
    if sha256 is not None and not re.fullmatch(r"[0-9a-fA-F]{64}", sha256):
        raise UpgradeError("--sha256 must be 64 hexadecimal digits")
    command = check_environment(runner=runner)
    release = find_release(version, opener=opener)
    current = kp_sync.__version__
    print(f"installed: {current}; PyPI: {release.version}")
    if release.version == current:
        print("nothing to install")
        return 0
    if version is None and version_key(release.version) < version_key(current):
        print("the installed version is newer")
        return 0
    if version_key(release.version) < version_key(FIRST_VERSION):
        raise UpgradeError(
            f"{release.version} has no post-install; follow 'Updating a "
            "machine from PyPI' in examples/README.md"
        )
    directory = ensure_run_dir(config.profile)
    _refuse_private_daemon(config, directory, runner)
    reasons = refusals(config, directory)
    if reasons:
        raise UpgradeError("not now:\n  " + "\n  ".join(reasons))
    if check:
        print("can be upgraded")
        return 0
    with tempfile.TemporaryDirectory(
        prefix="upgrade.", dir=directory
    ) as temporary:
        wheel = download(
            release, Path(temporary), sha256=sha256, opener=opener
        )
        print(f"verified {release.filename}: SHA-256 {release.sha256}")
        print(
            "to install: " + ", ".join(_planned(config, wheel, runner=runner))
        )
        if not yes:
            if not interactive:
                raise UpgradeError("--yes is needed without a terminal")
            if ask("Stop the daemon and install? [y/N] ").lower() != "y":
                print("nothing changed")
                return 1
        triggers = _active_triggers(config, runner)
        try:
            _stop(config, triggers, runner)
            with _locks(config, directory):
                reasons = refusals(config, directory, ask=False)
                if reasons:
                    raise UpgradeError("not now:\n  " + "\n  ".join(reasons))
                _install(config, wheel, release, command, runner=runner)
        except BaseException as exc:
            _restart_triggers(config, triggers, runner)
            print(f"installed now: {_version(command, runner)}")
            if isinstance(exc, (OSError, subprocess.SubprocessError)):
                raise UpgradeError(str(exc)) from exc
            raise
    print(f"installed {release.version}", flush=True)
    argv = [command, *_profile_args(config), "post-install"]
    status = logged(runner)(argv).returncode
    if status != 0:
        error(f"post-install failed; run '{shlex.join(argv)}' again")
    return status


def _own_desktop(config: Config, entry: Path) -> bool:
    """Whether a menu entry is this profile's kp-sync launcher."""
    try:
        metadata = entry.lstat()
        if not stat.S_ISREG(metadata.st_mode):
            return False
        lines = entry.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return False
    for line in lines:
        if line.startswith("Exec="):
            try:
                target = _kp_sync_target(shlex.split(line[5:]))
            except ValueError:
                return False
            return target == (
                ("profile", config.profile)
                if config.profile
                else ("default", None)
            )
    return False


def _other_profiles(config: Config, unit_dir: Path) -> list[str]:
    """Other profiles with installed daemon units."""
    own = unit_names(config)["service"]
    found = []
    for path in sorted(unit_dir.glob("kp-sync*.service")):
        match = re.fullmatch(r"kp-sync(?:@([A-Za-z0-9_-]+))?", path.stem)
        if match and path.name != own:
            found.append(match.group(1) or "(default)")
    return found


def post_install(
    config: Config,
    *,
    home: Path | None = None,
    runner: Callable = subprocess.run,
    readiness=None,
) -> int:
    """Refresh the units and restart the daemon after an installation.

    Args:
        config: Loaded profile configuration.
        home: Home directory holding the units.
        runner: Runs external commands.
        readiness: Waits for the daemon's socket.

    Returns:
        The exit status.

    Raises:
        UpgradeError: If the daemon is in use or cannot be stopped.
        ServiceError: If systemd cannot manage the units.
    """
    unit = _daemon_unit(config)
    command = check_environment(pip=False, runner=runner)
    print(f"kp-sync {kp_sync.__version__} ({command})")
    paths = default_install_paths(home)
    if not (paths.unit_dir / unit).exists():
        print(
            "no units for this profile; activate it with "
            f"'{shlex.join([command, *_profile_args(config)])} service "
            "install daemon --desktop' and 'service enable daemon --now'"
        )
        return 0
    directory = ensure_run_dir(config.profile)
    _refuse_private_daemon(config, directory, runner)
    try:
        reasons = lease_refusals(read_status(config, directory))
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        raise UpgradeError(f"cannot read the status: {exc}") from exc
    if reasons:
        raise UpgradeError("not now:\n  " + "\n  ".join(reasons))
    manage_daemon_service(
        config,
        "install",
        desktop=_own_desktop(
            config, paths.applications_dir / "org.keepassxc.KeePassXC.desktop"
        ),
        paths=paths,
        runner=runner,
    )
    _reset_failed(config, runner)
    # Stopped before the triggers start: the socket unit must own the
    # control socket the new daemon is given.
    manage_daemon_service(config, "stop", runner=runner)
    names = unit_names(config)
    enabled = [
        names[kind]
        for kind in TRIGGERS
        if _daemon_systemctl(
            ["is-enabled", names[kind]], runner=runner
        ).stdout.strip()
        == "enabled"
    ]
    if enabled:
        _systemctl(["start", *enabled], runner)
    manage_daemon_service(config, "start", runner=runner, readiness=readiness)
    print("daemon ready; triggers: " + (", ".join(enabled) or "none enabled"))
    for profile in _other_profiles(config, paths.unit_dir):
        print(f"profile {profile} also has units: run post-install for it")
    return 0


__all__ = [
    "Release",
    "UpgradeError",
    "check_environment",
    "download",
    "find_release",
    "post_install",
    "upgrade",
]
