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
import dataclasses
import fcntl
import hashlib
import http.client
import importlib.metadata
import json
import os
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import kp_sync
from kp_sync import boundvault, drive_setup
from kp_sync.access_names import ACCESS_LOCK_FILE
from kp_sync.config import Config
from kp_sync.daemon.apps import app_specs, scan_processes
from kp_sync.daemon.client import Client, ClientError
from kp_sync.daemon.dbus import KEEPASSXC_NAME, DBusError, DBusMonitor
from kp_sync.daemon.rescue import hub_is_safe_to_remove
from kp_sync.daemon.systemd import SystemdUser, app_unit_name
from kp_sync.desktop_entries import refresh_executable
from kp_sync.engine import SyncEngine
from kp_sync.integration import (
    InstallError,
    _kp_sync_target,
    _safe_write,
    default_install_paths,
    installed_executable,
    render_desktop_entries,
    unit_names,
)
from kp_sync.lock import LockTimeout, file_lock
from kp_sync.log import detail, error, info, logged
from kp_sync.paths import DAEMON_STOPPING, atomic_write, ensure_run_dir
from kp_sync.pending import _read_private_json
from kp_sync.services import (
    _ACTIVE_STATES,
    _DAEMON_STOP_TIMEOUT,
    ServiceError,
    _daemon_state,
    _daemon_systemctl,
    _daemon_unit,
    manage_daemon_service,
    own_units,
)
from kp_sync.sessions.records import SessionStore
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
#: The daemon's lease of a session record, followed by its ID.
SESSION_LEASE = "session-proc:"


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


def installed_key(version: str) -> tuple[int, ...]:
    """Like :func:`version_key` for any installed version.

    A fourth item puts a pre-release (``0.11.0rc1``) before its final
    and a post-release (``0.11.0.post1``) after it.

    Raises:
        UpgradeError: If it does not start with ``X.Y.Z``.
    """
    match = re.match(r"(\d+\.\d+\.\d+)(.*)", version)
    if match is None:
        raise UpgradeError(f"unknown installed version {version!r}")
    suffix = match.group(2)
    if suffix.startswith(".post"):
        rank = 2
    elif suffix == "" or suffix.startswith("+"):
        rank = 1
    else:
        rank = 0
    return (*version_key(match.group(1)), rank)


# Environment ----------------------------------------------------------


def check_environment(
    *,
    replace: bool = True,
    profile: str | None = None,
    runner=subprocess.run,
) -> str:
    """Return the path of this installed kp-sync program.

    Args:
        replace: Also require a virtual environment of its own with a
            pip that can install into it.
        profile: The profile, for the commands the messages name.
        runner: Runs external commands.

    Raises:
        UpgradeError: If this is not an ordinary installation.
    """
    if replace and sys.prefix == sys.base_prefix:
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
    if not replace:
        # Installed in some other way: the program the units would
        # name must be this installation's, not a wrapper or another
        # copy that only reports the same version.
        found = _version(command, runner)
        if (
            not os.path.isabs(command)
            or os.path.realpath(command) not in _own_programs(distribution)
            or found != kp_sync.__version__
        ):
            raise UpgradeError(
                f"{command} is not this kp-sync ({kp_sync.__version__})"
            )
        return command
    if not os.path.isabs(command) or os.path.realpath(
        command
    ) != os.path.realpath(program):
        raise UpgradeError(
            f"{command} is not this environment's kp-sync ({program})"
        )
    result = _pip(["--version"], runner=runner)
    if result.returncode != 0:
        raise UpgradeError(
            "this environment has no pip; upgrade kp-sync with the "
            "tool that installed it, then run "
            f"'{_post_install_command(profile, command)}'"
        )
    return command


def _own_programs(distribution) -> set[str]:
    """The real paths of the distribution's own ``kp-sync`` programs.

    From its installation record: pip and pipx list the console
    script there. Without a record, none can be told apart.
    """
    return {
        os.path.realpath(distribution.locate_file(file))
        for file in distribution.files or ()
        if file.name == "kp-sync"
    }


def _pip(args, *, runner=subprocess.run, **kwargs):
    """Run this environment's pip, capturing its output."""
    argv = [sys.executable, "-I", "-m", "pip", *args]
    return logged(runner)(
        argv, capture_output=True, text=True, check=False, **kwargs
    )


# State ----------------------------------------------------------------


def lock_held(path: Path, *, table: Path = Path("/proc/locks")) -> bool:
    """Whether a process holds the flock at ``path``.

    Read from the kernel's table: taking the lock to find out would
    make a daemon starting just then fail. A lock the table does not
    show (another PID namespace) is met when the locks are taken.
    """
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return False
    key = (
        f"{os.major(metadata.st_dev):02x}:{os.minor(metadata.st_dev):02x}:"
        f"{metadata.st_ino}"
    )
    # The kernel serves the table a page per read and resumes by line
    # number, so a lock taken or released meanwhile shifts the rest and
    # can make a held one skipped (never one that is not held shown).
    # Seen once, it is held; absent, only from two identical readings
    # in a row (nothing changed while reading), or after several.
    previous = None
    for _attempt in range(LOCK_TABLE_READS):
        text = table.read_text(encoding="ascii")
        for line in text.splitlines():
            fields = line.split()
            # A waiting process has "->" in the second column.
            if fields[1:2] == ["FLOCK"] and key in fields:
                return True
        if text == previous:
            return False
        previous = text
    return False


#: Readings of the lock table before a lock not seen counts as not held.
LOCK_TABLE_READS = 8


def daemon_running(directory: Path) -> bool:
    """Whether the profile's daemon runs and is not stopping.

    A stopping daemon holds its lock through its final sync. With socket
    activation, a connection made meanwhile is queued on systemd's
    socket and starts a new daemon once this one has exited, so it is
    asked nothing: its files are read instead.
    """
    return lock_held(directory / "daemon.lock") and not os.path.lexists(
        directory / DAEMON_STOPPING
    )


def read_status(config: Config, directory: Path, *, ask: bool = True) -> dict:
    """Return the cached status and leases, never starting a daemon.

    The socket unit would start one on connecting, so the daemon is
    asked only when its lock is held. ``ask=False`` uses the files.
    """
    # Not the daemon's own answer alone, which is from its last sync.
    hub = Path(config.hub)
    only_copy = (
        not config.hub_persistent
        and not hub.is_symlink()
        and hub.is_file()
        and not hub_is_safe_to_remove(config, directory)
    )
    if ask and daemon_running(directory):
        client = Client(config, directory=directory)
        try:
            # The daemon looks for applications first, so its app
            # leases are current (D-Bus included, under its own rules).
            result = client.request("status", activate=False, refresh=True)
        except ClientError as exc:
            # An older daemon refuses the field: its leases may
            # keep an exited application until its next poll, which
            # refuses (safely) for that long.
            if str(exc) != "unknown request field":
                raise
            result = client.request("status", activate=False)
        result["rescue_needed"] = only_copy or result.get("rescue_needed")
        return result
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
        # A daemon drops expired ones when it loads them.
        leases = {
            row["name"]: row
            for row in payload["leases"]
            if row["expires"] is None or row["expires"] > time.time()
        }
    # As the daemon does: a lease per session record.
    for record in SessionStore(directory).records():
        leases[f"{SESSION_LEASE}{record.id}"] = {"kind": "session"}
    result["leases"] = leases
    result["rescue_needed"] = only_copy
    return result


#: The prefix of the units the removed ``access-owner`` resource ran.
ACCESS_OWNER_UNITS = "kp-sync-access-owner-"


def unfinished_sessions(directory: Path) -> set[str]:
    """Lease names of sessions whose owner process has died."""
    return {
        f"{SESSION_LEASE}{record.id}"
        for record in SessionStore(directory).records()
        if not record.owner_alive()
    }


def running_apps(config: Config, *, runner=subprocess.run) -> set[str]:
    """Return the lease names of the applications running now.

    Their leases live only in the daemon's memory, and it looks for
    processes it did not start only every ``poll_interval``. See also
    :func:`keepassxc_on_dbus`.
    """
    prefix = "kp-sync-app-" + (f"{config.profile}-" if config.profile else "")
    units = set(SystemdUser(runner=runner).active_units(prefix))
    found = set()
    for name, spec in app_specs(config).items():
        unit = app_unit_name(config.profile, name)
        if unit in units:
            found.add(f"app:{name}")
            units.discard(unit)
        elif (
            spec.processes
            and spec.discover
            and scan_processes(Path("/proc"), spec.processes)
        ):
            found.add(f"app:{name}")
    # The prefix also matches other profiles' units; any other unit is
    # an application this profile started and no longer configures.
    others = tuple(
        f"kp-sync-app-{path.stem}-"
        for path in (Path.home() / ".config" / "kp-sync").glob("*.toml")
        if path.stem not in (config.profile, "config")
    )
    for unit in units:
        if not unit.startswith(others):
            name = unit.removeprefix(prefix).removesuffix(".service")
            found.add(f"app:{name}")
    return found


def keepassxc_on_dbus(config: Config, *, runner=subprocess.run) -> bool:
    """Whether KeePassXC owns its D-Bus name, as the daemon asks.

    Seen whatever daemon runs, also when KeePassXC's process has another
    name. Without discovery only the KeePassXC this profile started
    counts (its unit), as in the daemon.

    Raises:
        DBusError: The session bus cannot be asked (``use_refusals``
            then relies on the daemon and the direct scan).
    """
    if not app_specs(config)["keepassxc"].discover:
        return False
    return DBusMonitor(runner=runner).has_owner(KEEPASSXC_NAME)


def use_refusals(
    config: Config,
    status: dict,
    *,
    ignored=frozenset(),
    runner=subprocess.run,
    every_profile=True,
) -> list[str]:
    """Reasons the leases, live sessions and applications give.

    A pending decision's own lease is not one, nor are the ``ignored``
    ones: ``post-install`` must work while a release that fixes a stuck
    decision or unfinished session is being installed. Running relays
    and kp-access owners count for every profile (an upgrade restarts
    every daemon), or with ``every_profile`` false only for
    ``config``'s (restarting only its daemon).
    """
    kinds = {
        name: lease.get("kind")
        for name, lease in status.get("leases", {}).items()
        if lease.get("kind") != "pending" and name not in ignored
    }
    kinds.update(dict.fromkeys(running_apps(config, runner=runner), "app"))
    try:
        if keepassxc_on_dbus(config, runner=runner):
            kinds["app:keepassxc"] = "app"
    except DBusError as exc:
        # No session bus here (SSH, a TTY, cron): a KeePassXC window
        # registers on the desktop's bus, which the daemon asks; its
        # process and unit are still looked for above.
        detail(f"D-Bus not asked whether KeePassXC is open: {exc}")
    hints = {
        "app": " (quit the application)",
        "drive": " (unplug the key drive)",
        "session": " (end or recover the session)",
        "access": " (stop the relay)",
    }
    reasons = [
        f"in use: {name}{hints.get(kind, '')}"
        for name, kind in sorted(kinds.items())
    ]
    reasons += [
        f"live session: {session.get('name', identity)}"
        for identity, session in sorted(status.get("sessions", {}).items())
        if session.get("lifecycle") == "live"
    ]
    # This release removed kp-access's glue: a running owner (of any
    # profile) would call the missing access-op command (relay chapter,
    # "Migration from kp-access").
    reasons += [
        f"a kp-access owner is running ({unit}): stop it with "
        f"'systemctl --user stop {unit}' and migrate to the relay "
        "(see 'Migration from kp-access')"
        for unit in sorted(_access_owner_units(config, runner, every_profile))
    ]
    return reasons + (
        relay_refusals() if every_profile else relay_refusals(config.profile)
    )


def _access_owner_units(config, runner, every_profile) -> list[str]:
    units = SystemdUser(runner=runner).active_units(ACCESS_OWNER_UNITS)
    if every_profile:
        return list(units)
    return own_units(config, "access-owner", units)


_EVERY_PROFILE = object()


def relay_refusals(profile=_EVERY_PROFILE) -> list[str]:
    """A running relay of any profile, or only of ``profile`` (``None``
    for the default one): restarting its daemon would fail its requests
    (a relay's access lease can expire while it still serves, so its
    lock, held for its whole run, is what shows it; relay chapter)."""
    if profile is not _EVERY_PROFILE:
        locks = {ensure_run_dir(profile) / "relay.lock"}
    else:
        runtime = ensure_run_dir()
        locks = {
            runtime / "relay.lock",
            *runtime.parent.glob("kp-sync-*/relay.lock"),
        }
    return [
        f"a relay is running ({lock.parent.name}): stop it with "
        "kp-sync service stop relay NAME"
        for lock in sorted(locks)
        if lock_held(lock)
    ]


def refusals(
    config: Config,
    directory: Path,
    *,
    stopped: bool = False,
    runner=subprocess.run,
) -> list[str]:
    """Every reason not to replace the program now.

    Args:
        config: Loaded profile configuration.
        directory: The profile's runtime directory.
        stopped: The daemons are stopped and their locks held by this
            process; read only the files.
        runner: Runs external commands.
    """
    reasons = []
    try:
        status = read_status(config, directory, ask=not stopped)
        used = use_refusals(config, status, runner=runner)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        return [f"cannot read the status: {exc}"]
    decisions = status.get("decisions", {})
    if status.get("syncing"):
        # Also one just queued for an application the refresh found
        # exited: stopping the daemon would cut it to the bounded
        # shutdown sync.
        reasons.append("a synchronization is running")
    if decisions:
        reasons.append(
            f"{len(decisions)} pending decision(s): run 'kp-sync resolve'"
        )
    if status.get("summary", {}).get("hub_unsynced"):
        reasons.append("the hub was saved since the last sync")
    if status.get("rescue_needed") and not decisions:
        reasons.append("the hub is the only copy of its content")
    reasons += used
    runtime = ensure_run_dir()
    if any(runtime.glob("keydisk-up-*.pending")):
        reasons.append("a key drive's attachment is not finished")
    if stopped:
        return reasons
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


@contextlib.contextmanager
def _one_at_a_time(inherited: int | None = None):
    """Exclude other upgrades and post-installs, of any profile.

    Yields the lock's descriptor. ``inherited`` is the descriptor an
    upgrade handing over passed down: its lock is this one's, so no
    other command can come in between. It is confirmed, never released
    here (that would release the upgrade's own), and closed at the end.
    """
    path = ensure_run_dir() / "upgrade.lock"
    busy = UpgradeError("another kp-sync upgrade or post-install is running")
    if inherited is not None:
        try:
            held = os.fstat(inherited)
            found = os.stat(path, follow_symlinks=False)
            if (held.st_dev, held.st_ino) != (found.st_dev, found.st_ino):
                raise UpgradeError("not the upgrade lock")
            # Granted at once when the upgrade holds it on this very
            # open file; refused when anyone else does.
            fcntl.flock(inherited, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise busy from None
        except OSError as exc:
            raise UpgradeError(f"not the upgrade lock: {exc}") from None
        try:
            yield inherited
        finally:
            os.close(inherited)
        return
    with contextlib.ExitStack() as stack:
        try:
            fd = stack.enter_context(file_lock(path, 0))
        except LockTimeout:
            raise busy from None
        yield fd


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
                # Its wheel, not only some file of it, must be current.
                and any(
                    item.get("filename") == f"kp_sync-{name}-py3-none-any.whl"
                    and not item.get("yanked")
                    for item in files
                )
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
            if item.get("yanked"):
                # Only when asked for by number: a rollback may need it.
                reason = item.get("yanked_reason") or "no reason given"
                print(f"note: {version} is yanked on PyPI ({reason})")
            url, digest = item["url"], item["digests"]["sha256"]
            parts = urlsplit(url)
            if parts.scheme != "https" or parts.hostname != WHEEL_HOST:
                raise UpgradeError(f"unexpected download location: {url}")
            return Release(version, url, filename, digest)
    except (
        OSError,
        http.client.HTTPException,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ) as exc:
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
    except (OSError, http.client.HTTPException) as exc:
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
    atomic_write(path, data)
    return path


def _extras(config: Config, *, distribution=None) -> list[str]:
    """Optional features already in use in this installation."""
    distribution = distribution or importlib.metadata.distribution
    installed = set()
    for name in ("PyNaCl", "PySide6-Essentials", "PySide6", "tomlkit"):
        try:
            distribution(name)
        except importlib.metadata.PackageNotFoundError:
            continue
        installed.add(name)
    extras = []
    if {
        "PySide6-Essentials",
        "PySide6",
    } & installed and "tomlkit" in installed:
        extras.append("gui")
    if config.credentials.get("keepassxc") or "PyNaCl" in installed:
        extras.append("keepassxc")
    return extras


def _extras_text(config: Config) -> str:
    """The selected extras, for ``--check`` and the confirmation."""
    return ", ".join(_extras(config)) or "none"


def _check_report(
    config: Config,
    release: Release,
    current: str,
    requested: str | None,
    *,
    runner,
) -> dict:
    """A non-mutating JSON-ready upgrade decision."""
    report = {
        "installed": current,
        "newest": release.version,
        "action": "upgrade",
        "can_upgrade": False,
        "refusals": [],
        "extras": _extras(config),
    }
    if release.version == current:
        report["action"] = "current"
        return report
    if requested is None and (
        *version_key(release.version),
        1,
    ) < installed_key(current):
        report["action"] = "newer-installed"
        return report
    if version_key(release.version) < version_key(FIRST_VERSION):
        report["action"] = "unsupported"
        report["refusals"].append(
            f"{release.version} has no post-install; follow the manual "
            "update instructions"
        )
        return report
    directory = ensure_run_dir(config.profile)
    try:
        _refuse_private_daemon(config, directory, runner)
        report["refusals"] = refusals(config, directory, runner=runner)
    except (OSError, RuntimeError, ValueError, ServiceError) as exc:
        report["refusals"] = [str(exc)]
    report["can_upgrade"] = not report["refusals"]
    return report


def _install_args(config: Config, wheel: Path) -> list[str]:
    extras = _extras(config)
    suffix = f"[{','.join(extras)}]" if extras else ""
    return [
        "install",
        "--no-input",
        "--disable-pip-version-check",
        "--upgrade-strategy",
        "only-if-needed",
        f"{wheel}{suffix}",
    ]


def _planned(config, wheel, *, runner) -> list[str]:
    """What pip would install; raise when it could not."""
    report = wheel.parent / "report.json"
    atomic_write(report, "")  # private whatever the umask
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
    # Its own session: closing the terminal or Ctrl-C must not interrupt
    # it while files are being replaced.
    result = _pip(
        [*_install_args(config, wheel), "--quiet"],
        runner=runner,
        start_new_session=True,
    )
    if result.returncode != 0:
        raise UpgradeError(
            "pip install failed: "
            + (result.stderr.strip() or f"exit {result.returncode}")
        )
    result = _pip(["check"], runner=runner)
    if result.returncode != 0 and not (result.stdout or "").strip():
        # Other packages' problems are listed on stdout; this is none.
        raise UpgradeError(
            "pip check failed: "
            + (result.stderr.strip() or f"exit {result.returncode}")
        )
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
    if result.returncode != 0:
        return f"unknown (exit {result.returncode})"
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


def _reset_failed(units, runner) -> None:
    """Forget a start limit reached while the locks were held.

    It fails for units that are not loaded, which need nothing.
    """
    for unit in units:
        # Best effort: it must not keep the units from being started.
        with contextlib.suppress(ServiceError):
            _daemon_systemctl(["reset-failed", unit], runner=runner)


def _profile_units(config, profiles) -> list[dict[str, str]]:
    """Unit names of this profile, then of the others."""
    return [
        unit_names(dataclasses.replace(config, profile=profile))
        for profile in (config.profile, *profiles)
    ]


def _active_triggers(units, runner) -> list[str]:
    return [
        names[kind]
        for names in units
        for kind in TRIGGERS
        if _daemon_state(names[kind], runner=runner) in _ACTIVE_STATES
    ]


def _stop(config, units, triggers, runner) -> None:
    """Stop the triggers, the idle sync clients and the daemon.

    Other profiles' daemons are not running (:func:`refusals`).
    """
    if triggers:
        _systemctl(["stop", *triggers], runner, timeout=_DAEMON_STOP_TIMEOUT)
    for names in units:
        client = names["sync_service"]
        if _daemon_state(client, runner=runner) in _ACTIVE_STATES:
            _systemctl(["stop", client], runner, timeout=_DAEMON_STOP_TIMEOUT)
    manage_daemon_service(config, "stop", runner=runner)


def _start_again(units, stopped, runner) -> None:
    """Start what :func:`_stop` stopped; report what cannot be."""
    for names in units:
        _reset_failed([names[kind] for kind in ("service", *TRIGGERS)], runner)
    if stopped:
        try:
            _systemctl(["start", *stopped], runner)
        except ServiceError as exc:
            error(f"could not start {', '.join(stopped)} again: {exc}")


def _active_daemon(names, runner) -> list[str]:
    service = names["service"]
    running = _daemon_state(service, runner=runner) in _ACTIVE_STATES
    return [service] if running else []


class _Signals:
    """Record termination signals instead of dying half way.

    Ignored signals (``nohup``) stay ignored. One that arrived and was
    not acted on with :meth:`raise_received` is reported when the
    context ends without an error: what it would have interrupted has
    finished, so the outcome stands.
    """

    def __init__(self):
        self.received = []
        self.previous = {}
        #: Set when the work failed without an exception.
        self.failed = False

    def defer(self):
        """Start recording, until the context ends."""
        for number in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
            if signal.getsignal(number) not in (signal.SIG_IGN, None):
                self.previous[number] = signal.signal(
                    number, lambda n, _: self.received.append(n)
                )

    def raise_received(self):
        """Raise ``UpgradeError`` once a signal has arrived."""
        if self.received:
            number = self.received[0]
            self.received.clear()
            raise UpgradeError(f"interrupted ({signal.Signals(number).name})")

    def __enter__(self):
        return self

    def __exit__(self, kind, *_):
        for number, handler in self.previous.items():
            signal.signal(number, handler)
        if kind is None and self.received:
            name = signal.Signals(self.received[0]).name
            info(
                f"interrupted ({name})"
                + ("" if self.failed else ", but finished")
            )


@contextlib.contextmanager
def _locks(config, directory: Path, others):
    """Keep daemons, syncs and access operations from starting."""
    timeout = config.sync["lock_timeout"]
    with contextlib.ExitStack() as stack:
        try:
            for path, limit in (
                (directory / "daemon.lock", DAEMON_LOCK_TIMEOUT),
                (directory / ACCESS_LOCK_FILE, timeout),
                (directory / "lock", timeout),
                *(
                    (ensure_run_dir(profile) / name, DAEMON_LOCK_TIMEOUT)
                    for profile in others
                    for name in ("daemon.lock", "lock")
                ),
            ):
                stack.enter_context(file_lock(path, limit))
        except LockTimeout:
            raise UpgradeError("kp-sync is busy; try again") from None
        yield


def _enabled(unit: str, runner) -> bool:
    """Whether a unit is enabled; a failing systemctl is an error."""
    result = _daemon_systemctl(["is-enabled", unit], runner=runner)
    state = result.stdout.strip()
    if result.returncode not in {0, 1, 3, 4} or not state:
        raise ServiceError(
            result.stderr.strip() or f"could not inspect {unit}"
        )
    return state in {"enabled", "enabled-runtime"}


def _profile_args(config) -> list[str]:
    """``--profile NAME`` for a configuration or a profile name."""
    profile = getattr(config, "profile", config)
    return ["--profile", profile] if profile else []


# Commands -------------------------------------------------------------


def upgrade(
    config: Config,
    version: str | None = None,
    *,
    check: bool = False,
    yes: bool = False,
    sha256: str | None = None,
    interactive: bool = False,
    home: Path | None = None,
    runner: Callable = subprocess.run,
    opener=None,
    ask: Callable[[str], str] = input,
    json_output: bool = False,
) -> int:
    """Install a release and run its ``post-install``.

    Args:
        config: Loaded profile configuration.
        version: ``X.Y.Z``, or None for the newest final release.
        check: Only report what would happen.
        yes: Do not ask for confirmation.
        sha256: Expected hash of the wheel, from another source.
        interactive: Whether a terminal can confirm.
        home: Home directory holding the units.
        runner: Runs external commands.
        opener: Opens URLs, as ``urllib.request.urlopen``.
        ask: Asks the confirmation.
        json_output: With ``check``, print one machine-readable report.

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
    if check and json_output:
        # The report carries this refusal too, so a window can show it.
        try:
            check_environment(profile=config.profile, runner=runner)
            environment = None
        except UpgradeError as exc:
            environment = str(exc)
        release = find_release(version, opener=opener)
        report = _check_report(
            config, release, kp_sync.__version__, version, runner=runner
        )
        if environment:
            report["refusals"].insert(0, environment)
            report["can_upgrade"] = False
        print(json.dumps(report, sort_keys=True), flush=True)
        return 1 if report["refusals"] else 0
    command = check_environment(profile=config.profile, runner=runner)
    release = find_release(version, opener=opener)
    current = kp_sync.__version__
    print(f"installed: {current}; PyPI: {release.version}", flush=True)
    if release.version == current:
        print(
            "nothing to install; if its post-install did not run: "
            f"'{_post_install_command(config, command)}'"
        )
        return 0
    if version is None and (
        *version_key(release.version),
        1,
    ) < installed_key(current):
        print("the installed version is newer")
        return 0
    if version_key(release.version) < version_key(FIRST_VERSION):
        raise UpgradeError(
            f"{release.version} has no post-install; follow 'Updating a "
            "machine from PyPI' in examples/README.md"
        )
    if check:
        _require_unused(config, runner)
        print("extras to keep: " + _extras_text(config))
        print("can be upgraded")
        return 0
    others = _other_profiles(config, default_install_paths(home).unit_dir)
    units = _profile_units(config, others)
    with _Signals() as signals:
        with _one_at_a_time() as lock:
            _require_unused(config, runner)
            stopped = _replace(
                config,
                release,
                command,
                others,
                units,
                signals,
                confirm=None if yes else (ask if interactive else _refuse_ask),
                sha256=sha256,
                runner=runner,
                opener=opener,
            )
            if stopped is None:
                print("nothing changed")
                return 1
            # Still held: post-install is given it.
            status = _hand_over(
                config, release, command, units, stopped, runner, lock
            )
            signals.failed = status != 0
            return status


def _refuse_ask(_prompt):
    raise UpgradeError("--yes is needed without a terminal")


def _require_unused(config, runner, *, stopped: bool = False) -> None:
    directory = ensure_run_dir(config.profile)
    if not stopped:
        _refuse_private_daemon(config, directory, runner)
    reasons = refusals(config, directory, stopped=stopped, runner=runner)
    if reasons:
        raise UpgradeError("not now:\n  " + "\n  ".join(reasons))


def _post_install_command(config, command) -> str:
    return shlex.join([command, *_profile_args(config), "post-install"])


def _replace(
    config,
    release,
    command,
    others,
    units,
    signals,
    *,
    confirm,
    sha256,
    runner,
    opener,
) -> list[str] | None:
    """Download, confirm, stop and install.

    Returns:
        The units that were stopped, or None if the user declined.
    """
    directory = ensure_run_dir(config.profile)
    with tempfile.TemporaryDirectory(
        prefix="upgrade.", dir=directory
    ) as temporary:
        wheel = download(
            release, Path(temporary), sha256=sha256, opener=opener
        )
        print(f"verified {release.filename}: SHA-256 {release.sha256}")
        print("extras to keep: " + _extras_text(config))
        print(
            "to install: " + ", ".join(_planned(config, wheel, runner=runner))
        )
        if confirm is not None:
            try:
                answer = confirm("Stop the daemon and install? [y/N] ")
            except EOFError:
                answer = ""
            if answer.strip().lower() != "y":
                return None
        # The download and the question took any time at all.
        _require_unused(config, runner)
        triggers = _active_triggers(units, runner)
        stopped = [*triggers, *_active_daemon(units[0], runner)]
        signals.defer()
        try:
            _stop(config, units, triggers, runner)
            with _locks(config, directory, others):
                _require_unused(config, runner, stopped=True)
                signals.raise_received()
                _install(config, wheel, release, command, runner=runner)
                signals.raise_received()
        except BaseException as exc:
            _start_again(units, stopped, runner)
            installed = _version(command, runner)
            print(f"installed now: {installed}")
            if installed == release.version:
                error(
                    "not complete; run "
                    f"'{_post_install_command(config, command)}'"
                )
            elif installed != kp_sync.__version__:
                # Neither release runs: post-install cannot either.
                repair = shlex.join(
                    [
                        sys.executable,
                        "-m",
                        "pip",
                        "install",
                        f"kp-sync=={kp_sync.__version__}",
                    ]
                )
                error(f"kp-sync does not run; repair it with '{repair}'")
            if isinstance(exc, (OSError, subprocess.SubprocessError)):
                raise UpgradeError(str(exc)) from exc
            raise
    return stopped


def _hand_over(config, release, command, units, stopped, runner, lock) -> int:
    """Run the new release's post-install and return its status.

    It is given this profile's triggers, whose order with the daemon
    matters, and the upgrade lock's descriptor; other profiles'
    triggers, and after a failure everything that was running, are
    started here.
    """
    own = set(units[0].values())
    argv = [command, *_profile_args(config), "post-install"]
    for kind in TRIGGERS:
        if units[0][kind] in stopped:
            argv += ["--start", units[0][kind]]
    argv += ["--upgrade-lock", str(lock)]
    try:
        print(f"installed {release.version}", flush=True)
        # Its own session, like pip: the terminal's signals do not
        # reach it; this process defers them until it ends.
        status = logged(runner)(
            argv, pass_fds=(lock,), start_new_session=True
        ).returncode
    except (OSError, subprocess.SubprocessError) as exc:
        error(f"cannot run post-install: {exc}")
        status = 1
    if status != 0:
        _start_again(units, stopped, runner)
        error(
            "post-install failed; run "
            f"'{_post_install_command(config, command)}' again"
        )
    else:
        rest = [name for name in stopped if name not in own]
        _start_again(units[1:], rest, runner)
    return status


def _own_desktop(config: Config, entry: Path) -> bool:
    """Whether an entry is this profile's launcher and in use.

    One the user disabled is theirs: rewriting would enable it again.
    """
    try:
        metadata = entry.lstat()
        if not stat.S_ISREG(metadata.st_mode):
            return False
        lines = entry.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return False
    settings = {line.replace(" ", "").casefold() for line in lines}
    if settings & {"hidden=true", "x-gnome-autostart-enabled=false"}:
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


def _refresh_desktop(config: Config, paths, command: str) -> None:
    """Rewrite each desktop entry that is this profile's own."""
    entries = render_desktop_entries(config, executable=command)
    for directory, name in (
        (paths.applications_dir, "org.keepassxc.KeePassXC.desktop"),
        (paths.autostart_dir, "kp-sync-keepassxc.desktop"),
    ):
        path = directory / name
        if not _own_desktop(config, path):
            continue
        try:
            print(f"refreshed {_safe_write(path, entries[name])}")
        except InstallError as exc:
            # Only a launcher: the units and the daemon matter more.
            error(f"not refreshed: {exc}")
    try:
        # The window's and the relays' entries (PLAN 38, 39).
        for path in refresh_executable(config, command, paths):
            print(f"refreshed {path}")
    except InstallError as exc:
        error(f"not refreshed: {exc}")


def _refresh_boundvault(config: Config, command: str, runner) -> None:
    """Register this profile's boundvault action as this release does.

    Only one that is registered already; a problem is no reason to stop
    an upgrade (``doctor`` reports it).
    """
    if not os.path.isabs(command):
        return
    tool = boundvault.Boundvault(runner)
    try:
        current = boundvault.own_action(tool.actions())
        if current is None or not drive_setup.selects_profile(
            current.get("arrived") or current.get("withdrawing"), config
        ):
            return
        update = boundvault.update(
            current,
            boundvault.registration(
                command, drive_setup._profile_args(config)
            ),
        )
        if update is not None:
            tool.register(boundvault.ACTION, update)
            print(f"registered boundvault's action {boundvault.ACTION} again")
    except boundvault.NotInstalled:
        return
    except boundvault.BoundvaultError as exc:
        info(f"WARNING: boundvault's action is not checked: {exc}")


def _other_profiles(config: Config, unit_dir: Path) -> list[str | None]:
    """Other profiles with installed daemon units (None: default)."""
    own = unit_names(config)["service"]
    found = []
    for path in sorted(unit_dir.glob("kp-sync*.service")):
        match = re.fullmatch(r"kp-sync(?:@([A-Za-z0-9_-]+))?", path.stem)
        if match and path.name != own:
            found.append(match.group(1))
    return found


def post_install(
    config: Config,
    *,
    start=(),
    upgrade_lock: int | None = None,
    home: Path | None = None,
    runner: Callable = subprocess.run,
    readiness=None,
) -> int:
    """Refresh the units and restart the daemon after an installation.

    Args:
        config: Loaded profile configuration.
        start: This profile's triggers to start besides the active and
            the enabled ones: those :func:`upgrade` stopped.
        upgrade_lock: The descriptor of the upgrade lock that
            :func:`upgrade` holds and passed down.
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
    names = unit_names(config)
    unknown = set(start) - {names[kind] for kind in TRIGGERS}
    if unknown:
        raise UpgradeError(f"not this profile's: {', '.join(sorted(unknown))}")
    command = check_environment(
        replace=False, profile=config.profile, runner=runner
    )
    with _one_at_a_time(upgrade_lock):
        print(f"kp-sync {kp_sync.__version__} ({command})")
        paths = default_install_paths(home)
        if not (paths.unit_dir / unit).exists():
            if start:
                _start_again([names], list(start), runner)
            print(
                "no units for this profile; activate it with "
                f"'{shlex.join([command, *_profile_args(config)])} service "
                "install daemon --desktop' and 'service enable daemon --now'"
            )
            return 0
        directory = ensure_run_dir(config.profile)
        _refuse_private_daemon(config, directory, runner)
        _require_unused_now(config, directory, runner)
        manage_daemon_service(config, "install", paths=paths, runner=runner)
        _refresh_desktop(config, paths, command)
        _refresh_boundvault(config, command, runner)
        started = _restart(config, names, start, runner, readiness)
        print(
            "daemon ready; triggers: " + (", ".join(started) or "none enabled")
        )
        for profile in _other_profiles(config, paths.unit_dir):
            name = profile or "(default)"
            print(f"profile {name} also has units: run post-install for it")
    return 0


def _require_unused_now(config, directory, runner, *, stopped=False):
    """Refuse on post-install's reasons (leases and applications).

    Args:
        stopped: The daemon is stopped and its locks are held by this
            process; read only the files.
    """
    try:
        reasons = use_refusals(
            config,
            read_status(config, directory, ask=not stopped),
            ignored=unfinished_sessions(directory),
            runner=runner,
        )
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
        raise UpgradeError(f"cannot read the status: {exc}") from exc
    if reasons:
        raise UpgradeError("not now:\n  " + "\n  ".join(reasons))


def _restart(config, names, start, runner, readiness) -> list[str]:
    """Restart the triggers and the daemon; return the triggers.

    In this order: the socket unit must own the control socket given to
    the daemon, and with everything stopped it takes its new settings;
    the timer is last, since starting it can synchronize at once.
    What started using the daemon since the first check refuses, once
    it is stopped, and everything is started again.
    """
    active = _active_triggers([names], runner)
    wanted = [
        names[kind]
        for kind in TRIGGERS
        if names[kind] in active
        or names[kind] in start
        or _enabled(names[kind], runner)
    ]
    timer = names["timer"]
    daemon = _active_daemon(names, runner)
    with _Signals() as signals:
        signals.defer()
        try:
            _stop(config, [names], active, runner)
            directory = ensure_run_dir(config.profile)
            with _locks(config, directory, []):
                _require_unused_now(config, directory, runner, stopped=True)
            _reset_failed(
                [names[kind] for kind in ("service", *TRIGGERS)], runner
            )
            first = [name for name in wanted if name != timer]
            if first:
                _systemctl(["start", *first], runner)
            manage_daemon_service(
                config, "start", runner=runner, readiness=readiness
            )
            if timer in wanted:
                _systemctl(["start", timer], runner)
        except BaseException:
            _start_again([names], [*wanted, *daemon], runner)
            raise
    return wanted


__all__ = [
    "Release",
    "UpgradeError",
    "check_environment",
    "download",
    "find_release",
    "post_install",
    "upgrade",
]
