# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Tests for the relay program, run locally without ssh.

The test plays the laptop: it creates the "forward" unix socket itself,
starts the relay program through the bootstrap and reads its control
events.
"""

import ast
import base64
import json
import os
import queue
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from kp_sync import relay, remote_bootstrap
from kp_sync.relay import hosts, remote

SOURCE = relay.program_source()
OLDEST = next(
    (
        shutil.which(name)
        for name in ("python3.7", "python3.8", "python3.9")
        if shutil.which(name)
    ),
    None,
)


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Forward:
    """The laptop end: a unix socket recording PROXY lines, echoing."""

    def __init__(self, path):
        self.path = str(path)
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.path)
        os.chmod(self.path, 0o600)
        self.server.listen(16)
        self.lines = queue.Queue()
        threading.Thread(target=self.loop, daemon=True).start()

    def loop(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(
                target=self.echo, args=(conn,), daemon=True
            ).start()

    def echo(self, conn):
        with conn:
            data = b""
            while b"\r\n" not in data:
                chunk = conn.recv(1)
                if not chunk:
                    return
                data += chunk
            self.lines.put(data.decode("ascii"))
            while True:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                conn.sendall(chunk)
            conn.shutdown(socket.SHUT_WR)

    def close(self):
        self.server.close()


class Program:
    """A running relay program and its control channel."""

    def __init__(self, test, python=None):
        self.test = test
        self.proc = subprocess.Popen(
            [python or "python3", "-c", "eval(input())"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        test.addCleanup(self.close)
        remote_bootstrap.send_code(
            self.proc, SOURCE, relay.PROGRAM_NAME, timeout=20
        )
        self.events = queue.Queue()
        threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        for line in self.proc.stdout:
            self.events.put(json.loads(line))
        self.events.put(None)

    def send(self, op, **fields):
        fields["op"] = op
        self.proc.stdin.write(json.dumps(fields).encode() + b"\n")
        self.proc.stdin.flush()

    def event(self, kind=None, timeout=15):
        deadline = time.monotonic() + timeout
        while True:
            try:
                event = self.events.get(
                    timeout=max(deadline - time.monotonic(), 0.01)
                )
            except queue.Empty:
                self.test.fail(f"no {kind or 'event'} within {timeout} s")
            if event is None:
                self.test.fail(f"channel closed waiting for {kind}")
            if kind is None or event["ev"] == kind:
                return event

    def wait(self, timeout=15):
        return self.proc.wait(timeout)

    def drain(self):
        """All events up to the channel's end."""
        events = []
        while True:
            event = self.events.get(timeout=15)
            if event is None:
                return events
            events.append(event)

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait()
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                stream.close()
            except OSError:
                pass


class RelayProgramTest(unittest.TestCase):
    python = None

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="relay-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.forward = Forward(self.root / "fwd.sock")
        self.addCleanup(self.forward.close)
        self.key_dir = self.root / "share" / "keys"

    def config(self, **changes):
        config = {
            "socket": self.forward.path,
            "listen_address": "127.0.0.1",
            "ports": [0],
            "allowed_hosts": ["127.0.0.0/8"],
            "key_dir": str(self.key_dir),
            "key_name": "pass.keyx",
            "key_wait": 60,
            "heartbeat_timeout": 35,
            "max_connections": 16,
        }
        config.update(changes)
        return {k: v for k, v in config.items() if v is not None}

    def another_forward(self):
        """A second ssh connection's own forward socket."""
        forward = Forward(self.root / f"fwd-{time.monotonic_ns()}.sock")
        self.addCleanup(forward.close)
        return forward.path

    def start(self, **changes):
        program = Program(self, self.python)
        program.send("config", **self.config(**changes))
        return program

    def started(self, **changes):
        program = self.start(**changes)
        program.listening = program.event()
        self.assertEqual(program.listening["ev"], "listening")
        return program

    @property
    def key_path(self):
        return self.key_dir / "pass.keyx"

    def put(self, program, data, ident=1):
        program.send("put-key", id=ident, data=base64.b64encode(data).decode())
        event = program.event()
        self.assertEqual(event, {"ev": "key-placed", "id": ident})

    def connect(self, port, payload=b""):
        client = socket.create_connection(("127.0.0.1", port), timeout=10)
        return client

    # start

    def test_config_must_come_first_and_be_valid(self):
        for message, fields in (
            ("heartbeat", {}),
            ("config", {"ports": []}),
            ("config", {"allowed_hosts": ["bad entry"]}),
            ("config", {"key_name": "../x"}),
            ("config", {"socket": "relative.sock"}),
        ):
            with self.subTest(message=message, fields=fields):
                program = Program(self, self.python)
                if message == "config":
                    program.send("config", **self.config(**fields))
                else:
                    program.send(message)
                event = program.event()
                self.assertEqual(event["ev"], "error")
                self.assertEqual(event["code"], "config")
                self.assertEqual(program.wait(), 2)
        self.assertFalse(self.key_dir.exists())

    def test_forward_socket_must_be_our_socket(self):
        plain = self.root / "plain"
        plain.write_text("x")
        link = self.root / "link.sock"
        link.symlink_to(self.forward.path)
        for path in (plain, link):
            with self.subTest(path=path.name):
                program = self.start(socket=str(path))
                self.assertEqual(program.event()["code"], "config")
                self.assertEqual(program.wait(), 2)
        self.assertFalse(self.key_dir.exists())

    def test_late_forward_socket_is_adopted_and_missing_one_fails(self):
        late = self.root / "late.sock"
        program = self.start(socket=str(late))
        time.sleep(1)
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(server.close)
        server.bind(str(late))
        server.listen(1)
        self.assertEqual(program.event()["ev"], "listening")
        self.assertEqual(os.stat(late).st_mode & 0o777, 0o600)

        program = self.start(socket=str(self.root / "never.sock"))
        started = time.monotonic()
        self.assertEqual(program.event()["code"], "config")
        self.assertEqual(program.wait(), 2)
        self.assertGreaterEqual(time.monotonic() - started, 4.5)

    def test_listening_reports_ports_and_identity(self):
        program = self.started(ports=[0, 0])
        event = program.listening
        self.assertEqual(len(event["ports"]), 2)
        self.assertTrue(all(port > 0 for port in event["ports"]))
        self.assertEqual(event["pid"], program.proc.pid)
        self.assertIsInstance(event["start_time"], int)
        self.assertEqual(event["shred"], bool(shutil.which("shred")))
        self.assertRegex(event["python"], r"^3\.\d+")
        self.assertEqual(os.stat(self.key_dir).st_mode & 0o777, 0o700)

    # order of the start steps

    def test_bind_error_touches_nothing_in_key_dir(self):
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen(1)
            port = taken.getsockname()[1]
            program = self.start(ports=[port])
            event = program.event()
            self.assertEqual(event["code"], "bind")
            self.assertEqual(program.wait(), 3)
        self.assertFalse(self.key_dir.exists())

        self.key_dir.mkdir(parents=True)
        self.key_path.write_bytes(b"old key")
        os.utime(self.key_path, (1, 1))
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen(1)
            program = self.start(
                ports=[taken.getsockname()[1]], socket=self.another_forward()
            )
            self.assertEqual(program.event()["code"], "bind")
            self.assertEqual(program.wait(), 3)
        self.assertEqual(self.key_path.read_bytes(), b"old key")
        self.assertFalse((self.key_dir / remote.LOCK_NAME).exists())

    def test_second_program_on_the_key_dir_is_busy(self):
        first = self.started()
        second = self.start(socket=self.another_forward())
        started = time.monotonic()
        event = second.event()
        self.assertEqual(event["code"], "key-busy")
        self.assertEqual(second.wait(), 2)
        self.assertGreaterEqual(time.monotonic() - started, 4.5)
        self.assertIsNone(first.proc.poll())

        # One whose holder exits within the retry proceeds.
        third = self.start(socket=self.another_forward())
        time.sleep(1)
        first.send("bye")
        self.assertEqual(first.wait(), 0)
        self.assertEqual(third.event()["ev"], "listening")

    def test_supersede_ends_the_old_program_and_takes_its_ports(self):
        old = self.started(ports=[0, 0])
        self.put(old, b"key bytes")
        new = self.start(
            ports=old.listening["ports"],
            supersedes={
                "pid": old.listening["pid"],
                "start_time": old.listening["start_time"],
            },
        )
        event = new.event()
        self.assertEqual(event["ev"], "listening", event)
        self.assertEqual(event["ports"], old.listening["ports"])
        self.assertEqual(old.wait(), 0)
        self.assertIn({"ev": "key-removed", "reason": "exit"}, old.drain())
        self.assertFalse(self.key_path.exists())

    def test_supersede_with_another_start_time_is_not_signalled(self):
        old = self.started(key_dir=None, key_name=None, key_wait=None)
        new = self.started(
            key_dir=None,
            key_name=None,
            key_wait=None,
            supersedes={
                "pid": old.listening["pid"],
                "start_time": old.listening["start_time"] + 1,
            },
        )
        self.assertIsNone(old.proc.poll())
        new.send("bye")
        old.send("bye")
        self.assertEqual(old.wait(), 0)

    def test_sweep_adopts_a_fresh_key_after_sigkill(self):
        old = self.started()
        self.put(old, b"fresh")
        os.kill(old.listening["pid"], signal.SIGKILL)
        old.wait()
        self.assertTrue(self.key_path.exists())
        new = self.started()
        new.send("remove-key")
        self.assertEqual(
            new.event(), {"ev": "key-removed", "reason": "requested"}
        )
        self.assertFalse(self.key_path.exists())

    def test_sweep_removes_expired_keys_and_temporaries(self):
        self.key_dir.mkdir(parents=True)
        self.key_path.write_bytes(b"expired")
        os.utime(self.key_path, (1, 1))
        temporary = self.key_dir / ".pass.keyx.0011223344556677.tmp"
        temporary.write_bytes(b"")
        other = self.key_dir / "other.txt"
        other.write_bytes(b"not ours")
        program = self.start()
        self.assertEqual(
            program.event(), {"ev": "key-removed", "reason": "sweep"}
        )
        self.assertEqual(program.event()["ev"], "listening")
        self.assertFalse(self.key_path.exists())
        self.assertFalse(temporary.exists())
        self.assertEqual(other.read_bytes(), b"not ours")

    def test_symlinked_key_dir_is_refused(self):
        target = self.root / "elsewhere"
        target.mkdir()
        self.key_dir.parent.mkdir()
        self.key_dir.symlink_to(target)
        program = self.start()
        self.assertEqual(program.event()["code"], "key")
        self.assertEqual(program.wait(), 2)
        self.assertEqual(list(target.iterdir()), [])

    def test_without_key_fields_put_key_is_refused(self):
        program = self.started(key_dir=None, key_name=None, key_wait=None)
        program.send("put-key", id=7, data=base64.b64encode(b"k").decode())
        event = program.event()
        self.assertEqual((event["ev"], event["id"]), ("error", 7))
        self.assertFalse(self.key_dir.parent.exists())

    # connections

    def test_allowed_client_gets_proxy_line_and_exact_bytes(self):
        program = self.started()
        port = program.listening["ports"][0]
        payload = os.urandom(1 << 20)
        with self.connect(port) as client:
            sport = client.getsockname()[1]
            received = bytearray()

            def reader():
                while True:
                    chunk = client.recv(65536)
                    if not chunk:
                        return
                    received.extend(chunk)

            thread = threading.Thread(target=reader)
            thread.start()
            client.sendall(payload)
            client.shutdown(socket.SHUT_WR)
            thread.join(30)
        self.assertEqual(bytes(received), payload)
        self.assertEqual(
            self.forward.lines.get(timeout=5),
            f"PROXY TCP4 127.0.0.1 127.0.0.1 {sport} {port}\r\n",
        )

    def test_rejected_client_is_closed_and_reported_once(self):
        program = self.started(allowed_hosts=["10.0.0.0/8"])
        port = program.listening["ports"][0]
        for _ in range(2):
            with self.connect(port) as client:
                self.assertEqual(client.recv(10), b"")
        self.assertEqual(
            program.event(), {"ev": "rejected", "peer": "127.0.0.1"}
        )
        program.send("bye")
        self.assertNotIn("rejected", [e["ev"] for e in program.drain()])
        self.assertTrue(self.forward.lines.empty())

    def test_failed_forward_is_reported_once(self):
        program = self.started()
        port = program.listening["ports"][0]
        self.forward.server.shutdown(socket.SHUT_RDWR)
        self.forward.close()
        for _ in range(2):
            with self.connect(port) as client:
                self.assertEqual(client.recv(10), b"")
        event = program.event()
        self.assertEqual(event["ev"], "error")
        self.assertIn("cannot forward a connection", event["message"])
        self.assertIn("ConnectionRefusedError", event["message"])
        program.send("bye")
        self.assertNotIn("error", [e["ev"] for e in program.drain()])

    @unittest.skipUnless(socket.has_ipv6, "no IPv6")
    def test_ipv4_mapped_peer_on_dual_stack_listener(self):
        try:
            with socket.socket(socket.AF_INET6) as probe:
                probe.bind(("::", 0))
        except OSError:
            self.skipTest("cannot bind IPv6")
        program = self.started(listen_address="::")
        port = program.listening["ports"][0]
        with self.connect(port) as client:
            sport = client.getsockname()[1]
            client.sendall(b"x")
            self.assertEqual(client.recv(1), b"x")
        self.assertEqual(
            self.forward.lines.get(timeout=5),
            f"PROXY TCP4 127.0.0.1 127.0.0.1 {sport} {port}\r\n",
        )

    # key file

    def test_put_key_places_renews_and_replaces(self):
        program = self.started()
        self.put(program, b"first")
        st = os.stat(self.key_path)
        self.assertEqual(self.key_path.read_bytes(), b"first")
        self.assertEqual(st.st_mode & 0o777, 0o600)
        os.utime(self.key_path, (1000, 1000))

        self.put(program, b"first", 2)
        renewed = os.stat(self.key_path)
        self.assertEqual(renewed.st_ino, st.st_ino)
        self.assertGreater(renewed.st_mtime, time.time() - 30)

        program.send(
            "put-key", id=3, data=base64.b64encode(b"second").decode()
        )
        self.assertEqual(
            program.event(), {"ev": "key-removed", "reason": "replaced"}
        )
        self.assertEqual(program.event(), {"ev": "key-placed", "id": 3})
        self.assertEqual(self.key_path.read_bytes(), b"second")
        self.assertEqual(
            sorted(p.name for p in self.key_dir.iterdir()),
            [remote.LOCK_NAME, "pass.keyx"],
        )

    def test_key_expires(self):
        program = self.started(key_wait=1)
        self.put(program, b"short")
        self.assertEqual(
            program.event(timeout=5),
            {"ev": "key-removed", "reason": "expired"},
        )
        self.assertFalse(self.key_path.exists())

    def test_every_exit_removes_the_key_and_the_socket(self):
        cases = {
            "bye": lambda p: p.send("bye"),
            "eof": lambda p: p.proc.stdin.close(),
            "sigterm": lambda p: p.proc.send_signal(signal.SIGTERM),
            "sighup": lambda p: p.proc.send_signal(signal.SIGHUP),
            "heartbeat": lambda p: None,
        }
        for name, end in cases.items():
            with self.subTest(name):
                if not os.path.exists(self.forward.path):
                    self.forward = Forward(self.forward.path)
                    self.addCleanup(self.forward.close)
                program = self.started(heartbeat_timeout=1)
                self.put(program, b"key")
                if name != "heartbeat":
                    program.send("heartbeat")
                end(program)
                self.assertEqual(program.wait(), 0)
                events = program.drain()
                self.assertIn({"ev": "key-removed", "reason": "exit"}, events)
                self.assertFalse(self.key_path.exists())
                self.assertFalse(os.path.exists(self.forward.path))

    def test_exit_leaves_a_key_file_it_did_not_place(self):
        program = self.started()
        self.put(program, b"ours")
        foreign = self.key_dir / "foreign"
        foreign.write_bytes(b"someone else's")
        os.replace(foreign, self.key_path)
        program.send("bye")
        self.assertEqual(program.wait(), 0)
        self.assertEqual(self.key_path.read_bytes(), b"someone else's")

    def test_cleaner_removes_the_key_after_sigkill(self):
        program = self.started(key_wait=1)
        self.put(program, b"key")
        program.proc.kill()
        program.wait()
        self.assertTrue(self.key_path.exists())
        deadline = time.monotonic() + 15
        while self.key_path.exists() and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertFalse(self.key_path.exists())

    def test_cleaner_waits_for_a_renewal(self):
        program = self.started(key_wait=3)
        self.put(program, b"key")
        placed = os.stat(self.key_path).st_mtime
        time.sleep(2)
        self.put(program, b"key", 2)
        program.proc.kill()
        program.wait()
        # Unrenewed, the cleaner would remove it at placed + 8 s.
        while time.time() < placed + 9:
            time.sleep(0.2)
        self.assertTrue(self.key_path.exists())
        deadline = time.monotonic() + 10
        while self.key_path.exists() and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertFalse(self.key_path.exists())

    def test_cleaner_removes_an_unrenamed_temporary(self):
        # A SIGKILL after the temporary was written, before the rename.
        self.key_dir.mkdir(parents=True)
        temporary = self.key_dir / ".pass.keyx.00.tmp"
        temporary.write_bytes(b"key")
        os.utime(temporary, (time.time() - 10, time.time() - 10))
        subprocess.run(
            [
                "python3",
                "-c",
                remote.CLEANER,
                str(temporary),
                str(self.key_path),
                str(os.stat(temporary).st_ino),
                "1",
            ],
            timeout=15,
            check=True,
        )
        self.assertFalse(temporary.exists())

    def test_cleaner_leaves_another_inode(self):
        self.key_dir.mkdir(parents=True)
        self.key_path.write_bytes(b"newer key")
        os.utime(self.key_path, (1, 1))
        inode = os.stat(self.key_path).st_ino
        subprocess.run(
            [
                "python3",
                "-c",
                remote.CLEANER,
                str(self.key_dir / ".pass.keyx.00.tmp"),
                str(self.key_path),
                str(inode + 1),
                "1",
            ],
            timeout=15,
            check=True,
        )
        self.assertEqual(self.key_path.read_bytes(), b"newer key")

    def test_unknown_op_is_answered_and_ignored(self):
        program = self.started()
        program.send("dance")
        self.assertEqual(program.event()["ev"], "error")
        self.put(program, b"still works")


@unittest.skipUnless(OLDEST, "no older python3 installed")
class OlderPythonProgramTest(RelayProgramTest):
    """A representative part of the tests under the oldest Python."""

    python = OLDEST


# Keep the older-Python run short: the slow start-order tests once.
for _name in list(vars(RelayProgramTest)):
    if _name.startswith("test_") and _name not in (
        "test_allowed_client_gets_proxy_line_and_exact_bytes",
        "test_put_key_places_renews_and_replaces",
        "test_every_exit_removes_the_key_and_the_socket",
        "test_supersede_ends_the_old_program_and_takes_its_ports",
        "test_listening_reports_ports_and_identity",
    ):
        setattr(OlderPythonProgramTest, _name, None)


# --- Python 3.7 compatibility ---

ALLOWED_MODULES = {
    "base64",
    "errno",
    "fcntl",
    "hashlib",
    "ipaddress",
    "json",
    "os",
    "shutil",
    "signal",
    "socket",
    "stat",
    "struct",
    "subprocess",
    "sys",
    "threading",
    "time",
    "traceback",
}

# Attributes of modules whose API grew after 3.7, all present in it.
ALLOWED_ATTRIBUTES = {
    "socket": {
        "AF_INET",
        "AF_INET6",
        "AF_UNIX",
        "IPPROTO_IPV6",
        "IPV6_V6ONLY",
        "SHUT_RDWR",
        "SHUT_WR",
        "SOCK_STREAM",
        "SOL_SOCKET",
        "SO_REUSEADDR",
        "SO_SNDTIMEO",
        "getaddrinfo",
        "gethostbyaddr",
        "socket",
    },
    "os": {
        "O_CREAT",
        "O_EXCL",
        "O_NOFOLLOW",
        "O_RDONLY",
        "O_RDWR",
        "O_WRONLY",
        "chmod",
        "close",
        "fstat",
        "fsync",
        "getpid",
        "getuid",
        "kill",
        "listdir",
        "lstat",
        "makedirs",
        "open",
        "path",
        "replace",
        "stat",
        "unlink",
        "urandom",
        "utime",
        "write",
        "_exit",
    },
    "shutil": {"which"},
    "subprocess": {"DEVNULL", "Popen", "call"},
    "signal": {"SIGHUP", "SIGINT", "SIGTERM", "SIG_IGN", "signal"},
    "fcntl": {"LOCK_EX", "LOCK_NB", "flock"},
}


class CompatibilityTest(unittest.TestCase):
    def setUp(self):
        self.tree = ast.parse(SOURCE, feature_version=(3, 7))

    def test_parses_as_python_37(self):
        ast.parse(remote.CLEANER, feature_version=(3, 7))
        compile(SOURCE, relay.PROGRAM_NAME, "exec", dont_inherit=True)

    def test_imports_only_allowed_modules(self):
        names = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                names.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                self.fail(f"from-import of {node.module}")
        self.assertEqual(names - ALLOWED_MODULES, set())
        for line in remote.CLEANER.splitlines():
            if line.startswith("import "):
                modules = {m.strip() for m in line[7:].split(",")}
                self.assertEqual(modules - ALLOWED_MODULES, set())

    def test_uses_only_allowed_attributes(self):
        for tree in (self.tree, ast.parse(remote.CLEANER)):
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Attribute)
                    and isinstance(node.value, ast.Name)
                    and node.value.id in ALLOWED_ATTRIBUTES
                ):
                    self.assertIn(
                        node.attr,
                        ALLOWED_ATTRIBUTES[node.value.id],
                        f"{node.value.id}.{node.attr}",
                    )

    def test_no_kp_sync_imports_and_runs_only_as_remote(self):
        self.assertNotIn("kp_sync", SOURCE.split('"""', 2)[2])
        self.assertIn('if __name__ == "__remote__":', SOURCE)


# --- allow-list ---

ENTRIES = [
    ("*", ("any", "*")),
    ("10.1.2.3", ("address", "10.1.2.3")),
    ("::ffff:10.1.2.3", ("address", "10.1.2.3")),
    ("fe80::1", ("address", "fe80::1")),
    ("10.1.2.3/8", ("network", "10.0.0.0/8")),
    ("2001:db8::/32", ("network", "2001:db8::/32")),
    ("10.*.2.*", ("glob", "10.*.2.*")),
    ("*.Corp.Example", ("one-label", "corp.example")),
    ("**.corp.example", ("labels", "corp.example")),
    ("PC-1.corp.example", ("name", "pc-1.corp.example")),
    ("pc1", ("name", "pc1")),
]
INVALID = [
    "",
    " 10.0.0.1",
    "10.0.0.0/33",
    "10.*.2",
    "10.*.2.256",
    "10.*.02.1",
    "-pc.example",
    "pc_1.example",
    "pc.example.",
    "*.",
    "***.example",
    "a..b",
    "ñ.example",
    "x" * 64 + ".example",
    None,
]


class AllowListTest(unittest.TestCase):
    def test_both_sides_classify_alike(self):
        for text, expected in ENTRIES:
            with self.subTest(text=text):
                self.assertEqual(hosts.parse_entry(text), expected)
                self.assertEqual(remote.parse_entry(text), expected)
        for text in INVALID:
            with self.subTest(text=text):
                with self.assertRaises(ValueError):
                    hosts.parse_entry(text)
                with self.assertRaises(ValueError):
                    remote.parse_entry(text)
        with self.assertRaises(ValueError):
            hosts.parse_entries([])

    def allow(self, entries, ptr=None, forward=None, **kwargs):
        calls = []

        def gethostbyaddr(address):
            calls.append(("ptr", address))
            if isinstance(ptr, Exception):
                raise ptr
            return ptr

        def getaddrinfo(name, port):
            calls.append(("a", name))
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0))
                for a in (forward or {}).get(name, ())
            ]

        allow = remote.AllowList(entries, gethostbyaddr, getaddrinfo, **kwargs)
        return allow, calls

    def test_ip_entries_match_without_lookups(self):
        allow, calls = self.allow(
            ["10.0.0.0/8", "192.168.*.7", "2001:db8::1", "**.corp.example"]
        )
        for peer in ("10.9.9.9", "::ffff:10.1.1.1", "192.168.4.7"):
            self.assertTrue(allow.allows(peer), peer)
        self.assertTrue(allow.allows("2001:db8::1"))
        self.assertEqual(calls, [])
        allow, calls = self.allow(["10.0.0.0/8"])
        self.assertFalse(allow.allows("11.0.0.1"))
        self.assertEqual(calls, [])
        self.assertFalse(allow.allows("not an address"))

    def test_name_patterns_need_forward_confirmation(self):
        peer = "10.0.0.5"
        cases = [
            (["*.corp.example"], "pc.corp.example", True),
            (["*.corp.example"], "pc.lab.corp.example", False),
            (["**.corp.example"], "pc.lab.corp.example", True),
            (["**.corp.example"], "corp.example", False),
            (["pc.corp.example"], "PC.Corp.Example.", True),
            (["pc.corp.example"], "pc2.corp.example", False),
            (["*.corp.example"], "pc.evilcorp.example", False),
        ]
        for entries, name, expected in cases:
            with self.subTest(entries=entries, name=name):
                normal = name.lower().rstrip(".")
                allow, _ = self.allow(
                    entries, (name, [], [peer]), {normal: [peer]}
                )
                self.assertEqual(allow.allows(peer), expected)

    def test_unconfirmed_or_failed_lookups_are_refused(self):
        peer = "10.0.0.5"
        entries = ["**.corp.example"]
        # The PTR names a matching host whose address is another one.
        allow, _ = self.allow(
            entries,
            ("pc.corp.example", [], [peer]),
            {"pc.corp.example": ["10.0.0.6"]},
        )
        self.assertFalse(allow.allows(peer))
        # An alias that is confirmed counts.
        allow, _ = self.allow(
            entries,
            ("other.example", ["pc.corp.example"], [peer]),
            {"pc.corp.example": [peer]},
        )
        self.assertTrue(allow.allows(peer))
        allow, _ = self.allow(entries, socket.herror("no PTR"))
        self.assertFalse(allow.allows(peer))

    def test_lookup_timeout_fails_closed(self):
        release = threading.Event()
        self.addCleanup(release.set)

        def slow(address):
            release.wait(10)
            return ("pc.corp.example", [], [address])

        allow = remote.AllowList(
            ["**.corp.example"],
            slow,
            lambda n, p: [(2, 1, 6, "", ("10.0.0.5", 0))],
            timeout=0.3,
        )
        started = time.monotonic()
        self.assertFalse(allow.allows("10.0.0.5"))
        self.assertLess(time.monotonic() - started, 2)

    def test_results_are_cached_for_a_minute(self):
        now = [0.0]
        peer = "10.0.0.5"
        allow, calls = self.allow(
            ["**.corp.example"],
            ("pc.corp.example", [], [peer]),
            {"pc.corp.example": [peer]},
            clock=lambda: now[0],
        )
        self.assertTrue(allow.allows(peer))
        self.assertTrue(allow.allows(peer))
        self.assertEqual(len(calls), 2)
        now[0] = 61
        self.assertTrue(allow.allows(peer))
        self.assertEqual(len(calls), 4)


class ProcStatTest(unittest.TestCase):
    def test_start_time_of_a_process_with_odd_name(self):
        info = remote.proc_start_time(os.getpid())
        if info is None:
            self.skipTest("no /proc")
        with (
            mock.patch(
                "builtins.open",
                mock.mock_open(
                    read_data=b"12 (a) b (c) S 1 " + b"0 " * 17 + b"777"
                ),
            ),
            mock.patch.object(remote.os, "stat") as fake,
        ):
            fake.return_value.st_uid = 5
            self.assertEqual(remote.proc_start_time(12), (777, 5, "S"))


if __name__ == "__main__":
    unittest.main()
