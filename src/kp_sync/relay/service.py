# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""``kp-sync relay-serve NAME``: one relay, in the foreground.

Order: the profile's relay lock, checks, the wait for a key file that
comes with a drive, completion of a save cut between DELETE and MOVE,
BEGIN, the laptop server, the ssh channel;
on a stop signal, finish saves in progress, ``bye``, END ("Laptop
server" in the relay chapter).
"""

import fcntl
import os
import signal
import ssl
import subprocess
import threading
import time
from pathlib import Path

from kp_sync import drive_key, log
from kp_sync.access_ops import (
    CLEANUP_PENDING,
    COPIES_NOT_REACHED,
    AccessOperationError,
    access_paths,
    clear_abandoned,
    in_transit,
)
from kp_sync.daemon.client import ClientError, DaemonRefused
from kp_sync.daemon.protocol import ProtocolError
from kp_sync.paths import ensure_private_directory
from kp_sync.relay import daemon_ops, refusals, users, waiting
from kp_sync.relay.channel import Channel
from kp_sync.relay.http import RelayServer, RelayState
from kp_sync.relay.settings import (
    MAX_KEY_FILE,
    KeyPassphrase,
    server_context,
)

SAVE_WAIT = 60
POLL = 5
#: Seconds BEGIN is retried while the previous relay's cleanup finishes.
BEGIN_WAIT = 60
BEGIN_RETRY = 2
#: The same while a key drive's other files may still be coming.
ARRIVAL_RETRY = 5
#: Seconds between looks for a key file that comes with a drive, and
#: until its absence is notified: at login it often takes a while.
KEY_POLL = 2
KEY_NOTICE = 60
RECOVERY_USER = "relay-recovery"
_DAEMON_ERRORS = (AccessOperationError, ClientError, ProtocolError)


class RelayError(RuntimeError):
    """The relay cannot start."""


def ssl_context(settings):
    """The server TLS context (TLS 1.2 or newer) from the settings."""
    try:
        context = server_context(settings["tls_cert"], settings["tls_key"])
    except (OSError, KeyPassphrase) as exc:
        raise RelayError(
            f"cannot load the TLS certificate {settings['tls_cert']} and "
            f"key {settings['tls_key']}: {exc}"
        ) from exc
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


def read_key_file(config, run_dir=None):
    """The key file's bytes, or None when the profile has none.

    With ``run_dir``, an absent one is explained by the drives there.
    """
    if config.key_file is None:
        return None
    try:
        if config.key_file.stat().st_size > MAX_KEY_FILE:
            raise RelayError(
                f"key file {config.key_file} is larger than 512 KiB"
            )
        return config.key_file.read_bytes()
    except OSError as exc:
        if drive_key.is_away(config.key_file):
            raise RelayError(
                str(drive_key.KeyFileAway(config.key_file))
                if run_dir is None
                else drive_key.explain(config.key_file, run_dir)
            ) from exc
        raise RelayError(f"cannot read key file: {exc}") from exc


def _take_lock(run_dir):
    fd = os.open(run_dir / "relay.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise RelayError("another relay of this profile is running") from None
    return fd


def _check_access_owner(config, units):
    # kp-access's glue is removed and upgrades refuse while its owner
    # runs, but an installation by other means could leave one running
    # (an older release's unit): both would share the access lifecycle.
    from kp_sync.services import ServiceError, own_units, unit_glob

    try:
        active = own_units(
            config, "access-owner", units(unit_glob(config, "access-owner"))
        )
    except ServiceError as exc:
        log.info(f"cannot check for kp-access owner units: {exc}")
        return
    if active:
        raise RelayError(
            "a kp-access owner of this profile is running "
            f"({', '.join(active)}); stop it first (systemctl --user "
            "stop UNIT): both would share the one access lifecycle"
        )


def recover_interrupted_save(config, client, name="relay"):
    """Complete a save cut between DELETE and MOVE before BEGIN.

    A staged database missing beside one temporary sibling is that
    save's upload: MOVE it onto the database, since BEGIN would refill
    the database from the hub and hide it.

    Raises:
        RelayError: The upload cannot be moved (nothing was changed).
    """
    staging, database, virtual = access_paths(config, client.directory)
    if database.exists() or database.is_symlink():
        return False
    uploads = sorted(
        path
        for path in staging.iterdir()
        if path.name.startswith(database.name + ".")
    )
    if not uploads:
        return False
    if len(uploads) > 1:
        raise RelayError(
            "the staged database is missing beside several unfinished "
            f"uploads ({', '.join(p.name for p in uploads)} in {staging}); "
            "recover the right one with kp-sync restore --merge --file "
            "PATH, then remove them"
        )
    source = f"{virtual.rsplit('/', 1)[0]}/{uploads[0].name}"
    try:
        daemon_ops.perform(
            config,
            client,
            operation="MOVE",
            file_path=source,
            destination=virtual,
            identified_user=RECOVERY_USER,
        )
    except _DAEMON_ERRORS as exc:
        raise RelayError(
            f"cannot complete an interrupted save ({exc}); its upload "
            f"{uploads[0]} was kept; recover it with kp-sync restore "
            f"--merge --file {uploads[0]}, then remove the file"
        ) from exc
    log.info(f"relay {name}: completed an interrupted save at start")
    return True


def _unfinished(state, staging, run_dir):
    """What a stop waits for: a request or a save in progress."""
    if state.in_progress or state.saves.pending is not None:
        return True
    database = state.database.rsplit("/", 1)[-1]
    for path in staging.iterdir():
        if path.name.startswith(".kp-sync-upload-") or path.name.startswith(
            database + "."
        ):
            return True
    try:
        return in_transit(run_dir, now=time.time())
    except AccessOperationError:
        return False


def _desktop_notice(config):
    """A desktop notification, never a dialog the relay waits on.

    The notice comes from the relay's main loop, which must go on
    completing saves and must stop promptly.
    """

    def notice(text):
        from kp_sync.daemon.apps import NotificationError, notify_user

        if config.ui["mode"] == "none" or not config.ui["notify"]:
            return
        try:
            notify_user(text)
        except (ValueError, NotificationError) as exc:
            log.error(f"cannot show a desktop notice: {exc}")

    return notice


def _confirm(config, settings):
    def confirm(text):
        if not (
            os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
        ):
            return None
        from kp_sync.ui.factory import create_ui

        return create_ui(
            "gui", timeout=settings["approve_timeout"], gui=config.ui["gui"]
        ).confirm(text)

    return confirm


def run_relay(
    config,
    name,
    *,
    client=None,
    stop=None,
    install_signals=True,
    units=None,
    confirm=None,
    notice=None,
    channel_options=None,
    save_wait=SAVE_WAIT,
    poll=POLL,
    begin_wait=BEGIN_WAIT,
):
    """Run relay ``name`` until a stop signal; return its status."""
    settings = config.relays.get(name)
    if settings is None:
        log.error(f"no configured relay named {name!r}")
        return 1
    if client is None:
        from kp_sync.daemon.client import Client

        client = Client(config)
    if units is None:
        from kp_sync.services import active_units

        units = active_units
    stop = stop or threading.Event()
    run_dir = Path(client.directory)
    try:
        lock = _take_lock(run_dir)
    except RelayError as exc:
        log.error(f"relay {name}: {exc}")
        return 1
    try:
        return _run_locked(
            config,
            name,
            settings,
            client,
            stop,
            install_signals,
            units,
            confirm or _confirm(config, settings),
            notice or _desktop_notice(config),
            channel_options or {},
            save_wait,
            poll,
            begin_wait,
        )
    finally:
        os.close(lock)


class _KeyWait:
    """Waits for a key file that comes with a key drive.

    Meanwhile the relay holds no lease and asks the daemon nothing, so
    ejecting a drive and the daemon's idle exit are as without it.
    """

    def __init__(self, config, name, run_dir, stop, notice):
        self.config = config
        self.name = name
        self.run_dir = run_dir
        self.stop = stop
        self.notice = notice
        self.notice_at = None

    def read(self):
        """The key file's bytes once it is there.

        ``None`` without a key file, or when the relay is stopped.

        Raises:
            RelayError: It is there and cannot be used.
        """
        waited = False
        while not self.stop.is_set():
            if not drive_key.is_away(self.config.key_file):
                try:
                    key = read_key_file(self.config, self.run_dir)
                except RelayError:
                    # The drive may have left while it was read.
                    if not drive_key.is_away(self.config.key_file):
                        raise
                else:
                    if waited:
                        log.info(f"relay {self.name}: the key file is there")
                    return key
            if not waited:
                waited = True
                log.info(
                    f"relay {self.name}: waiting: "
                    f"{drive_key.KeyFileAway(self.config.key_file)}"
                )
            self._notify()
            self.stop.wait(KEY_POLL)
        return None

    def _notify(self):
        """Say once that it waits, if that takes long."""
        if self.notice_at is None:
            self.notice_at = time.monotonic() + KEY_NOTICE
        if time.monotonic() < self.notice_at:
            return
        self.notice_at = float("inf")
        reason = drive_key.explain(self.config.key_file, self.run_dir)
        self.notice(f"The relay {self.name} waits: {reason}")


def _begin(config, client, name, stop, wait):
    """Send BEGIN, retrying what clears by itself.

    A relay started right after another stopped can find the daemon
    still retiring the previous access lifecycle; that clears within
    seconds, so BEGIN is retried for up to ``wait`` seconds. So is one
    refused for unreached copies when the key file comes with a drive:
    the cloud credentials on that drive may arrive after it.
    """
    deadline = time.monotonic() + wait
    logged = False
    while True:
        try:
            return daemon_ops.perform(config, client, operation="BEGIN")
        except DaemonRefused as exc:
            cleanup = CLEANUP_PENDING in str(exc)
            arriving = (
                COPIES_NOT_REACHED in str(exc)
                and drive_key.comes_with_drive(config.key_file)
                and not drive_key.is_away(config.key_file)
            )
            if (
                not (cleanup or arriving)
                or time.monotonic() >= deadline
                or stop.is_set()
            ):
                raise
            if not logged:
                log.info(
                    f"relay {name}: waiting for the previous relay's "
                    "cleanup to finish"
                    if cleanup
                    else f"relay {name}: {exc}; trying again for a while"
                )
                logged = True
            reason = CLEANUP_PENDING if cleanup else COPIES_NOT_REACHED
        if stop.wait(BEGIN_RETRY if cleanup else ARRIVAL_RETRY):
            raise DaemonRefused(f"{reason}; the relay was stopped")


def _run_locked(
    config,
    name,
    settings,
    client,
    stop,
    install_signals,
    units,
    confirm,
    notice,
    channel_options,
    save_wait,
    poll,
    begin_wait,
):
    run_dir = Path(client.directory)
    if install_signals:
        for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(number, lambda *_: stop.set())
    socket_path = waiting.socket_path(run_dir)
    try:
        # A killed relay's: until there is a new one, this one waits.
        ensure_private_directory(socket_path.parent)
        socket_path.unlink(missing_ok=True)
        _check_access_owner(config, units)
        context = ssl_context(settings) if settings["https_port"] else None
        users_file = settings["users_file"] if settings["https_port"] else None
        if users_file is not None and os.path.lexists(users_file):
            users.load(users_file)
        staging, _, _ = access_paths(config, run_dir)
        key_wait = _KeyWait(config, name, run_dir, stop, notice)
        while True:
            key = key_wait.read()
            if stop.is_set():
                log.info(f"relay {name}: stopped before it began")
                return 0
            abandoned = clear_abandoned(config, run_dir)
            if abandoned:
                log.info(
                    f"relay {name}: cleared {len(abandoned)} request(s) cut "
                    "short when the relay or the daemon was killed; complete "
                    "databases are in the backups"
                )
            recover_interrupted_save(config, client, name)
            try:
                _begin(config, client, name, stop, begin_wait)
                break
            except _DAEMON_ERRORS as exc:
                if not drive_key.is_away(config.key_file):
                    log.error(f"relay {name}: BEGIN failed: {exc}")
                    return 1
                log.info(
                    f"relay {name}: the key drive left before the relay "
                    f"began ({exc})"
                )
    except (
        RelayError,
        users.UsersError,
        AccessOperationError,
        OSError,
    ) as exc:
        log.error(f"relay {name}: {exc}")
        return 1
    status = 0
    server = None
    try:
        if os.path.lexists(socket_path):
            socket_path.unlink()
        state = RelayState(
            config,
            name,
            settings,
            client,
            ssl_context=context,
            users_file=users_file,
            confirm=confirm,
            notice=notice,
        )
        server = RelayServer(socket_path, state)
        os.chmod(socket_path, 0o600)
        threading.Thread(
            target=server.serve_forever, args=(0.2,), daemon=True
        ).start()
        channel = Channel(
            name,
            settings,
            socket_path,
            key=key,
            on_ports=state.set_ports,
            on_refused=lambda peer: refusals.record(run_dir, name, peer),
            on_unreachable=notice,
            **channel_options,
        )
        if key is not None:
            state.deliver_key = channel.deliver_key
        result = {}

        def connect():
            try:
                result["status"] = channel.run()
            except Exception as exc:
                # Never a relay left running without its channel.
                log.error(
                    f"relay {name}: the ssh channel failed: "
                    f"{exc.__class__.__name__}: {exc}"
                )
                result["status"] = 1
            if result["status"]:
                stop.set()

        connection = threading.Thread(target=connect, daemon=True)
        connection.start()
        while not stop.wait(poll):
            state.complete_interrupted_save()
        log.info(f"relay {name}: stopping")
        state.stopping = True
        channel.stop_reconnecting()
        deadline = time.monotonic() + save_wait
        while time.monotonic() < deadline:
            state.complete_interrupted_save(force=True)
            if not _unfinished(state, staging, run_dir):
                break
            time.sleep(0.2)
        else:
            log.error(
                f"relay {name}: a save is still unfinished; END keeps its "
                "files in the staging directory"
            )
        channel.close()
        connection.join(30)
        status = result.get("status", 0)
    except OSError as exc:
        log.error(f"relay {name}: {exc}")
        status = 1
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        try:
            daemon_ops.perform(config, client, operation="END")
        except _DAEMON_ERRORS as exc:
            log.error(f"relay {name}: END failed: {exc}")
        try:
            socket_path.unlink()
        except OSError:
            pass
    log.info(f"relay {name}: stopped")
    return status
