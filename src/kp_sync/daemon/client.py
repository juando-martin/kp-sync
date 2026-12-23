# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Daemon socket client, connection-bound leases and event streams."""

import contextlib
import os
import select
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

from kp_sync.credentials import COPY_SLOT_RE, CredentialProvider
from kp_sync.daemon.protocol import (
    Connection,
    ENVIRONMENT,
    ProtocolError,
    peer_uid,
)
from kp_sync.paths import ensure_run_dir
from kp_sync.ui.factory import create_ui
from kp_sync import log
from kp_sync.log import logged


class ClientError(RuntimeError):
    """Base error for an incomplete daemon client request."""

    pass


class DaemonUnavailable(ClientError):
    """Raised when the daemon socket cannot be activated or reached."""

    pass


class ReleaseDaemon(ClientError):
    """A source checkout found the installed release's daemon serving
    its profile; it refuses rather than use or stop it."""


class DaemonRefused(ClientError):
    """The daemon answered the request with an error reply.

    Unlike other client errors, the daemon received the request and
    refused it, so it was not applied.
    """

    pass


#: Seconds between checks that a daemon is still there to answer.
WATCH_INTERVAL = 2.0

#: Request fields younger than ``debug``: a daemon refusing one of them
#: did not refuse ``debug``, so repeating without it would only blame
#: the wrong field and cost a connection; the caller falls back.
_NEWER_THAN_DEBUG = frozenset({"refresh", "drive_event", "reason"})


def daemon_gone(directory, service, *, runner=None):
    """Whether a daemon is there to answer: ``False`` when one holds its
    lock, ``True`` when none does and systemd has given up on its
    service or is restarting it after a failure, ``None`` otherwise
    (starting, or not known).

    Either source alone can mislead: a daemon in another PID namespace
    does not show in the lock table, and a private daemon has no unit.
    """
    from kp_sync.upgrade import lock_held

    runner = runner or logged(subprocess.run)
    try:
        if lock_held(Path(directory) / "daemon.lock"):
            return False
        result = runner(
            [
                "systemctl",
                "--user",
                "show",
                "--property=ActiveState",
                "--property=SubState",
                service,
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    state = dict(
        line.split("=", 1)
        for line in result.stdout.splitlines()
        if "=" in line
    )
    if state.get("ActiveState") in {"failed", "inactive"}:
        return True
    # Between the failures of a daemon that cannot start (systemd
    # restarts it every RestartSec): "activating", sub-state this.
    if state.get("SubState") == "auto-restart":
        return True
    return None


class Client:
    """Exchange protocol messages with one profile daemon.

    Activates on demand, checks peer credentials, and answers terminal
    questions on the waiting client.
    """

    def __init__(
        self,
        config,
        *,
        directory=None,
        starter=None,
        clock=time.monotonic,
        sleep=time.sleep,
        daemon_gone=None,
        watch_interval=WATCH_INTERVAL,
    ):
        """Create a client bound to the configured profile.

        Args:
            config: Loaded profile configuration.
            directory: Runtime directory holding ``control.sock``; by
                default the profile's directory under the process
                ``XDG_RUNTIME_DIR``.
            starter: Optional daemon activation callback.
            clock: Monotonic clock used for connection deadlines.
            sleep: Injectable delay while waiting for socket readiness.
            daemon_gone: ``()`` -> whether no daemon serves the socket
                (``_daemon_gone``), checked while a reply is awaited.
            watch_interval: Seconds between those checks.

        Notes:
            Ensures the profile's private runtime directory when
            ``directory`` is omitted.
        """
        self.config = config
        self.directory = (
            Path(directory)
            if directory is not None
            else ensure_run_dir(config.profile)
        )
        self.path = self.directory / "control.sock"
        self.starter = starter or self._start
        self.clock = clock
        self.sleep = sleep
        self.daemon_gone = daemon_gone or self._daemon_gone
        self.watch_interval = watch_interval
        self._release_checked = False

    def _service(self):
        return (
            f"kp-sync@{self.config.profile}.service"
            if self.config.profile
            else "kp-sync.service"
        )

    def _daemon_gone(self):
        return daemon_gone(self.directory, self._service())

    def _watch(self, connection, stop, gave_up):
        """Close ``connection`` once the daemon is found gone twice
        with no daemon holding its lock in between.

        systemd holds a connection to a socket-activated daemon that
        never starts without end (one restarted after each failure,
        say): the client would wait for ever. A daemon that starts
        takes its lock within a second, which starts the count again;
        one only starting (``None``) neither counts nor resets it.
        """
        misses = 0
        while not stop.wait(self.watch_interval):
            try:
                gone = self.daemon_gone()
            except Exception:
                gone = None
            if gone is False:
                misses = 0
            elif gone:
                misses += 1
            if misses >= 2:
                gave_up.set()
                try:
                    connection.socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                return

    @contextlib.contextmanager
    def watching(self, connection):
        """Close ``connection`` if no daemon is there to answer.

        Yields:
            An event set when that happened.
        """
        stop, gave_up = threading.Event(), threading.Event()
        threading.Thread(
            target=self._watch,
            args=(connection, stop, gave_up),
            name="kp-sync-client-watch",
            daemon=True,
        ).start()
        try:
            yield gave_up
        finally:
            stop.set()

    def not_started(self) -> ClientError:
        """The error for a connection ``watching`` closed."""
        return ClientError(
            "the daemon did not start; see journalctl "
            f"--user -u {self._service()}"
        )

    def _units(self) -> list[str]:
        """The installed release's systemd units for this profile."""
        name = (
            f"kp-sync@{self.config.profile}"
            if self.config.profile
            else "kp-sync"
        )
        return [f"{name}.socket", f"{name}.service"]

    def _refuse_release_daemon(self):
        """From a checkout, refuse when the installed release's units
        serve this profile: their daemon may not read what the
        checkout writes (a live check: a newer history schema), and
        stopping them could stop a production daemon."""
        from kp_sync.checkout import checkout_root

        if self._release_checked or checkout_root() is None:
            return
        units = self._units()
        try:
            result = logged(subprocess.run)(
                ["systemctl", "--user", "is-active", *units],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            self._release_checked = True  # no systemd: nothing to find
            return
        states = result.stdout.split()
        if any(state in {"active", "activating"} for state in states):
            raise ReleaseDaemon(
                "the installed release's daemon is serving this profile, "
                "and a source checkout does not use it; stop it with "
                f"'systemctl --user stop {' '.join(units)}' and try again"
            )
        self._release_checked = True

    def _start(self):
        from kp_sync.checkout import checkout_root
        from kp_sync.log import detail

        if checkout_root() is not None:
            # The unit runs the installed release, which may not read
            # what this checkout writes (a live check: a newer history
            # schema left a checkout window with an empty, failing
            # daemon). A checkout starts its own.
            detail("running from a source checkout: starting its daemon")
            self._start_private()
            return
        unit = (
            f"kp-sync@{self.config.profile}.socket"
            if self.config.profile
            else "kp-sync.socket"
        )
        try:
            result = logged(subprocess.run)(
                ["systemctl", "--user", "start", unit],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            detail(
                f"systemd activation unavailable: {type(exc).__name__}; "
                "starting private daemon"
            )
        else:
            if result.returncode == 0:
                return
            detail(
                "systemd socket activation unavailable; "
                "starting private daemon"
            )
        self._start_private()

    def _start_private(self):
        # -P: "-m" alone would import from the current directory first.
        argv = [sys.executable, "-P", "-m", "kp_sync"]
        if self.config.profile:
            argv += ["--profile", self.config.profile]
        elif self.config.source:
            argv += ["--config", str(self.config.source)]
        argv += ["daemon", "--foreground"]
        descriptor = os.open(
            self.directory / "log",
            os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(descriptor, "ab") as output:
            metadata = os.fstat(output.fileno())
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.getuid()
            ):
                raise ClientError(
                    "daemon log must be a regular user-owned file"
                )
            os.fchmod(output.fileno(), 0o600)
            logged(subprocess.Popen)(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=output,
                start_new_session=True,
                close_fds=True,
            )

    def connect(self, *, activate=True):
        """Connect to the daemon, optionally activating it when absent.

        Args:
            activate: Start the daemon when its socket is absent.

        Returns:
            An open versioned protocol connection.

        Raises:
            ClientError: If socket or peer identity is invalid.
            DaemonUnavailable: If activation is disabled or times out.
        """
        self._refuse_release_daemon()
        deadline = self.clock() + 10
        started = False
        while True:
            connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                metadata = self.path.lstat()
                if (
                    not stat.S_ISSOCK(metadata.st_mode)
                    or metadata.st_uid != os.getuid()
                    or metadata.st_mode & 0o077
                ):
                    raise ClientError(
                        "daemon socket must be private and user-owned"
                    )
                connection.connect(str(self.path))
                if peer_uid(connection) != os.getuid():
                    raise ClientError("daemon peer belongs to another user")
                return Connection(connection)
            except (FileNotFoundError, ConnectionRefusedError):
                connection.close()
                if not activate:
                    raise DaemonUnavailable("daemon is not running")
                if not started:
                    self.starter()
                    started = True
                if self.clock() >= deadline:
                    raise DaemonUnavailable("daemon did not become ready")
                self.sleep(0.05)
            except BaseException:
                connection.close()
                raise

    def request(
        self,
        command,
        *,
        wait=True,
        ui="none",
        activate=True,
        forward=None,
        **fields,
    ):
        """Send a request and return its result or accepted response.

        Args:
            command: Valid daemon command name.
            wait: Wait for completion rather than return on acceptance.
            ui: Requested interaction mode.
            activate: Activate the daemon if no socket is available.
            forward: Optional sink for the daemon's DEBUG messages.
            **fields: Command-specific protocol fields.

        Returns:
            The daemon result, or an accepted-action mapping.

        Raises:
            ClientError: If the daemon rejects or disconnects.
            :exc:`kp_sync.daemon.protocol.ProtocolError`:
                Malformed reply.
        """
        debugged = log.debug_enabled() and "debug" not in fields
        if debugged:
            fields = {**fields, "debug": True}
        # Two connection attempts, plus one repeat without "debug".
        for attempt in range(3):
            try:
                return self._request_once(
                    command,
                    wait=wait,
                    ui=ui,
                    activate=activate,
                    forward=forward,
                    **fields,
                )
            except ClientError as exc:
                # A daemon from before per-request debugging refuses
                # the field before doing anything: repeat without it.
                if not (
                    debugged
                    and str(exc) == "unknown request field"
                    and not _NEWER_THAN_DEBUG & fields.keys()
                ):
                    raise
                fields = {k: v for k, v in fields.items() if k != "debug"}
                debugged = False
                log.debug(
                    "this daemon predates per-request debugging, so its "
                    "work is not debugged; restart it on this release, or "
                    "run kp-sync daemon --debug (see kp-sync(1))"
                )
                continue
            except (EOFError, ConnectionResetError, BrokenPipeError) as exc:
                if (
                    attempt
                    or not activate
                    or command
                    not in {
                        "sync",
                        "status",
                        "resolve",
                        "attach",
                        "detach",
                    }
                ):
                    raise ClientError(
                        "daemon connection lost before the result was received"
                    ) from exc
                self.sleep(0.05)
        raise AssertionError("unreachable")

    def _request_once(
        self, command, *, wait, ui, activate, forward=None, **fields
    ):
        selected_ui = ui
        if ui == "auto":
            selected_ui = "tty" if wait and sys.stdin.isatty() else "auto"
        message = {
            "command": command,
            "wait": wait,
            "ui": selected_ui,
            "environment": {
                key: os.environ[key]
                for key in ENVIRONMENT
                if key in os.environ
            },
            **fields,
        }
        connection = self.connect(activate=activate)
        try:
            with self.watching(connection) as gave_up:
                connection.send(message)
                while True:
                    try:
                        reply = connection.receive()
                    except (EOFError, OSError):
                        if gave_up.is_set():
                            raise self.not_started() from None
                        raise
                    if reply.get("type") == "question":
                        if not wait or selected_ui != "tty":
                            raise ProtocolError(
                                "unexpected terminal UI request"
                            )
                        answer = self._answer(reply)
                        connection.send(
                            {
                                "type": "ui-reply",
                                "id": reply["id"],
                                "answer": answer,
                            }
                        )
                    elif reply.get("type") == "log":
                        line = reply.get("message")
                        if not fields.get("debug") or not isinstance(
                            line, str
                        ):
                            raise ProtocolError("unexpected daemon log line")
                        (forward or log.forwarded)(line)
                    elif reply.get("type") == "error":
                        raise DaemonRefused(
                            reply.get("message", "daemon request failed")
                        )
                    elif reply.get("type") in {"result", "accepted"}:
                        return reply.get("result", {"action": "accepted"})
                    else:
                        raise ProtocolError("unexpected daemon reply")
        finally:
            connection.close()

    def subscribe(self):
        """Open an event stream; never starts a daemon.

        Returns:
            A ``Subscription``; iterate it for events.

        Raises:
            DaemonUnavailable: If the daemon is not running.
            ClientError: If the daemon refuses (one that predates
                events answers "unknown daemon request").
        """
        return Subscription(self.connect(activate=False))

    def _answer(self, question):
        backend = create_ui("tty", timeout=self.config.ui["dialog_timeout"])
        method = question.get("method")
        args = question.get("args", [])
        if method == "password":
            if (
                not isinstance(args, list)
                or len(args) not in {1, 2}
                or not all(isinstance(item, str) for item in args)
                or (len(args) == 2 and not COPY_SLOT_RE.fullmatch(args[1]))
            ):
                raise ProtocolError("invalid password question")
            password = backend.password(args[0])
            if password is None:
                return None
            provider = CredentialProvider(self.config)
            # A copy's password goes to its slot, not the main key.
            if len(args) == 2:
                provider.cache_copy_password(args[1], password)
            else:
                provider.cache_password(password)
            return {"cached": True}
        if method not in {"confirm", "choose", "file_path", "review"}:
            raise ProtocolError("invalid terminal question")
        answer = getattr(backend, method)(*args)
        return (
            str(answer)
            if method == "file_path" and answer is not None
            else answer
        )


class Subscription:
    """The daemon's state-change events, one connection.

    Iterating yields event mappings (``event`` is ``sync``, ``leases``
    or ``decisions``; the first ones give the current state) and ends
    when the daemon stops or ``close`` is called, from any thread.
    """

    def __init__(self, connection):
        """Send the request and check that the daemon accepted it."""
        self.connection = connection
        try:
            connection.send({"command": "subscribe", "wait": True})
            reply = connection.receive()
            if reply.get("type") == "error":
                raise ClientError(reply.get("message", "subscribe refused"))
            if reply.get("type") != "accepted":
                raise ProtocolError("unexpected daemon reply")
        except BaseException:
            connection.close()
            raise

    def __iter__(self):
        try:
            while True:
                try:
                    reply = self.connection.receive()
                except (EOFError, OSError):
                    # Closed by close(), or the daemon stopped.
                    return
                if reply.get("type") == "error":
                    raise ClientError(
                        reply.get("message", "event stream failed")
                    )
                if reply.get("type") != "event" or not isinstance(
                    reply.get("event"), str
                ):
                    raise ProtocolError("unexpected daemon reply")
                yield reply
        finally:
            self.close()
            self.connection.close()

    def close(self):
        """End the stream; a blocked iteration returns."""
        try:
            self.connection.socket.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()
        self.connection.close()


class LeaseConnection:
    """Hold a connection-bound lease across daemon restarts.

    Closing this object closes its socket and releases the daemon lease.
    """

    def __init__(self, client, name, kind="session"):
        """Create a connection lease handle.

        Args:
            client: ``Client`` used to connect to the daemon.
            name: Stable name for this lease.
            kind: Connection lease kind: ``client`` or ``session``.

        Raises:
            ValueError: If ``kind`` is not connection-bound.
        """
        if kind not in {"client", "session"}:
            raise ValueError("connection lease must be a client or session")
        self.client = client
        self.name = name
        self.kind = kind
        self.connection = None

    def renew(self):
        """Take or reestablish the lease on a live daemon connection.

        Returns:
            The daemon's lease result.

        Raises:
            ClientError: If the lease is refused or reconnect fails.
        """
        for attempt in range(2):
            try:
                return self._take()
            except (EOFError, ConnectionResetError, BrokenPipeError) as exc:
                if attempt:
                    raise ClientError(
                        "daemon lease could not be reestablished"
                    ) from exc
        raise AssertionError("unreachable")

    def _take(self):
        """Ask for the lease; without it, keep no connection."""
        gave_up = None
        try:
            if self.connection is None:
                self.connection = self.client.connect()
            with self.client.watching(self.connection) as gave_up:
                self.connection.send(
                    {
                        "command": "lease",
                        "name": self.name,
                        "kind": self.kind,
                        "wait": True,
                        "ui": "none",
                    }
                )
                reply = self.connection.receive()
            if reply.get("type") != "result":
                raise ClientError(
                    reply.get("message", "lease request refused")
                )
            return reply["result"]
        except BaseException as exc:
            self.close()
            if (
                isinstance(exc, (EOFError, OSError))
                and gave_up is not None
                and gave_up.is_set()
            ):
                raise self.client.not_started() from None
            raise

    def alive(self):
        """Return whether the socket appears connected to the daemon."""
        if self.connection is None:
            return False
        try:
            sock = self.connection.socket
            readable, _, _ = select.select([sock], [], [], 0)
            return not (readable and sock.recv(1, socket.MSG_PEEK) == b"")
        except (OSError, ValueError):
            return False

    def ensure(self):
        """Retake the lease after a disconnect or daemon restart."""
        if self.alive():
            return None
        self.close()
        return self.renew()

    def close(self):
        """Close the socket and forget the current connection."""
        if self.connection is not None:
            self.connection.close()
            self.connection = None
