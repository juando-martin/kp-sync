# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Tests for the relay's behaviour under stalls, races and bad input.

They cover what the relay does with clients that never finish, guesses
sent at once, a lost forward socket, stops at awkward moments and
malformed messages from the intermediary.
"""

import base64
import io
import json
import os
import queue
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from kp_sync.relay import channel as relay_channel
from kp_sync.relay import doctor, remote, service, users
from kp_sync.relay import http as relay_http
from tests import test_relay_http, test_relay_remote, test_relay_service
from tests.fixtures import kdbx4_bytes

USER = "alice:secret"


def wait_for(condition, timeout=10):
    """Whether ``condition()`` became true within ``timeout`` s."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return bool(condition())


class ProgramExitTest(unittest.TestCase):
    """The relay program as a process."""

    setUp = test_relay_remote.RelayProgramTest.setUp
    config = test_relay_remote.RelayProgramTest.config
    start = test_relay_remote.RelayProgramTest.start
    started = test_relay_remote.RelayProgramTest.started
    connect = test_relay_remote.RelayProgramTest.connect
    python = None

    def test_a_failed_start_removes_the_forward_socket(self):
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", 0))
            taken.listen(1)
            program = self.start(ports=[taken.getsockname()[1]])
            self.assertEqual(program.event()["code"], "bind")
            self.assertEqual(program.wait(), 3)
        self.assertFalse(os.path.lexists(self.forward.path))

    def test_a_lost_forward_socket_ends_the_program(self):
        for replaced in (False, True):
            with self.subTest(replaced=replaced):
                self.setUp()
                program = self.started()
                os.unlink(self.forward.path)
                if replaced:
                    Path(self.forward.path).touch()
                with self.connect(program.listening["ports"][0]) as client:
                    self.assertEqual(client.recv(10), b"")
                self.assertIn("forward socket", program.event()["message"])
                self.assertEqual(program.wait(), 0)
                self.assertEqual(os.path.lexists(self.forward.path), replaced)


class ProgramTest(unittest.TestCase):
    """The relay program's class, inside this process."""

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="relay-in-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(self.upstream.close)
        self.upstream.bind(str(self.root / "fwd.sock"))
        self.upstream.listen(16)
        self.out = io.BytesIO()

    def relay(self, **changes):
        config = {
            "socket": str(self.root / "fwd.sock"),
            "listen_address": "127.0.0.1",
            "ports": [0],
            "allowed_hosts": ["127.0.0.1"],
            "key_dir": str(self.root / "keys"),
            "key_name": "pass.keyx",
            "key_wait": 2,
        }
        config.update(changes)
        program = remote.Relay(io.BytesIO(), self.out, config)
        program.start()
        self.addCleanup(program.cleanup)
        self.addCleanup(program.stop.set)
        for listener in program.listeners:
            threading.Thread(
                target=program.accept_loop, args=(listener,), daemon=True
            ).start()
        return program

    def events(self):
        return [json.loads(x) for x in self.out.getvalue().splitlines()]

    def answer(self, data):
        """Accept one forwarded connection, answer it and close."""
        conn, _ = self.upstream.accept()
        with conn:
            conn.recv(4096)
            conn.settimeout(0.5)
            try:
                conn.sendall(data)
            except OSError:
                pass

    def test_a_client_that_never_closes_frees_its_place(self):
        with (
            mock.patch.object(remote, "CLOSE_GRACE", 0.3, create=True),
            mock.patch.object(remote, "SEND_TIMEOUT", 1, create=True),
        ):
            program = self.relay()
            address = ("127.0.0.1", program.ports[0])
            # One reads its answer and stays; one never reads it.
            for data in (b"answer", b"x" * (32 << 20)):
                with (
                    self.subTest(size=len(data)),
                    socket.create_connection(address) as client,
                ):
                    self.answer(data)
                    if len(data) < 100:
                        self.assertEqual(client.recv(100), data)
                    self.assertTrue(
                        wait_for(lambda: program.connections == 0, 6)
                    )

    def put(self, program, data=b"KEY"):
        program.put_key(1, base64.b64encode(data).decode())
        return self.events()[-1]

    def test_no_key_is_placed_after_the_exit_cleanup(self):
        program = self.relay()
        program.cleanup()
        self.assertEqual(self.put(program)["ev"], "error")
        self.assertFalse((self.root / "keys" / "pass.keyx").exists())

    def test_a_key_that_cannot_be_removed_is_not_reported_removed(self):
        program = self.relay()
        self.assertEqual(self.put(program)["ev"], "key-placed")
        with mock.patch.object(remote, "remove_file", side_effect=OSError):
            with program.key_lock:
                program.remove_key("expired")
        self.assertIn("removing key", self.events()[-1]["message"])

    def test_a_key_that_fails_after_the_rename_is_removed(self):
        program = self.relay()
        real, calls = os.fsync, []

        def fsync(fd):
            calls.append(fd)
            if len(calls) == 2:
                raise OSError("no sync")
            real(fd)

        with mock.patch.object(remote.os, "fsync", fsync):
            self.assertIn("placing key", self.put(program)["message"])
        self.assertFalse((self.root / "keys" / "pass.keyx").exists())

    def test_a_signal_never_waits_for_the_stop_event(self):
        # A handler runs between any two instructions of the main
        # thread, also while that one holds the event's own lock.
        program = self.relay()
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)
        self.addCleanup(theirs.close)
        program.inp = ours.makefile("rb")
        with program.stop._cond:
            handler = threading.Thread(
                target=program.on_signal, args=(15, None), daemon=True
            )
            handler.start()
            handler.join(2)
            self.assertFalse(handler.is_alive())
        program.run()
        self.assertEqual(program.stop_reason, "signal")

    def test_refused_addresses_are_forgotten(self):
        program = self.relay(allowed_hosts=["10.9.9.9", "host.example"])
        program.allow = remote.AllowList(
            ["host.example"], gethostbyaddr=lambda a: None
        )
        now = [1000.0]
        program.allow.clock = lambda: now[0]
        client = mock.Mock()
        with mock.patch.object(remote.time, "monotonic", lambda: now[0]):
            for index in range(50):
                now[0] += 61
                program.forward(client, (f"10.0.0.{index}", 5))
        self.assertEqual(len(program.rejected), 1)
        self.assertEqual(len(program.allow.cache), 1)


class ChannelTest(test_relay_service.Base):
    def channel(self, **options):
        return relay_channel.Channel(
            "office",
            self.load().relays["office"],
            self.root / "local.sock",
            ssh_prefix=[str(self.fake_ssh)],
            remote_dir=str(self.remote),
            backoff=(0.1,),
            **options,
        )

    def test_unreadable_control_lines_never_hang_the_channel(self):
        channel = self.channel()
        nested = b"[" * 200_000 + b"\n"
        for text, expected in (
            (nested + b'{"ev": "bye"}\n', [{"ev": "bye"}, None]),
            (b"x" * (3 << 20) + b'\n{"ev": "bye"}\n', [None]),
        ):
            with self.subTest(size=len(text)):
                events = queue.Queue()
                thread = threading.Thread(
                    target=channel._events, args=(io.BytesIO(text), events)
                )
                with mock.patch.object(threading, "excepthook"):
                    thread.start()
                    thread.join(10)
                found = [events.get_nowait() for _ in range(events.qsize())]
                self.assertEqual(found, expected)

    def test_malformed_events_are_ignored(self):
        channel = self.channel()
        channel._handle({"ev": "key-placed", "id": [1]})
        channel._handle({"ev": ["x"]})
        channel._handle({"ev": "error", "message": "a\nERROR: b\x1b[2J"})
        self.assertNotIn("\n", self.log.lines[-1])
        self.assertNotIn("\x1b", self.log.lines[-1])

    def test_a_malformed_listening_event_ends_the_attempt(self):
        for ports in ("8443", [1, "x"], None):
            with self.subTest(ports=ports):
                event = json.dumps({"ev": "listening", "ports": ports})
                program = f"input()\nprint({event!r}, flush=True)\n"
                with mock.patch.object(
                    relay_channel.relay, "program_source", lambda: program
                ):
                    self.assertEqual(self.channel().attempt(), (0, None))
                self.assertIn("invalid", self.log.lines[-1])

    def run_channel(self, channel, timeout=20):
        result = []
        thread = threading.Thread(
            target=lambda: result.append(channel.run()), daemon=True
        )
        thread.start()
        thread.join(timeout)
        return result

    def test_a_stop_while_ssh_starts_ends_the_connection(self):
        channels = []

        def popen(*args, **kwargs):
            channels[0].close()
            process = subprocess.Popen(*args, **kwargs)
            self.addCleanup(process.kill)
            return process

        channels.append(self.channel(popen=popen))
        self.assertEqual(self.run_channel(channels[0], 10), [0])

    def test_a_stop_while_the_program_starts_is_no_failure(self):
        channel = self.channel()

        def attempt():
            channel.close()  # its "bye" arrives instead of "config"
            raise relay_channel.Fatal("the relay program refused")

        channel.attempt = attempt
        self.assertEqual(self.run_channel(channel), [0])


class HttpTest(test_relay_http.Base):
    def guess(self, peers):
        """Send wrong passwords at once; return how many were tried."""
        tried = []
        real = users.verify

        def verify(*args):
            tried.append(1)
            time.sleep(0.05)
            return real(*args)

        with mock.patch.object(users, "verify", verify):
            threads = [
                threading.Thread(
                    target=self.request,
                    args=("GET",),
                    kwargs={"user": "alice:no", "peer": peer},
                )
                for peer in peers
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        return len(tried)

    def test_guesses_sent_at_once_are_limited_like_others(self):
        self.assertEqual(self.guess(["10.0.0.9"] * 4), 1)
        self.clock.now += 700
        self.assertEqual(
            self.guess([f"10.0.7.{index}" for index in range(20)]), 10
        )

    def test_a_client_that_does_not_read_blocks_nobody(self):
        self.database.write_bytes(kdbx4_bytes(b"x" * (8 << 20)))
        token = base64.b64encode(USER.encode()).decode()
        with self.connect(test_relay_http.HTTPS, "10.0.0.7") as client:
            client.sendall(
                b"GET /vault/pass.kdbx HTTP/1.1\r\nHost: r\r\n"
                b"Authorization: Basic " + token.encode() + b"\r\n\r\n"
            )
            self.assertEqual(client.recv(4), b"HTTP")
            started = time.monotonic()
            status, _, _ = self.request("DELETE", user=USER)
            self.assertEqual(status, 204)
            self.assertLess(time.monotonic() - started, 5)

    def test_connections_made_at_once_are_not_refused(self):
        path = self.root / "idle.sock"
        server = relay_http.RelayServer(path, self.state)  # not accepting
        self.addCleanup(server.server_close)
        for _ in range(16):
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(client.close)
            client.setblocking(False)
            client.connect(str(path))

    def test_bad_lengths_are_answered(self):
        for length in ("-1", "9" * 5000):
            with self.subTest(length=length[:3]):
                status, _, _ = self.request(
                    "PUT",
                    headers={"Content-Length": length},
                    user=USER,
                )
                self.assertEqual(status, 400)

    def test_a_stalled_upload_leaves_a_trace(self):
        with mock.patch.object(relay_http.Handler, "timeout", 0.3):
            status, _, _ = self.request(
                "PUT",
                headers={"Content-Length": "100"},
                body=b"short",
                user=USER,
            )
        self.assertEqual(status, 408)
        self.assertTrue(any("408" in line for line in self.log.lines))

    def test_a_database_put_ends_the_wait_for_its_move(self):
        data = kdbx4_bytes(b"new")
        self.request("PUT", "/vault/pass.kdbx.tmp", body=data, user=USER)
        self.request("DELETE", user=USER)
        self.request("PUT", body=data, user=USER)
        self.assertIsNone(self.state.complete_interrupted_save(force=True))
        self.assertEqual(self.requests("MOVE"), [])

    def test_a_move_just_in_time_is_not_repeated(self):
        self.state.saves.done("PUT", "/vault/pass.kdbx.tmp", "", "alice")
        self.state.saves.done("DELETE", "/vault/pass.kdbx", "", "alice")
        result = []
        with self.state.operation_lock:
            thread = threading.Thread(
                target=lambda: result.append(
                    self.state.complete_interrupted_save(force=True)
                )
            )
            thread.start()
            time.sleep(0.2)
            self.state.saves.done(
                "MOVE", "/vault/pass.kdbx.tmp", "/vault/pass.kdbx", "alice"
            )
        thread.join(10)
        self.assertEqual(result, [None])
        self.assertEqual(self.requests("MOVE"), [])


class CommandsTest(test_relay_service.Base):
    def test_names_the_file_cannot_hold_are_refused(self):
        for name in ("a\x85b", "a\u2028b", "a\x9bb", "a\udce9"):
            with self.subTest(name=name):
                with self.assertRaises(users.UsersError):
                    users.add(self.users_file, name, "secret")
                self.assertEqual(list(users.load(self.users_file)), ["alice"])

    def test_a_password_that_is_not_text_is_refused(self):
        with self.assertRaises(users.UsersError) as caught:
            users.add(self.users_file, "bob", "caf\udce9")
        self.assertNotIn("udce9", str(caught.exception))
        self.assertTrue(caught.exception.__suppress_context__)

    def tls_check(self, config, **options):
        return next(
            (ok, message)
            for name, ok, message in doctor.relay_checks(config, **options)
            if name == "relay:office:tls"
        )

    @unittest.skipUnless(shutil.which("openssl"), "requires openssl")
    def test_doctor_reports_an_expired_certificate(self):
        ok, message = self.tls_check(
            self.load(), now=lambda: time.time() + 3 * 86400
        )
        self.assertFalse(ok)
        self.assertIn("has expired", message)

    @unittest.skipUnless(shutil.which("openssl"), "requires openssl")
    def test_a_key_with_a_passphrase_is_named(self):
        cert, key = self.certificate
        encrypted = self.root / "encrypted.key"
        subprocess.run(
            ["openssl", "pkey", "-in", key, "-aes256", "-passout", "stdin"]
            + ["-out", encrypted],
            input=b"synthetic\n",
            check=True,
            capture_output=True,
        )
        self.certificate = (cert, encrypted)
        self.addCleanup(vars(self).pop, "certificate")
        config = self.load()
        ok, message = self.tls_check(config)
        self.assertFalse(ok)
        self.assertIn("passphrase", message)
        with self.assertRaisesRegex(service.RelayError, "passphrase"):
            service.ssl_context(config.relays["office"])


if __name__ == "__main__":
    unittest.main()
