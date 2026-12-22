# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The relay's ssh connection and control channel.

Each attempt runs ssh with a reverse unix-socket forward to the laptop
server, sends the relay program through the bootstrap and speaks JSON
lines with it; on loss it reconnects with back-off, naming the previous
relay program so the new one supersedes it ("SSH connection" in the
relay chapter).
"""

import base64
import json
import queue
import secrets
import subprocess
import threading
import time

from kp_sync import log, relay, remote_bootstrap
from kp_sync.relay.settings import python_hint

HEARTBEAT = 10
HEARTBEAT_TIMEOUT = 35
MAX_CONNECTIONS = 16
LISTEN_TIMEOUT = 15
BOOTSTRAP_TIMEOUT = 30
#: ssh's own connection timeout, below ``BOOTSTRAP_TIMEOUT``: an
#: unreachable host then gets ssh's reason on stderr (for the log and
#: the unreachable notice) instead of a silent kill.
CONNECT_TIMEOUT = 20
KEY_TIMEOUT = 10
#: Longest control line accepted, in bytes.
MAX_LINE = 1 << 20
BYE_TIMEOUT = 10
BACKOFF = (5, 10, 20, 40, 60)
BACKOFF_RESET = 300
BIND_ERROR_AFTER = 120
#: Seconds without a listening relay program before one notification
#: (PLAN 39: at login the network or the ssh agent may not be ready).
UNREACHABLE_NOTICE = 300
#: Relay program errors that stop the service; others are retried.
FATAL_CODES = {"config", "key"}


def _python_missing(lines, settings) -> bool:
    """Whether the intermediary's shell could not find the relay's
    Python ("command not found" or "No such file" naming it)."""
    python = settings["remote_python"]
    return any(
        python in line and ("not found" in line or "No such file" in line)
        for line in lines
    )


def _shown(value) -> str:
    """Text from the intermediary for the log: one line, no control
    characters, not endless."""
    text = str(value)[:2000]
    return "".join(c if c.isprintable() else " " for c in text)


class Fatal(Exception):
    """An error that reconnecting cannot heal."""


def ssh_argv(prefix, host, remote_socket, local_socket, python):
    """The ssh command line of one attempt (no shell involved)."""
    return [
        *prefix,
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        f"ConnectTimeout={CONNECT_TIMEOUT}",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ServerAliveInterval=15",
        "-o",
        "ServerAliveCountMax=3",
        "-o",
        "ControlPath=none",
        "-o",
        "ForwardAgent=no",
        "-o",
        "ForwardX11=no",
        "-R",
        f"{remote_socket}:{local_socket}",
        "--",
        host,
        remote_bootstrap.remote_command(python),
    ]


class Channel:
    """Keep one relay program running on the intermediary."""

    def __init__(
        self,
        name,
        settings,
        local_socket,
        *,
        key=None,
        on_ports=None,
        on_refused=None,
        on_unreachable=None,
        ssh_prefix=("ssh",),
        remote_dir="/tmp",
        popen=subprocess.Popen,
        clock=time.monotonic,
        backoff=BACKOFF,
    ):
        """Prepare the channel; :meth:`run` connects.

        Args:
            name: The relay's name, for logs.
            settings: Its ``[relays.NAME]`` values.
            local_socket: The laptop server's unix socket.
            key: The key file's bytes, or None without a key file.
            on_ports: Called with the ports each relay program reports.
            on_refused: Called with each address the relay program
                refused (not in ``allowed_hosts``).
            on_unreachable: Called with a sentence once the relay has
                not listened for ``UNREACHABLE_NOTICE`` seconds, again
                only after it has listened once more.
            ssh_prefix: The ssh program and options before the rest.
            remote_dir: Directory of the remote forward socket.
            popen: ``subprocess.Popen`` (tests inject another).
            clock: Monotonic clock.
            backoff: Seconds between reconnections, the last repeated.
        """
        self.name = name
        self.settings = settings
        self.local_socket = str(local_socket)
        self.key = key
        self.on_ports = on_ports
        self.on_refused = on_refused
        self.on_unreachable = on_unreachable
        self.listened = False  # this attempt reached "listening"
        self.ssh_prefix = list(ssh_prefix)
        self.remote_dir = remote_dir.rstrip("/") or "/"
        self.popen = popen
        self.clock = clock
        self.backoff = tuple(backoff)
        self.stop = threading.Event()  # no more reconnecting
        self.closing = threading.Event()  # no more heartbeats
        self.lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.proc = None
        self.running = False
        self.previous = None  # {"pid", "start_time"} of the last program
        self.waiters = {}
        self.next_id = 0
        self.stderr_lines = []

    # wire

    def send(self, op, **fields):
        """Send one control message; False when the channel is gone."""
        fields["op"] = op
        line = json.dumps(fields, sort_keys=True).encode("utf-8") + b"\n"
        with self.write_lock:
            proc = self.proc
            if proc is None or proc.stdin is None:
                return False
            try:
                proc.stdin.write(line)
                proc.stdin.flush()
                return True
            except (OSError, ValueError):
                return False

    def _relog_stderr(self, stream):
        for raw in iter(lambda: stream.readline(1 << 16), b""):
            line = _shown(raw.decode("utf-8", "replace").rstrip())
            if not line:
                continue
            self.stderr_lines = (self.stderr_lines + [line])[-20:]
            if line.startswith("INFO: "):
                log.info(f"relay {self.name}: {line[6:]}")
            elif line.startswith("ERROR: "):
                log.error(f"relay {self.name}: {line[7:]}")
            else:
                log.error(f"relay {self.name}: {line}")

    def _events(self, stream, events):
        # However it ends, the reader must learn it: the session waits
        # for the final None.
        try:
            for raw in iter(lambda: stream.readline(MAX_LINE + 1), b""):
                if len(raw) > MAX_LINE:
                    log.error(f"relay {self.name}: control line too long")
                    break
                try:
                    event = json.loads(raw)
                except (ValueError, RecursionError):
                    log.error(f"relay {self.name}: invalid control line")
                    continue
                if isinstance(event, dict):
                    events.put(event)
        except (OSError, ValueError):
            pass
        finally:
            events.put(None)

    # one attempt

    def config_message(self, remote_socket):
        settings = self.settings
        ports = [
            port
            for port in (settings["https_port"], settings["http_port"])
            if port
        ]
        message = {
            "socket": remote_socket,
            "listen_address": settings["listen_address"],
            "ports": ports,
            "allowed_hosts": settings["allowed_hosts"],
            "heartbeat_timeout": HEARTBEAT_TIMEOUT,
            "max_connections": MAX_CONNECTIONS,
        }
        if self.key is not None:
            message["key_dir"] = settings["key_dir"]
            message["key_name"] = settings["key_name"]
            message["key_wait"] = settings["key_wait"]
        if self.previous:
            message["supersedes"] = self.previous
        return message

    def attempt(self):
        """Run one ssh connection until it ends.

        Returns:
            ``(seconds running, error code or None)``.

        Raises:
            Fatal: The relay program cannot run there.
        """
        remote_socket = (
            f"{self.remote_dir}/kp-sync-relay-{secrets.token_hex(16)}.sock"
        )
        argv = ssh_argv(
            self.ssh_prefix,
            self.settings["host"],
            remote_socket,
            self.local_socket,
            self.settings["remote_python"],
        )
        self.stderr_lines = []
        try:
            proc = log.logged(self.popen)(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as exc:
            raise Fatal(f"cannot run ssh: {exc}") from exc
        with self.write_lock:
            self.proc = proc
        relog = threading.Thread(
            target=self._relog_stderr, args=(proc.stderr,), daemon=True
        )
        relog.start()
        try:
            if self.closing.is_set():
                # close() came before there was an ssh to end.
                return 0, None
            return self._session(proc, remote_socket, relog)
        finally:
            with self.write_lock:
                self.proc = None
            self.running = False
            self._fail_waiters()
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(BYE_TIMEOUT)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            relog.join(5)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    stream.close()
                except OSError:
                    pass

    def _session(self, proc, remote_socket, relog):
        try:
            preamble = remote_bootstrap.send_code(
                proc,
                relay.program_source(),
                relay.PROGRAM_NAME,
                timeout=BOOTSTRAP_TIMEOUT,
            )
        except remote_bootstrap.BootstrapError as exc:
            proc.wait()
            relog.join(5)
            if any("SyntaxError" in line for line in self.stderr_lines):
                raise Fatal(
                    "the remote Python cannot run the relay program: "
                    + python_hint(self.name, self.settings["remote_python"])
                ) from exc
            if _python_missing(self.stderr_lines, self.settings):
                raise Fatal(
                    python_hint(self.name, self.settings["remote_python"])
                ) from exc
            log.error(f"relay {self.name}: ssh ended: {exc}")
            return 0, None
        if preamble:
            log.debug(f"relay {self.name}: remote start-up output skipped")
        events = queue.Queue()
        threading.Thread(
            target=self._events, args=(proc.stdout, events), daemon=True
        ).start()
        self.send("config", **self.config_message(remote_socket))
        deadline = self.clock() + LISTEN_TIMEOUT
        while True:
            try:
                event = events.get(timeout=max(deadline - self.clock(), 0.01))
            except queue.Empty:
                log.error(
                    f"relay {self.name}: the relay program did not start"
                )
                return 0, None
            if event is None:
                log.error(f"relay {self.name}: ssh ended before listening")
                return 0, None
            if event.get("ev") == "error":
                code = event.get("code")
                code = code if isinstance(code, str) else None
                message = _shown(event.get("message", ""))
                if code in FATAL_CODES:
                    raise Fatal(f"the relay program refused: {message}")
                if code not in {"bind", "key-busy"}:
                    log.error(f"relay {self.name}: {message}")
                return 0, code
            if event.get("ev") == "listening":
                break
        self.previous = {
            "pid": event.get("pid"),
            "start_time": event.get("start_time"),
        }
        if not all(isinstance(x, int) for x in self.previous.values()):
            self.previous = None
        ports = event.get("ports")
        if not isinstance(ports, list) or not all(
            type(port) is int for port in ports
        ):
            log.error(f"relay {self.name}: invalid listening message")
            return 0, None
        if self.on_ports is not None:
            self.on_ports(ports)
        log.info(
            f"relay {self.name} listening on {self.settings['host']} "
            f"port(s) {', '.join(map(str, ports))}"
        )
        self.running = True
        self.listened = True
        started = self.clock()
        heartbeat = threading.Thread(
            target=self._heartbeat, args=(proc,), daemon=True
        )
        heartbeat.start()
        while True:
            event = events.get()
            if event is None:
                break
            self._handle(event)
        self.running = False
        log.info(f"relay {self.name}: connection ended")
        return self.clock() - started, None

    def _heartbeat(self, proc):
        while not self.closing.wait(HEARTBEAT):
            if proc.poll() is not None or not self.send("heartbeat"):
                return

    def _handle(self, event):
        kind = event.get("ev")
        if not isinstance(kind, str):
            return
        if kind in {"key-placed", "error"} and type(event.get("id")) is int:
            waiter = self.waiters.get(event["id"])
            if waiter is not None:
                waiter.put(event)
                return
        if kind == "key-removed":
            log.info(
                f"relay {self.name}: key file removed "
                f"({_shown(event.get('reason', '?'))})"
            )
        elif kind == "rejected":
            log.info(
                f"relay {self.name}: refused {_shown(event.get('peer', '?'))} "
                "(not in allowed_hosts)"
            )
            if self.on_refused is not None:
                try:
                    self.on_refused(event.get("peer"))
                except Exception as exc:  # a record never stops the relay
                    log.error(
                        f"relay {self.name}: cannot record the refusal: "
                        f"{exc}"
                    )
        elif kind == "error":
            message = _shown(event.get("message", ""))
            log.error(f"relay {self.name}: {message}")
        elif kind == "bye":
            log.info(f"relay {self.name}: the relay program is ending")

    def _fail_waiters(self):
        for waiter in list(self.waiters.values()):
            waiter.put(None)

    # key delivery

    def deliver_key(self):
        """Place the key file; True once the relay program confirms."""
        if self.key is None or not self.running:
            return False
        with self.lock:
            self.next_id += 1
            ident = self.next_id
        waiter = queue.Queue()
        self.waiters[ident] = waiter
        try:
            if not self.send(
                "put-key",
                id=ident,
                data=base64.b64encode(self.key).decode("ascii"),
            ):
                return False
            try:
                event = waiter.get(timeout=KEY_TIMEOUT)
            except queue.Empty:
                event = None
                log.error(f"relay {self.name}: key placement timed out")
                self.send("remove-key")
            if event is None or event.get("ev") != "key-placed":
                if event is not None:
                    log.error(
                        f"relay {self.name}: key file not placed: "
                        f"{_shown(event.get('message', ''))}"
                    )
                return False
            return True
        finally:
            self.waiters.pop(ident, None)

    # loop

    def run(self):
        """Connect and reconnect until :meth:`close`.

        Returns:
            0 when stopped, 1 after a fatal error.
        """
        failures = 0
        bind_since = None
        bind_reported = False
        down_since, unreachable_told = self.clock(), False
        while not self.stop.is_set():
            self.listened = False
            try:
                ran, code = self.attempt()
            except Fatal as exc:
                if self.closing.is_set():
                    break  # the stop reached a program still starting
                log.error(f"relay {self.name}: {exc}")
                return 1
            if self.stop.is_set():
                break
            if self.listened:
                down_since, unreachable_told = self.clock(), False
            elif (
                not unreachable_told
                and self.clock() - down_since >= UNREACHABLE_NOTICE
            ):
                self._tell_unreachable()
                unreachable_told = True
            if ran >= BACKOFF_RESET:
                failures = 0
            if code in {"bind", "key-busy"}:
                bind_since = bind_since or self.clock()
                if (
                    not bind_reported
                    and self.clock() - bind_since > BIND_ERROR_AFTER
                ):
                    what = "a port" if code == "bind" else "the key directory"
                    log.error(
                        f"relay {self.name}: {what} on "
                        f"{self.settings['host']} is in use by another "
                        "program"
                    )
                    bind_reported = True
            else:
                bind_since, bind_reported = None, False
            delay = self.backoff[min(failures, len(self.backoff) - 1)]
            failures += 1
            log.info(f"relay {self.name}: reconnecting in {delay} s")
            self.stop.wait(delay)
        return 0

    def _tell_unreachable(self):
        last = next(
            (line for line in reversed(self.stderr_lines) if line.strip()),
            "",
        )
        text = (
            f"relay {self.name} has not reached {self.settings['host']} "
            f"for {UNREACHABLE_NOTICE // 60} minutes"
            + (f" ({last})" if last else "")
            + "; it keeps trying"
        )
        log.error(text)
        if self.on_unreachable is not None:
            try:
                self.on_unreachable(text[:1].upper() + text[1:] + ".")
            except Exception as exc:  # a notice never stops the relay
                log.error(f"relay {self.name}: cannot notify: {exc}")

    def stop_reconnecting(self):
        """Keep the current connection but do not reconnect after it."""
        self.stop.set()

    def close(self):
        """Stop reconnecting; say ``bye`` and wait for ssh to exit."""
        self.stop.set()
        self.closing.set()
        proc = self.proc
        if proc is None:
            return
        self.send("bye")
        try:
            proc.wait(BYE_TIMEOUT)
        except subprocess.TimeoutExpired:
            proc.terminate()
