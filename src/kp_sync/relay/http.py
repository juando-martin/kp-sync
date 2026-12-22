# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The relay's laptop HTTP server on a unix socket.

Each connection arrives through the ssh forward from the relay program,
starting with a PROXY v1 line; the server then speaks TLS (HTTPS port)
or plain HTTP, checks credentials or asks for approval, and serves the
staged database through the daemon's access operations. Rules: "HTTP
server" and "Approval and credentials" in the relay chapter.
"""

import ipaddress
import posixpath
import socketserver
import threading
import time
from http.server import BaseHTTPRequestHandler
from urllib.parse import unquote, urlsplit

from kp_sync import log
from kp_sync.access_ops import ACCESS_TTL_SECONDS, AccessOperationError
from kp_sync.daemon.client import ClientError, DaemonRefused
from kp_sync.daemon.protocol import ProtocolError
from kp_sync.relay import auth, daemon_ops, users

PROXY_MAX = 107
PROXY_TIMEOUT = 5
TLS_TIMEOUT = 10
READ_TIMEOUT = 30
ERROR_INTERVAL = 60.0
REALM = 'Basic realm="kp-sync"'


def _shown(name):
    """A client's user name as logged: never control characters."""
    return name if users.valid_name(name) else "(an invalid name)"


class ProxyError(Exception):
    """The connection did not start with a valid PROXY v1 line."""


def read_proxy_line(sock):
    """Read the PROXY line byte by byte (no read-ahead)."""
    data = b""
    while not data.endswith(b"\r\n"):
        if len(data) >= PROXY_MAX:
            raise ProxyError("PROXY line too long")
        chunk = sock.recv(1)
        if not chunk:
            raise ProxyError("connection closed before the PROXY line")
        data += chunk
    return data


def _port(text):
    if not text.isdigit() or str(int(text)) != text or int(text) > 65535:
        raise ProxyError("invalid PROXY port")
    return int(text)


def parse_proxy(line, ports):
    """Return ``(peer, source port, destination port)`` of a PROXY line.

    Args:
        line: The bytes read, ending in CRLF.
        ports: The ports the relay program reported in ``listening``.

    Raises:
        ProxyError: The line is malformed or names another port.
    """
    try:
        text = line.decode("ascii")
    except UnicodeDecodeError:
        raise ProxyError("PROXY line is not ASCII") from None
    parts = text[:-2].split(" ")
    if len(parts) != 6 or parts[0] != "PROXY":
        raise ProxyError("malformed PROXY line")
    version = {"TCP4": 4, "TCP6": 6}.get(parts[1])
    if version is None:
        raise ProxyError("unsupported PROXY family")
    try:
        source = ipaddress.ip_address(parts[2])
        target = ipaddress.ip_address(parts[3])
    except ValueError:
        raise ProxyError("invalid PROXY address") from None
    if source.version != version or target.version != version:
        raise ProxyError("PROXY address of another family")
    source_port, target_port = _port(parts[4]), _port(parts[5])
    if target_port not in ports:
        raise ProxyError("PROXY line names a port not listened on")
    return str(source), source_port, target_port


def virtual_path(value):
    """Return a request target's path, decoded and normalized.

    Raises:
        ValueError: The path is not absolute or holds a NUL.
    """
    path = unquote(urlsplit(value).path)
    if not path.startswith("/") or "\0" in path:
        raise ValueError("invalid path")
    return posixpath.normpath("/" + path.lstrip("/"))


class SaveWatch:
    """Notice a KeePass save cut between DELETE and MOVE.

    KeePass saves with PUT of a temporary name, DELETE of the database
    and MOVE of the temporary name onto it. When the MOVE does not come
    within ``window`` seconds, the relay completes it ("A save
    interrupted between DELETE and MOVE" in the relay chapter).
    """

    def __init__(self, database, clock=time.monotonic, window=None):
        self.database = database
        self.clock = clock
        self.window = ACCESS_TTL_SECONDS if window is None else window
        self.lock = threading.Lock()
        self.uploads = {}  # user -> temporary path last PUT
        self.pending = None  # (user, temporary path or "", time)

    def done(self, operation, path, destination, user):
        """Record a completed operation."""
        with self.lock:
            if operation == "PUT" and path != self.database:
                self.uploads[user] = path
            elif operation == "PUT":
                self.pending = None  # saved directly: no MOVE to come
            elif operation == "DELETE" and path == self.database:
                self.pending = (user, self.uploads.get(user, ""), self.clock())
            elif operation == "MOVE" and destination == self.database:
                self.pending = None
                if self.uploads.get(user) == path:
                    del self.uploads[user]

    def due(self, force=False, *, take=True):
        """The ``(user, temporary path)`` to complete now, or None.

        Unless ``take`` is false, it is due only this once.
        """
        with self.lock:
            if self.pending is None:
                return None
            user, path, when = self.pending
            if not force and self.clock() - when < self.window:
                return None
            if take:
                self.pending = None
            return user, path


class RelayState:
    """What the handlers of one relay share."""

    def __init__(
        self,
        config,
        name,
        settings,
        client,
        *,
        ssl_context=None,
        users_file=None,
        confirm=None,
        deliver_key=None,
        notice=None,
        clock=time.monotonic,
    ):
        """Set up a relay's request handling.

        Args:
            config: The profile's configuration.
            name: The relay's name, for dialogs and logs.
            settings: Its ``[relays.NAME]`` values.
            client: A daemon ``Client``.
            ssl_context: The server TLS context for the HTTPS port.
            users_file: Path of the users file (HTTPS only).
            confirm: ``confirm(text) -> bool | None``, the dialog.
            deliver_key: ``deliver_key() -> bool``; None without a key
                file.
            notice: ``notice(text)``, a desktop notice, or None.
            clock: Monotonic clock.
        """
        self.config = config
        self.name = name
        self.settings = settings
        self.client = client
        self.ssl_context = ssl_context
        self.users_file = users_file
        self.confirm = confirm
        self.deliver_key = deliver_key
        self.notice = notice
        self.clock = clock
        self.limits = auth.Limits(clock)
        self.database = virtual_path(config.access["db_path"])
        self.directory = posixpath.dirname(self.database)
        self.saves = SaveWatch(self.database, clock)
        self.ports = {}  # port -> "https" or "http"
        self.stopping = False
        self.operation_lock = threading.Lock()
        # One password check at a time: guesses sent together would all
        # pass the limits before the first one failed.
        self.check_lock = threading.Lock()
        self.count_lock = threading.Lock()
        self.in_progress = 0
        self.last_error = {}

    def set_ports(self, ports):
        """Set the ports the relay program reported (HTTPS first)."""
        kinds = []
        if self.settings.get("https_port"):
            kinds.append("https")
        if self.settings.get("http_port"):
            kinds.append("http")
        self.ports = dict(zip(ports, kinds))

    def error_once(self, key, message):
        """Log ``message`` at most once a minute per ``key``."""
        now = self.clock()
        with self.count_lock:
            last = self.last_error.get(key)
            if last is not None and now - last < ERROR_INTERVAL:
                return
            self.last_error[key] = now
        log.error(f"relay {self.name}: {message}")

    def check_credentials(self, peer, header):
        """Return the user name for valid credentials, else None."""
        credentials = auth.parse_basic(header)
        try:
            known = users.load(self.users_file) if self.users_file else {}
        except users.UsersError as exc:
            self.error_once("users", str(exc))
            known = {}
        if credentials and users.verify(known, *credentials):
            self.limits.success(peer)
            return credentials[0]
        self.limits.failure(peer)
        log.info(
            f"relay {self.name}: invalid credentials from {peer}"
            + (f" for user {_shown(credentials[0])}" if credentials else "")
        )
        return None

    def perform(self, operation, **fields):
        """Send one access operation (with the operation lock held)."""
        return daemon_ops.perform(
            self.config, self.client, operation=operation, **fields
        )

    def complete_interrupted_save(self, force=False):
        """Send the MOVE of a save cut between DELETE and MOVE, if due.

        Returns:
            None when nothing was due, else whether the MOVE succeeded.
        """
        if self.saves.due(force, take=False) is None:
            return None
        with self.operation_lock:
            # Asked again: the client's own MOVE may have been running.
            due = self.saves.due(force)
            if due is None:
                return None
            user, path = due
            if not path:
                log.error(
                    f"relay {self.name}: a save by {user} deleted the "
                    "database without an upload to move onto it; see "
                    "kp-sync status"
                )
                return False
            try:
                self.perform(
                    "MOVE",
                    file_path=path,
                    destination=self.database,
                    identified_user=user,
                    peer_address="",
                )
            except (
                AccessOperationError,
                ClientError,
                ProtocolError,
                OSError,
            ) as exc:
                log.error(
                    f"relay {self.name}: cannot complete an interrupted "
                    f"save ({exc}); its upload stays in the staging "
                    "directory; recover it with kp-sync restore --merge "
                    "--file PATH"
                )
                return False
        log.info(f"relay {self.name}: completed an interrupted save")
        if self.notice is not None:
            self.notice(
                f"kp-sync relay {self.name} completed a save that "
                "Windows KeePass left unfinished."
            )
        return True


class RelayServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """A threading HTTP server on the relay's unix socket."""

    daemon_threads = True
    # The relay program forwards up to 16 connections at once; one that
    # finds the queue full is refused.
    request_queue_size = 32

    def __init__(self, path, state):
        self.state = state
        super().__init__(str(path), Handler)

    def handle_error(self, request, client_address):
        import sys

        exc = sys.exc_info()[1]
        if isinstance(exc, ProxyError):
            self.state.error_once("proxy", f"refused a connection: {exc}")
        elif isinstance(exc, (OSError, TimeoutError)):
            log.debug(f"relay {self.state.name}: connection failed: {exc}")
        else:
            log.error(
                f"relay {self.state.name}: request failed: "
                f"{exc.__class__.__name__}: {exc}"
            )


class Handler(BaseHTTPRequestHandler):
    """One connection: PROXY line, optional TLS, one HTTP request."""

    protocol_version = "HTTP/1.0"
    server_version = "kp-sync"
    sys_version = ""
    timeout = READ_TIMEOUT

    def setup(self):
        state = self.server.state
        sock = self.request
        sock.settimeout(PROXY_TIMEOUT)
        line = read_proxy_line(sock)
        self.peer, source_port, port = parse_proxy(line, state.ports)
        self.scheme = state.ports[port]
        if self.scheme == "https":
            sock.settimeout(TLS_TIMEOUT)
            self.request = state.ssl_context.wrap_socket(
                sock, server_side=True
            )
        super().setup()
        self.client_address = (self.peer, source_port)

    def finish(self):
        """Flush the response and close the TLS layer as well."""
        try:
            super().finish()
        finally:
            if self.scheme == "https":
                self.request.close()

    def handle(self):
        state = self.server.state
        with state.count_lock:
            state.in_progress += 1
        try:
            super().handle()
        finally:
            with state.count_lock:
                state.in_progress -= 1

    # responses

    def log_message(self, format, *args):
        """Silence the base class access log; the relay logs its own."""

    def reply(self, code, body=b"", content_type=None, headers=()):
        if isinstance(body, str):
            body = (body + "\n").encode("utf-8")
            content_type = content_type or "text/plain; charset=utf-8"
        self.send_response(code)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        if body:
            self.wfile.write(body)
        self.close_connection = True

    def send_error(self, code, message=None, explain=None):
        """Reply to a request the base class rejects, in plain text."""
        self.reply(code, message or self.responses.get(code, ("",))[0])

    def refuse(self, code, reason):
        log.info(
            f"relay {self.server.state.name}: {self.command} from "
            f"{self.peer}: {code} {reason}"
        )
        self.reply(code, reason)

    # helpers

    def target(self, value):
        try:
            return virtual_path(value)
        except ValueError:
            return None

    def too_many(self):
        wait = self.server.state.limits.blocked(self.peer)
        if wait:
            self.refuse_blocked(wait)
            return True
        return False

    def refuse_blocked(self, wait):
        self.refuse(429, f"too many failed logins; retry in {wait} s")

    def credentials(self, header):
        """The user of valid credentials, or None after replying."""
        state = self.server.state
        user = None
        with state.check_lock:
            wait = state.limits.blocked(self.peer)
            if not wait:
                user = state.check_credentials(self.peer, header)
        if wait:
            self.refuse_blocked(wait)
        elif user is None:
            self.refuse(403, "invalid credentials")
        return user

    def operation(self, name, **fields):
        """Run a daemon operation; return ``(ok, result)``."""
        state = self.server.state
        try:
            return True, state.perform(name, peer_address=self.peer, **fields)
        except (AccessOperationError, DaemonRefused) as exc:
            self.refuse(403, str(exc))
        except (ClientError, ProtocolError) as exc:
            self.refuse(502, f"daemon request failed: {exc}")
        except OSError as exc:
            # Staging an upload (its lock, a full runtime directory):
            # an ERROR, or a failed save would leave no trace.
            log.error(
                f"relay {state.name}: {name} from {self.peer} failed: "
                f"{exc.__class__.__name__}: {exc}"
            )
            self.reply(503, "the laptop could not store the request")
        return False, None

    # GET

    def do_GET(self):
        state = self.server.state
        settings = state.settings
        if state.stopping:
            return self.refuse(503, "relay is stopping")
        path = self.target(self.path)
        if path != state.database:
            return self.refuse(404, "not found")
        header = self.headers.get("Authorization")
        if self.scheme == "http" and header is not None:
            log.error(
                f"relay {state.name}: credentials sent over HTTP from "
                f"{self.peer} (user {_shown(auth.user_name(header))}); "
                "they crossed the network in clear: change that password"
            )
            return self.refuse(
                403, "credentials are not accepted over HTTP; use HTTPS"
            )
        if header is not None:
            # Wrong credentials never fall through to the dialog: the
            # open would succeed and only the save fail.
            user = self.credentials(header)
            if user is None:
                return None
            with state.operation_lock:
                data = self.approved_database(user)
            return self.send_database(data, user)
        if self.too_many():
            return None
        if (
            self.scheme == "https"
            and settings.get("challenge_basic_auth")
            and not state.limits.approved_within(
                self.peer, settings.get("reapprove_window", 0)
            )
            and state.limits.challenge(
                self.peer, path, settings.get("challenge_window", 10)
            )
        ):
            log.info(
                f"relay {state.name}: asked {self.peer} for credentials "
                "(GET without them)"
            )
            return self.reply(
                401,
                "credentials required",
                headers=[("WWW-Authenticate", REALM)],
            )
        if settings.get("anonymous_get", "ask") == "deny":
            return self.refuse(403, "anonymous access is not allowed")
        reason = state.limits.reserve(self.peer)
        if reason:
            return self.refuse(403, reason)
        try:
            with state.operation_lock:
                if not state.limits.approved_within(
                    self.peer, settings.get("reapprove_window", 0)
                ):
                    if not self.ask():
                        return None
                data = self.approved_database(None)
            return self.send_database(data, None)
        finally:
            state.limits.release(self.peer)

    def ask(self):
        """Show the approval dialog; reply and return False unless
        approved."""
        state = self.server.state
        reason = state.limits.start_dialog()
        if reason:
            self.refuse(403, reason)
            return False
        text = (
            f"Allow {self.peer} (address reported by the intermediary) to "
            f"open the KeePass database? (relay {state.name})"
        )
        try:
            answer = state.confirm(text) if state.confirm else None
        except Exception as exc:
            log.error(f"relay {state.name}: approval dialog failed: {exc}")
            answer = None
        state.limits.finish_dialog(self.peer, answer is True)
        if answer is not True:
            self.refuse(403, "access was not approved")
            return False
        log.info(f"relay {state.name}: approved {self.peer}")
        return True

    def approved_database(self, user):
        """The staged database, once the key file is placed; None after
        replying. Needs the operation lock."""
        state = self.server.state
        ok, path = self.operation(
            "GET", file_path=state.database, identified_user=user or ""
        )
        if not ok:
            return None
        try:
            data = path.read_bytes()
        except OSError as exc:
            self.refuse(502, f"cannot read the staged database: {exc}")
            return None
        if state.deliver_key is not None:
            try:
                placed = state.deliver_key()
            except Exception as exc:
                log.error(f"relay {state.name}: key delivery failed: {exc}")
                placed = False
            if not placed:
                self.refuse(503, "the key file could not be placed")
                return None
        return data

    def send_database(self, data, user):
        """Send ``data`` without the operation lock: a client that
        stops reading must not hold up another one's save."""
        if data is None:
            return None
        state = self.server.state
        log.info(
            f"relay {state.name}: sent the database to {self.peer}"
            + (f" ({user})" if user else "")
        )
        return self.reply(
            200,
            data,
            "application/octet-stream",
            headers=[
                ("Cache-Control", "no-cache, no-store, must-revalidate"),
                ("Pragma", "no-cache"),
                ("Expires", "0"),
            ],
        )

    # PUT, DELETE, MOVE

    def authenticated(self):
        """The user of a file operation, or None after replying."""
        state = self.server.state
        if self.scheme != "https":
            self.refuse(403, "file operations need HTTPS")
            return None
        header = self.headers.get("Authorization")
        if header is None:
            if self.too_many():
                return None
            log.info(
                f"relay {state.name}: asked {self.peer} for credentials "
                f"({self.command} without them)"
            )
            self.reply(
                401,
                "credentials required",
                headers=[("WWW-Authenticate", REALM)],
            )
            return None
        return self.credentials(header)

    def in_directory(self, path):
        return (
            path is not None
            and posixpath.dirname(path) == self.server.state.directory
        )

    def do_PUT(self):
        state = self.server.state
        user = self.authenticated()
        if user is None:
            return None
        path = self.target(self.path)
        if not self.in_directory(path):
            return self.refuse(404, "not found")
        length = self.headers.get("Content-Length")
        if length is None:
            return self.refuse(411, "Content-Length required")
        length = length.strip()
        if not length.isascii() or not length.isdigit() or len(length) > 18:
            return self.refuse(400, "invalid Content-Length")
        size = int(length)
        if size > state.settings.get("max_put_bytes", 64 << 20):
            return self.refuse(413, "upload too large")
        try:
            payload = self.rfile.read(size)
        except OSError as exc:
            # Logged, or a save that failed would leave no trace.
            return self.refuse(408, f"the upload stopped: {exc}")
        if len(payload) != size:
            return self.refuse(400, "incomplete upload")
        with state.operation_lock:
            ok, _ = self.operation(
                "PUT", file_path=path, identified_user=user, payload=payload
            )
            if ok:
                state.saves.done("PUT", path, "", user)
        if ok:
            self.reply(204)

    def do_DELETE(self):
        state = self.server.state
        user = self.authenticated()
        if user is None:
            return None
        path = self.target(self.path)
        if not self.in_directory(path):
            return self.refuse(404, "not found")
        with state.operation_lock:
            ok, _ = self.operation(
                "DELETE", file_path=path, identified_user=user
            )
            if ok:
                state.saves.done("DELETE", path, "", user)
        if ok:
            self.reply(204)

    def do_MOVE(self):
        state = self.server.state
        user = self.authenticated()
        if user is None:
            return None
        path = self.target(self.path)
        header = self.headers.get("Destination")
        if header is None:
            return self.refuse(400, "MOVE needs a Destination")
        destination = self.target(header)
        if not self.in_directory(path) or not self.in_directory(destination):
            return self.refuse(404, "not found")
        with state.operation_lock:
            ok, _ = self.operation(
                "MOVE",
                file_path=path,
                destination=destination,
                identified_user=user,
            )
            if ok:
                state.saves.done("MOVE", path, destination, user)
        if ok:
            if destination == state.database:
                log.info(
                    f"relay {state.name}: saved the database from "
                    f"{self.peer} ({user})"
                )
            self.reply(204)
