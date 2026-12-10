# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Tests for the relay's laptop server, credentials and daemon requests.

The tests play the relay program: they connect to the server's unix
socket, write a PROXY line and speak TLS or plain HTTP. The daemon is a
recording fake client, except where noted.
"""

import base64
import http.client as httpclient
import json
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from kp_sync.access_ops import AccessOperationError, access_paths
from kp_sync.config import load_config
from kp_sync.daemon.client import ClientError, DaemonRefused
from kp_sync.daemon.protocol import ProtocolError
from kp_sync.paths import ensure_run_dir
from kp_sync.relay import auth, daemon_ops, users
from kp_sync.relay import http as relay_http
from tests.fixtures import kdbx4_bytes

HTTPS, HTTP = 8443, 8080
PEER = "10.0.0.5"


def make_certificate(directory):
    """A throwaway self-signed certificate, or None without openssl."""
    if not shutil.which("openssl"):
        return None
    cert, key = directory / "cert.pem", directory / "key.pem"
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-nodes",
            "-subj",
            "/CN=localhost",
            "-days",
            "1",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    return cert, key


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeClient:
    """Records daemon requests; ``fail`` raises instead."""

    def __init__(self, directory):
        self.directory = directory
        self.requests = []
        self.fail = None
        self.events = None

    def request(self, command, **fields):
        self.requests.append((command, fields))
        if self.events is not None:
            self.events.append("daemon")
        if self.fail is not None:
            raise self.fail
        return {"action": "access"}


class Log:
    def __init__(self):
        self.lines = []

    def info(self, message, **_):
        self.lines.append("INFO: " + message)

    def error(self, message, **_):
        self.lines.append("ERROR: " + message)

    def debug(self, message, **_):
        self.lines.append("DEBUG: " + message)


class Base(unittest.TestCase):
    settings = {
        "https_port": HTTPS,
        "http_port": HTTP,
        "anonymous_get": "ask",
        "challenge_basic_auth": False,
        "challenge_window": 10,
        "reapprove_window": 0,
        "max_put_bytes": 1 << 20,
    }

    @classmethod
    def setUpClass(cls):
        cls.class_root = Path(tempfile.mkdtemp(prefix="relay-cert-"))
        cls.certificate = make_certificate(cls.class_root)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.class_root, True)

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="relay-http-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        runtime = self.root / "runtime"
        runtime.mkdir()
        config_path = self.root / "config.toml"
        config_path.write_text(
            f'hub = {json.dumps(str(self.root / "hub.kdbx"))}\n'
            '[access]\ndb_path = "/vault/pass.kdbx"\n',
            encoding="utf-8",
        )
        self.config = load_config(
            config_path,
            environ={"HOME": str(self.root), "XDG_RUNTIME_DIR": str(runtime)},
        )
        self.run_dir = ensure_run_dir(
            self.config.profile, xdg_runtime_dir=runtime
        )
        self.staging, self.database, _ = access_paths(
            self.config, self.run_dir
        )
        self.database.write_bytes(kdbx4_bytes(b"staged"))
        self.users_file = self.root / "users"
        self.users_file.write_text(
            "# relay users\nalice:"
            + users.hash_password("secret", iterations=1000)
            + "\n"
        )
        self.users_file.chmod(0o600)
        self.client = FakeClient(self.run_dir)
        self.clock = Clock()
        self.answers = []
        self.dialogs = []
        self.keys = []
        self.key_result = True
        self.log = Log()
        patcher = mock.patch.object(relay_http, "log", self.log)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.start_server(dict(self.settings))

    def start_server(self, settings):
        ssl_context = None
        if self.certificate:
            ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ssl_context.minimum_version = ssl.TLSVersion.TLSv1_2
            ssl_context.load_cert_chain(*map(str, self.certificate))
        self.state = relay_http.RelayState(
            self.config,
            "office",
            settings,
            self.client,
            ssl_context=ssl_context,
            users_file=self.users_file,
            confirm=self.confirm,
            deliver_key=self.deliver_key,
            notice=self.log.lines.append,
            clock=self.clock,
        )
        self.state.set_ports([HTTPS, HTTP])
        self.path = self.root / "http.sock"
        self.server = relay_http.RelayServer(self.path, self.state)
        thread = threading.Thread(
            target=self.server.serve_forever, args=(0.05,), daemon=True
        )
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def confirm(self, text):
        self.dialogs.append(text)
        return self.answers.pop(0) if self.answers else False

    def deliver_key(self):
        self.keys.append("key")
        if self.client.events is not None:
            self.client.events.append("key")
        return self.key_result

    def connect(self, port, peer):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(20)
        sock.connect(str(self.path))
        sock.sendall(f"PROXY TCP4 {peer} 10.0.0.1 50000 {port}\r\n".encode())
        if port == HTTPS:
            if not self.certificate:
                self.skipTest("requires openssl")
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            sock = context.wrap_socket(sock)
        return sock

    def request(
        self,
        method,
        path="/vault/pass.kdbx",
        *,
        headers=None,
        body=b"",
        port=HTTPS,
        peer=PEER,
        user=None,
    ):
        headers = dict(headers or {})
        if user is not None:
            token = base64.b64encode(user.encode()).decode()
            headers["Authorization"] = f"Basic {token}"
        if body or method == "PUT":
            headers.setdefault("Content-Length", str(len(body)))
        lines = [f"{method} {path} HTTP/1.1", "Host: relay"]
        lines += [f"{name}: {value}" for name, value in headers.items()]
        sock = self.connect(port, peer)
        with sock:
            sock.sendall(("\r\n".join(lines) + "\r\n\r\n").encode() + body)
            response = httpclient.HTTPResponse(sock)
            response.begin()
            data = response.read()
        return response.status, dict(response.getheaders()), data

    def requests(self, operation):
        return [
            fields
            for command, fields in self.client.requests
            if fields["operation"] == operation
        ]


class ProxyLineTest(unittest.TestCase):
    def test_valid_lines(self):
        self.assertEqual(
            relay_http.parse_proxy(
                b"PROXY TCP4 10.0.0.5 10.0.0.1 51000 8443\r\n", {8443}
            ),
            ("10.0.0.5", 51000, 8443),
        )
        self.assertEqual(
            relay_http.parse_proxy(
                b"PROXY TCP6 2001:DB8::0:1 2001:db8::2 1 8080\r\n", {8080}
            ),
            ("2001:db8::1", 1, 8080),
        )

    def test_invalid_lines(self):
        for line in (
            b"PROXY TCP4 10.0.0.5 10.0.0.1 51000 9999\r\n",
            b"PROXY TCP4 10.0.0.5 10.0.0.1 51000\r\n",
            b"PROXY UDP4 10.0.0.5 10.0.0.1 1 8443\r\n",
            b"PROXY TCP6 10.0.0.5 10.0.0.1 1 8443\r\n",
            b"PROXY TCP4 10.0.0.5 10.0.0.1 1 08443\r\n",
            b"PROXY TCP4 10.0.0.5 10.0.0.1 70000 8443\r\n",
            b"PROXY TCP4 10.0.0.256 10.0.0.1 1 8443\r\n",
            b"PROXY  TCP4 10.0.0.5 10.0.0.1 1 8443\r\n",
            b"PROXY TCP4 10.0.0.5 10.0.0.1 1 8443 x\r\n",
            b"proxy TCP4 10.0.0.5 10.0.0.1 1 8443\r\n",
            "PROXY TCP4 10.0.0.٥ 10.0.0.1 1 8443\r\n".encode(),
        ):
            with self.subTest(line=line):
                with self.assertRaises(relay_http.ProxyError):
                    relay_http.parse_proxy(line, {8443})

    def test_read_is_bounded(self):
        a, b = socket.socketpair()
        with a, b:
            a.sendall(b"P" * 200)
            with self.assertRaises(relay_http.ProxyError):
                relay_http.read_proxy_line(b)
        a, b = socket.socketpair()
        with a, b:
            a.sendall(b"PROXY TCP4 1.2.3.4 1.2.3.4 1 2\r\nGET")
            self.assertTrue(relay_http.read_proxy_line(b).endswith(b"2\r\n"))
            self.assertEqual(b.recv(3), b"GET")

    def test_paths(self):
        self.assertEqual(
            relay_http.virtual_path("/vault/./x/../pass%2Ekdbx?q=1"),
            "/vault/pass.kdbx",
        )
        self.assertEqual(
            relay_http.virtual_path("https://h:1//vault/pass.kdbx"),
            "/vault/pass.kdbx",
        )
        for bad in ("vault/pass.kdbx", "/vault/%00x", ""):
            with self.assertRaises(ValueError):
                relay_http.virtual_path(bad)


class ServerTest(Base):
    def test_bad_proxy_line_closes_without_reply(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(10)
        sock.connect(str(self.path))
        with sock:
            sock.sendall(b"PROXY TCP4 10.0.0.5 10.0.0.1 1 1234\r\nGET / HTTP")
            try:
                self.assertEqual(sock.recv(100), b"")
            except ConnectionResetError:
                pass  # closed with the request unread
        self.assertEqual(self.client.requests, [])

    def test_get_with_credentials(self):
        status, headers, body = self.request("GET", user="alice:secret")
        self.assertEqual(status, 200)
        self.assertEqual(body, self.database.read_bytes())
        self.assertEqual(headers["Content-Type"], "application/octet-stream")
        self.assertIn("no-store", headers["Cache-Control"])
        self.assertEqual(headers["Connection"], "close")
        self.assertEqual(self.dialogs, [])
        self.assertEqual(self.keys, ["key"])
        (fields,) = self.requests("GET")
        self.assertEqual(
            fields,
            {
                "wait": True,
                "ui": "gui",
                "operation": "GET",
                "db_path": "/vault/pass.kdbx",
                "file_path": "/vault/pass.kdbx",
                "peer_address": PEER,
                "identified_user": "alice",
            },
        )
        self.assertFalse(any("secret" in line for line in self.log.lines))

    def test_only_the_database_and_not_while_stopping(self):
        self.assertEqual(self.request("GET", "/vault/other")[0], 404)
        self.assertEqual(self.request("GET", "/pass.kdbx")[0], 404)
        self.state.stopping = True
        self.assertEqual(self.request("GET", user="alice:secret")[0], 503)
        # A save in progress still completes while stopping.
        self.assertEqual(
            self.request("DELETE", "/vault/pass.kdbx", user="alice:secret")[0],
            204,
        )
        self.assertEqual(self.client.requests[0][1]["operation"], "DELETE")

    def test_invalid_credentials_are_refused_and_back_off(self):
        self.answers = [True]
        status, _, body = self.request("GET", user="alice:wrong")
        self.assertEqual(status, 403)
        self.assertIn(b"invalid credentials", body)
        self.assertEqual(self.dialogs, [])
        self.assertEqual(self.requests("GET"), [])
        self.assertTrue(
            any(
                "invalid credentials" in line and "user alice" in line
                for line in self.log.lines
            )
        )
        self.assertFalse(any("wrong" in line for line in self.log.lines))
        # Backed off: every request of the peer gets 429, no dialog.
        status, _, body = self.request("GET")
        self.assertEqual(status, 429)
        self.assertIn(b"retry in 1 s", body)
        self.assertEqual(self.dialogs, [])
        # Afterwards a request without credentials reaches the dialog.
        self.clock.now += 2
        self.assertEqual(self.request("GET")[0], 200)
        self.assertEqual(len(self.dialogs), 1)
        self.assertIn("10.0.0.5 (address reported by", self.dialogs[0])
        self.assertIn("(relay office)", self.dialogs[0])

    def test_dialog_denial_and_no_display(self):
        self.answers = [None]
        self.assertEqual(self.request("GET")[0], 403)
        self.assertEqual(self.requests("GET"), [])
        self.assertEqual(self.keys, [])

    def test_credentialed_approval_is_not_cached(self):
        self.state.settings["reapprove_window"] = 60
        self.assertEqual(self.request("GET", user="alice:secret")[0], 200)
        self.answers = [False]
        self.assertEqual(self.request("GET")[0], 403)
        self.assertEqual(len(self.dialogs), 1)

    def test_reapproval_window(self):
        self.state.settings["reapprove_window"] = 60
        self.answers = [True]
        self.assertEqual(self.request("GET")[0], 200)
        self.assertEqual(self.request("GET")[0], 200)
        self.assertEqual(len(self.dialogs), 1)
        self.clock.now += 61
        self.assertEqual(self.request("GET")[0], 403)
        self.assertEqual(len(self.dialogs), 2)
        # A denial is never remembered as an approval.
        self.clock.now += 11
        self.answers = [False]
        self.assertEqual(self.request("GET")[0], 403)
        self.assertEqual(len(self.dialogs), 3)
        self.assertEqual(len(self.requests("GET")), 2)

    def test_challenge_once_per_window(self):
        self.state.settings["challenge_basic_auth"] = True
        status, headers, _ = self.request("GET")
        self.assertEqual(status, 401)
        self.assertEqual(headers["WWW-Authenticate"], 'Basic realm="kp-sync"')
        self.assertTrue(
            any("(GET without them)" in line for line in self.log.lines)
        )
        self.answers = [True]
        self.assertEqual(self.request("GET")[0], 200)
        self.assertEqual(len(self.dialogs), 1)
        # Never over HTTP.
        self.clock.now += 100
        self.answers = [True]
        self.assertEqual(
            self.request("GET", port=HTTP, peer="10.0.0.9")[0], 200
        )

    def test_anonymous_deny(self):
        self.state.settings["anonymous_get"] = "deny"
        self.assertEqual(self.request("GET")[0], 403)
        self.assertEqual(self.dialogs, [])
        self.assertEqual(self.request("GET", user="alice:secret")[0], 200)

    def test_http_never_takes_or_asks_for_credentials(self):
        with mock.patch.object(
            users, "verify", side_effect=AssertionError("checked")
        ):
            status, headers, body = self.request(
                "GET", port=HTTP, user="alice:secret"
            )
            self.assertEqual(status, 403)
            self.assertIn(b"use HTTPS", body)
            for method in ("PUT", "DELETE", "MOVE"):
                status, headers, _ = self.request(
                    method,
                    port=HTTP,
                    headers={"Destination": "/vault/pass.kdbx"},
                )
                self.assertEqual(status, 403)
                self.assertNotIn("WWW-Authenticate", headers)
        self.assertTrue(
            any(
                line.startswith("ERROR:") and "user alice" in line
                for line in self.log.lines
            )
        )
        self.assertFalse(any("secret" in line for line in self.log.lines))
        self.assertEqual(self.dialogs, [])
        self.answers = [True]
        self.assertEqual(self.request("GET", port=HTTP)[0], 200)

    def test_file_operations_need_credentials(self):
        status, headers, _ = self.request("PUT", body=b"x")
        self.assertEqual(status, 401)
        self.assertEqual(headers["WWW-Authenticate"], 'Basic realm="kp-sync"')
        # Logged: a client that cannot answer leaves a trace.
        self.assertTrue(
            any("(PUT without them)" in line for line in self.log.lines)
        )
        self.assertEqual(self.request("DELETE", user="alice:bad")[0], 403)
        self.assertEqual(self.request("DELETE", user="alice:secret")[0], 429)
        self.assertEqual(self.dialogs, [])
        self.assertEqual(self.client.requests, [])

    def test_put_delete_move(self):
        payload = kdbx4_bytes(b"upload")
        status, _, _ = self.request(
            "PUT", "/vault/pass.kdbx.tmp", body=payload, user="alice:secret"
        )
        self.assertEqual(status, 204)
        (fields,) = self.requests("PUT")
        upload = self.staging / f".kp-sync-upload-{fields['upload_id']}"
        self.assertEqual(upload.read_bytes(), payload)
        self.assertEqual(fields["file_path"], "/vault/pass.kdbx.tmp")
        self.assertEqual(fields["identified_user"], "alice")
        self.assertEqual(self.request("DELETE", user="alice:secret")[0], 204)
        status, _, _ = self.request(
            "MOVE",
            "/vault/pass.kdbx.tmp",
            headers={"Destination": "https://relay:8443/vault/pass.kdbx"},
            user="alice:secret",
        )
        self.assertEqual(status, 204)
        (move,) = self.requests("MOVE")
        self.assertEqual(move["destination"], "/vault/pass.kdbx")
        self.assertIsNone(self.state.saves.due(force=True))

    def test_file_operation_errors(self):
        user = "alice:secret"
        self.assertEqual(
            self.request("PUT", headers={"Content-Length": "x"}, user=user)[0],
            400,
        )
        self.assertEqual(
            self.request(
                "PUT", headers={"Content-Length": str(2 << 20)}, user=user
            )[0],
            413,
        )
        self.assertEqual(self.request("MOVE", user=user)[0], 400)
        self.assertEqual(
            self.request(
                "MOVE", headers={"Destination": "/etc/passwd"}, user=user
            )[0],
            404,
        )
        self.assertEqual(self.request("DELETE", "/etc/x", user=user)[0], 404)
        # In the directory, not the database or a sibling: access_ops.
        status, _, body = self.request("DELETE", "/vault/other.txt", user=user)
        self.assertEqual(status, 403)
        self.assertEqual(self.client.requests, [])
        self.assertEqual(self.request("HEAD", user=user)[0], 501)

    def test_put_without_length(self):
        sock = self.connect(HTTPS, PEER)
        token = base64.b64encode(b"alice:secret").decode()
        with sock:
            sock.sendall(
                b"PUT /vault/pass.kdbx.tmp HTTP/1.1\r\n"
                + f"Authorization: Basic {token}\r\n\r\n".encode()
            )
            response = httpclient.HTTPResponse(sock)
            response.begin()
            self.assertEqual(response.status, 411)

    def test_daemon_errors(self):
        for error, code in (
            (DaemonRefused("pre-sync pending"), 403),
            (ClientError("daemon connection lost"), 502),
            (ProtocolError("bad reply"), 502),
        ):
            with self.subTest(error=error):
                self.client.fail = error
                status, _, body = self.request("GET", user="alice:secret")
                self.assertEqual(status, code)
                self.assertIn(str(error).encode(), body)
        self.assertEqual(self.keys, [])
        # Staging a PUT can fail locally (a lock timeout, a full disk):
        # 503 and an ERROR, never a dropped connection.
        self.client.fail = TimeoutError("lock busy")
        status, _, _ = self.request("PUT", body=b"x", user="alice:secret")
        self.client.fail = None
        self.assertEqual(status, 503)
        self.assertTrue(
            any(
                line.startswith("ERROR:") and "lock busy" in line
                for line in self.log.lines
            )
        )
        self.database.unlink()
        self.assertEqual(self.request("GET", user="alice:secret")[0], 502)

    def test_key_is_delivered_after_the_daemon_and_before_the_body(self):
        self.client.events = []
        self.assertEqual(self.request("GET", user="alice:secret")[0], 200)
        self.assertEqual(self.client.events, ["daemon", "key"])
        self.key_result = False
        status, _, body = self.request("GET", user="alice:secret")
        self.assertEqual(status, 503)
        self.assertNotIn(self.database.read_bytes(), body)

    def test_without_key_file_no_delivery(self):
        self.state.deliver_key = None
        self.assertEqual(self.request("GET", user="alice:secret")[0], 200)
        self.assertEqual(self.keys, [])

    def test_global_bucket_of_failed_checks(self):
        for index in range(10):
            self.answers.append(False)
            self.request("GET", peer=f"10.0.1.{index}", user="alice:no")
            self.clock.now += 0.01
        status, _, _ = self.request("GET", peer="10.0.2.1")
        self.assertEqual(status, 429)
        dialogs = len(self.dialogs)
        self.assertEqual(
            self.request("GET", peer="10.0.2.2", user="alice:secret")[0], 429
        )
        self.assertEqual(len(self.dialogs), dialogs)
        self.clock.now += 61
        self.assertEqual(
            self.request("GET", peer="10.0.2.2", user="alice:secret")[0], 200
        )

    def test_one_dialog_per_peer_and_global_cooldowns(self):
        release = threading.Event()
        started = threading.Event()

        def slow(text):
            self.dialogs.append(text)
            started.set()
            release.wait(10)
            return False

        self.state.confirm = slow
        first = threading.Thread(target=self.request, args=("GET",))
        first.start()
        self.assertTrue(started.wait(10))
        status, _, body = self.request("GET")
        self.assertEqual(status, 403)
        self.assertIn(b"already pending", body)
        release.set()
        first.join(10)
        self.state.confirm = self.confirm
        # After a denial: the peer and, for 10 s, everyone else.
        self.assertEqual(self.request("GET")[0], 403)
        self.assertEqual(self.request("GET", peer="10.0.0.6")[0], 403)
        self.assertEqual(len(self.dialogs), 1)
        self.clock.now += 11
        for index in range(5):
            self.answers.append(True)
            self.assertEqual(
                self.request("GET", peer=f"10.0.3.{index}")[0], 200
            )
        self.assertEqual(len(self.dialogs), 6)
        status, _, body = self.request("GET", peer="10.0.4.1")
        self.assertEqual(status, 403)
        self.assertIn(b"too many approval requests", body)
        self.clock.now += 601
        self.answers.append(True)
        self.assertEqual(self.request("GET", peer="10.0.4.1")[0], 200)

    def test_interrupted_save_is_completed(self):
        user = "alice:secret"
        payload = kdbx4_bytes(b"upload")
        self.request("PUT", "/vault/pass.kdbx.tmp", body=payload, user=user)
        self.request("DELETE", user=user)
        self.assertIsNone(self.state.complete_interrupted_save())
        self.clock.now += 61
        self.assertTrue(self.state.complete_interrupted_save())
        (move,) = self.requests("MOVE")
        self.assertEqual(move["file_path"], "/vault/pass.kdbx.tmp")
        self.assertEqual(move["destination"], "/vault/pass.kdbx")
        self.assertEqual(move["identified_user"], "alice")
        self.assertIn(
            "INFO: relay office: completed an interrupted save",
            self.log.lines,
        )
        self.assertIsNone(self.state.complete_interrupted_save(force=True))

        # Refused: logged with the recovery, nothing else changed.
        self.request("DELETE", user=user)
        self.client.fail = DaemonRefused("not a KDBX file")
        self.assertFalse(self.state.complete_interrupted_save(force=True))
        self.assertTrue(
            any("restore --merge" in line for line in self.log.lines)
        )


class ClientErrorReplyTest(unittest.TestCase):
    def test_error_reply_raises_daemon_refused(self):
        from kp_sync.daemon.client import Client
        from kp_sync.daemon.protocol import Connection

        a, b = socket.socketpair()
        server, connection = Connection(a), Connection(b)

        def serve():
            server.receive()
            server.send({"type": "error", "message": "pre-sync pending"})
            server.close()

        threading.Thread(target=serve, daemon=True).start()
        config = mock.Mock(ui={"mode": "gui", "dialog_timeout": 5})
        client = Client.__new__(Client)
        client.config = config
        with (
            mock.patch.object(
                Client, "connect", return_value=connection, create=True
            ),
            mock.patch.object(Client, "_watch", lambda *a: None),
        ):
            with self.assertRaises(DaemonRefused) as caught:
                client._request_once(
                    "access-op", wait=True, ui="gui", activate=True
                )
        self.assertEqual(str(caught.exception), "pre-sync pending")
        self.assertIsInstance(caught.exception, ClientError)


class DaemonOpsTest(Base):
    def test_requests_keep_the_recorded_access_op_fields(self):
        # The fields kp-access's bridge sent (recorded before it was
        # removed): the daemon's access-op request is a name that never
        # changes, so the relay keeps sending exactly these.
        self.config.ui["mode"] = "auto"
        relay = FakeClient(self.run_dir)
        payload = kdbx4_bytes(b"upload")
        base = {"wait": True, "ui": "gui", "db_path": "/vault/pass.kdbx"}
        cases = [
            ("BEGIN", {}, {"peer_address": PEER}),
            (
                "GET",
                {"file_path": "/vault/pass.kdbx"},
                {"peer_address": PEER},
            ),
            (
                "PUT",
                {"file_path": "/vault/pass.kdbx.tmp"},
                {"peer_address": PEER, "identified_user": "alice"},
            ),
            (
                "DELETE",
                {"file_path": "/vault/pass.kdbx"},
                {"peer_address": PEER, "identified_user": "alice"},
            ),
            (
                "MOVE",
                {
                    "file_path": "/vault/pass.kdbx.tmp",
                    "destination": "/vault/pass.kdbx",
                },
                {"peer_address": PEER, "identified_user": "alice"},
            ),
            ("END", {}, {"peer_address": PEER}),
        ]
        for operation, paths, extra in cases:
            daemon_ops.perform(
                self.config,
                relay,
                operation=operation,
                payload=payload if operation == "PUT" else None,
                **paths,
                **extra,
            )
            command, fields = relay.requests[-1]
            self.assertEqual(command, "access-op")
            if operation == "PUT":
                upload = fields.pop("upload_id")
                self.assertRegex(upload, r"^[0-9a-f]{32}$")
                staged = self.staging / f".kp-sync-upload-{upload}"
                self.assertEqual(staged.read_bytes(), payload)
            self.assertEqual(
                fields,
                base | {"operation": operation} | paths | extra,
                operation,
            )

    def test_ui_is_never_a_terminal(self):
        for mode, expected in (
            ("auto", "gui"),
            ("tty", "gui"),
            ("gui", "gui"),
            ("none", "none"),
        ):
            self.config.ui["mode"] = mode
            self.assertEqual(daemon_ops.request_ui(self.config), expected)

    def test_upload_discarded_on_failure(self):
        self.client.fail = ClientError("lost")
        with self.assertRaises(ClientError):
            daemon_ops.perform(
                self.config,
                self.client,
                operation="PUT",
                file_path="/vault/pass.kdbx.tmp",
                identified_user="alice",
                payload=b"x",
            )
        self.assertEqual(
            [p.name for p in self.staging.iterdir()], ["pass.kdbx"]
        )
        with self.assertRaises(AccessOperationError):
            daemon_ops.perform(
                self.config,
                self.client,
                operation="DELETE",
                file_path="/vault/pass.kdbx",
            )


class UsersTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="relay-users-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.path = self.root / "relay" / "users"

    def test_add_verify_remove(self):
        users.add(self.path, "alice", "pässword")
        users.add(self.path, "bob", "other")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)
        known = users.load(self.path)
        self.assertEqual(sorted(known), ["alice", "bob"])
        self.assertTrue(users.verify(known, "alice", "pässword"))
        self.assertFalse(users.verify(known, "alice", "other"))
        self.assertFalse(users.verify(known, "carol", "other"))
        self.assertFalse(users.verify(known, "bad:name", "x"))
        self.assertTrue(known["alice"].startswith("pbkdf2_sha256$200000$"))
        self.assertNotIn("pässword", self.path.read_text())
        self.assertTrue(users.remove(self.path, "bob"))
        self.assertFalse(users.remove(self.path, "bob"))
        self.assertEqual(sorted(users.load(self.path)), ["alice"])
        for name in ("", "a:b", " a", "a ", "#a", "a\nb", "a\x7f", "x" * 257):
            with self.subTest(name=name):
                with self.assertRaises(users.UsersError):
                    users.add(self.path, name, "p")

    def test_kp_access_user_names_load(self):
        record = users.hash_password("pw", iterations=1000, salt=b"s" * 16)
        names = ["DOMAIN\\juan", "Juan Martín", "a b"]
        text = "".join(f"{name}:{record}\n" for name in names)
        known = users.parse(text)
        self.assertEqual(sorted(known), sorted(names))
        for name in names:
            self.assertTrue(users.verify(known, name, "pw"))

    def test_kp_access_format_and_errors(self):
        record = users.hash_password("pw", iterations=1000, salt=b"s" * 16)
        self.assertEqual(
            record,
            "pbkdf2_sha256$1000$"
            + (b"s" * 16).hex()
            + "$"
            + __import__("hashlib")
            .pbkdf2_hmac("sha256", b"pw", b"s" * 16, 1000)
            .hex(),
        )
        text = f"# comment\n\n  alice:{record}\n"
        self.assertTrue(users.verify(users.parse(text), "alice", "pw"))
        for bad in (
            "alice",
            f"alice:{record}\nalice:{record}",
            "alice:md5$1$00$00",
            "alice:pbkdf2_sha256$x$00$00",
            "alice:pbkdf2_sha256$1$0$00",
        ):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(users.UsersError, "line"):
                    users.parse(bad)

    def test_unsafe_file_is_refused(self):
        self.assertEqual(users.load(self.path), {})
        users.add(self.path, "alice", "pw")
        self.path.chmod(0o620)
        with self.assertRaisesRegex(users.UsersError, "writable"):
            users.load(self.path)
        link = self.root / "link"
        link.symlink_to(self.path)
        with self.assertRaisesRegex(users.UsersError, "regular"):
            users.load(link)


class BasicTest(unittest.TestCase):
    def test_parse(self):
        def header(text):
            return "Basic " + base64.b64encode(text.encode()).decode()

        self.assertEqual(auth.parse_basic(header("a:b:c")), ("a", "b:c"))
        self.assertEqual(auth.parse_basic(header("ñ:")), ("ñ", ""))
        self.assertEqual(auth.user_name(header("a:secret")), "a")
        for bad in (
            None,
            "",
            "Bearer x",
            "Basic",
            "Basic !!!",
            header("nocolon"),
            header(":nouser"),
            "Basic " + base64.b64encode(b"\xff:x").decode(),
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(auth.parse_basic(bad))

    def test_backoff_doubles_and_resets(self):
        clock = Clock()
        limits = auth.Limits(clock)
        for expected in (1, 2, 4, 8):
            limits.failure("p")
            self.assertEqual(limits.blocked("p"), expected)
            clock.now += expected
            self.assertEqual(limits.blocked("p"), 0)
        clock.now += 600
        limits.failure("p")
        self.assertEqual(limits.blocked("p"), 1)
        limits.success("p")
        self.assertEqual(limits.blocked("p"), 0)
        for _ in range(12):
            limits.failure("q")
            clock.now += 60
            limits.blocked("q")
        self.assertLessEqual(limits.blocked("q"), 60)


@unittest.skipUnless(shutil.which("openssl"), "requires openssl")
class EndToEndTest(Base):
    """Through the real relay program over loopback TCP."""

    def test_https_get_through_the_relay_program(self):
        from tests.test_relay_remote import Program

        key_dir = self.root / "share"
        program = Program(self)
        program.send(
            "config",
            socket=str(self.path),
            listen_address="127.0.0.1",
            ports=[0],
            allowed_hosts=["127.0.0.1"],
            key_dir=str(key_dir),
            key_name="pass.keyx",
            key_wait=60,
        )
        port = program.event("listening")["ports"][0]
        self.state.settings["http_port"] = 0
        self.state.set_ports([port])

        def deliver():
            program.send(
                "put-key", id=1, data=base64.b64encode(b"KEY").decode()
            )
            return program.event() == {"ev": "key-placed", "id": 1}

        self.state.deliver_key = deliver
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        connection = httpclient.HTTPSConnection(
            "127.0.0.1", port, context=context, timeout=20
        )
        token = base64.b64encode(b"alice:secret").decode()
        connection.request(
            "GET",
            "/vault/pass.kdbx",
            headers={"Authorization": f"Basic {token}"},
        )
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertEqual(response.read(), self.database.read_bytes())
        connection.close()
        self.assertEqual((key_dir / "pass.keyx").read_bytes(), b"KEY")
        (fields,) = self.requests("GET")
        self.assertEqual(fields["peer_address"], "127.0.0.1")
        program.send("bye")
        self.assertEqual(program.wait(), 0)
        self.assertFalse((key_dir / "pass.keyx").exists())


if __name__ == "__main__":
    unittest.main()
