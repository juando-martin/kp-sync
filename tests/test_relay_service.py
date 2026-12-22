# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Tests for the relay's channel, service, commands, config and doctor.

A fake ``ssh`` runs the remote command locally and creates the reverse
forward's unix socket as sshd would; one test uses a real ssh to an
isolated localhost sshd.
"""

import base64
import http.client as httpclient
import io
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from kp_sync import log
from kp_sync.access_ops import (
    AccessOperationError,
    create_upload,
    ACCESS_TTL_SECONDS,
    CLEANUP_PENDING,
    access_paths,
    apply_file_operation,
    clear_transit,
    mark_transit,
)
from kp_sync.config import ConfigError, load_config
from kp_sync.daemon.client import DaemonRefused
from kp_sync.paths import ensure_run_dir
from kp_sync.relay import channel as relay_channel
from kp_sync.relay import commands, doctor, service, settings, users
from tests import sshd_harness
from tests.fixtures import kdbx4_bytes
from tests.test_relay_http import make_certificate

FAKE_SSH = r"""
import os, socket, subprocess, sys, threading
argv = sys.argv[1:]
log = os.environ.get("FAKE_SSH_LOG")
if log:
    with open(log, "a") as handle:
        handle.write(repr(argv) + "\n")
remote, local = argv[argv.index("-R") + 1].rsplit(":", 1)
command = argv[argv.index("--") + 2]
if os.environ.get("FAKE_SSH_REFUSE_FORWARD"):
    sys.stderr.write("Error: remote port forwarding failed for listen path\n")
    sys.exit(255)
server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind(remote)
server.listen(16)

def pump(a, b):
    try:
        while True:
            data = a.recv(65536)
            if not data:
                break
            b.sendall(data)
    except OSError:
        pass
    try:
        b.shutdown(socket.SHUT_WR)
    except OSError:
        pass

pumps = []

def accept():
    while True:
        try:
            conn, _ = server.accept()
        except OSError:
            return
        up = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        up.connect(local)
        for args in ((conn, up), (up, conn)):
            thread = threading.Thread(target=pump, args=args, daemon=True)
            thread.start()
            pumps.append(thread)

threading.Thread(target=accept, daemon=True).start()
child = subprocess.Popen(["sh", "-c", command])
status = child.wait()
server.close()
# Like ssh, wait for the forwarded connections to close.
for thread in list(pumps):
    thread.join()
try:
    os.unlink(remote)
except OSError:
    pass
marker = os.environ.get("FAKE_SSH_EXITED")
if marker:
    open(marker, "w").close()
sys.exit(status)
"""


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class Log:
    """Records log lines; ``seen`` waits for one."""

    logged = staticmethod(log.logged)

    def __init__(self):
        self.lines = []
        self.changed = threading.Condition()

    def _add(self, line):
        with self.changed:
            self.lines.append(line)
            self.changed.notify_all()

    def info(self, message, **_):
        self._add("INFO: " + message)

    def detail(self, message, **_):
        self._add("INFO: " + message)

    def error(self, message, **_):
        self._add("ERROR: " + message)

    def debug(self, message, **_):
        self._add("DEBUG: " + message)

    def seen(self, text, timeout=20):
        deadline = time.monotonic() + timeout
        with self.changed:
            while not any(text in line for line in self.lines):
                left = deadline - time.monotonic()
                if left <= 0:
                    return False
                self.changed.wait(left)
            return True


class DaemonClient:
    """A fake daemon applying file operations as the daemon does."""

    def __init__(self, config, directory):
        self.config = config
        self.directory = directory
        self.requests = []
        self.hook = None

    def request(self, command, **fields):
        self.requests.append(fields)
        if self.hook is not None:
            self.hook(fields)
        operation = fields["operation"]
        if operation in {"PUT", "DELETE", "MOVE"}:
            apply_file_operation(
                self.config,
                self.directory,
                operation=operation,
                file_path=fields.get("file_path", ""),
                destination=fields.get("destination", ""),
                upload_id=fields.get("upload_id"),
            )
            database = self.config.access["db_path"]
            if operation == "DELETE" and fields["file_path"] == database:
                mark_transit(self.directory, now=time.time())
            if operation == "MOVE" and fields["destination"] == database:
                clear_transit(self.directory)
        return {"action": "access"}

    def operations(self):
        return [fields["operation"] for fields in self.requests]


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.class_root = Path(tempfile.mkdtemp(prefix="relay-svc-cert-"))
        cls.certificate = make_certificate(cls.class_root)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.class_root, True)

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="relay-svc-"))
        self.addCleanup(shutil.rmtree, self.root, True)
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        self.remote = self.root / "remote"
        self.remote.mkdir()
        self.key_file = self.root / "pass.keyx"
        self.key_file.write_bytes(b"KEY BYTES")
        self.users_file = self.root / "users"
        self.users_file.write_text(
            "alice:" + users.hash_password("secret", iterations=1000) + "\n"
        )
        self.users_file.chmod(0o600)
        self.fake_ssh = self.root / "ssh"
        self.fake_ssh.write_text(f"#!{sys.executable}\n" + FAKE_SSH)
        self.fake_ssh.chmod(0o700)
        self.ssh_log = self.root / "ssh.log"
        self.exited = self.root / "ssh-exited"
        environ = {
            "FAKE_SSH_LOG": str(self.ssh_log),
            "FAKE_SSH_EXITED": str(self.exited),
        }
        patcher = mock.patch.dict(os.environ, environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.port = free_port()
        self.log = Log()
        for module in (relay_channel, service, commands):
            patcher = mock.patch.object(module, "log", self.log)
            patcher.start()
            self.addCleanup(patcher.stop)
        from kp_sync.relay import http as relay_http

        patcher = mock.patch.object(relay_http, "log", self.log)
        patcher.start()
        self.addCleanup(patcher.stop)

    def load(self, relay="", key_file=True, top=""):
        cert, key = self.certificate or ("/nonexistent", "/nonexistent")
        text = (
            f'hub = {json.dumps(str(self.root / "hub.kdbx"))}\n'
            + (
                f"key_file = {json.dumps(str(self.key_file))}\n"
                if key_file
                else "key_file = false\n"
            )
            + top
            + '[access]\ndb_path = "/vault/pass.kdbx"\n'
            + "[relays.office]\n"
            + 'host = "intermediary"\n'
            + f"https_port = {self.port}\n"
            + 'listen_address = "127.0.0.1"\n'
            + 'allowed_hosts = ["127.0.0.1"]\n'
            + f'key_dir = "{self.remote}/keys"\n'
            + 'key_name = "pass.keyx"\n'
            + f"tls_cert = {json.dumps(str(cert))}\n"
            + f"tls_key = {json.dumps(str(key))}\n"
            + f"users_file = {json.dumps(str(self.users_file))}\n"
            + relay
        )
        path = self.root / "config.toml"
        path.write_text(text)
        return load_config(
            path,
            environ={
                "HOME": str(self.root),
                "XDG_RUNTIME_DIR": str(self.runtime),
            },
        )


class SettingsTest(Base):
    def test_defaults_and_paths(self):
        config = self.load()
        office = config.relays["office"]
        self.assertEqual(office["http_port"], 0)
        self.assertEqual(office["remote_python"], "python3")
        self.assertEqual(office["key_wait"], 180)
        self.assertEqual(office["anonymous_get"], "ask")
        self.assertIs(office["challenge_basic_auth"], True)
        self.assertEqual(office["reapprove_window"], 0)
        self.assertEqual(office["users_file"], self.users_file)
        path = self.root / "x.toml"
        path.write_text(
            'key_file = false\n[access]\ndb_path = "/v/p.kdbx"\n'
            '[relays.r]\nhost = "h"\nallowed_hosts = ["*"]\n'
            'tls_key = "~/k"\n'
        )
        relay = load_config(
            path,
            environ={
                "HOME": str(self.root),
                "XDG_RUNTIME_DIR": str(self.runtime),
            },
        ).relays["r"]
        directory = self.root / ".config" / "kp-sync" / "relay"
        self.assertEqual(relay["tls_cert"], directory / "r.crt")
        self.assertEqual(relay["tls_key"], self.root / "k")
        self.assertEqual(relay["users_file"], directory / "users")

    def test_invalid_tables(self):
        cases = [
            'host = "-oProxyCommand=x"\n',
            'remote_python = "python3 -c x"\n',
            'listen_address = "example.com"\n',
            "https_port = 80\n",
            "https_port = 0\n",
            "http_port = 8443\n",
            'https_port = 0\nhttp_port = 8080\nanonymous_get = "deny"\n',
            'anonymous_get = "maybe"\n',
            'allowed_hosts = ["bad entry"]\n',
            "allowed_hosts = []\n",
            'key_dir = "relative"\n',
            'key_name = "../x"\n',
            "reapprove_window = -1\n",
            "challenge_basic_auth = 1\n",
            'unknown = "x"\n',
        ]
        for extra in cases:
            with self.subTest(extra=extra):
                with self.assertRaises(ConfigError):
                    self._load_overriding(extra)
        # Without a key file, key_dir and key_name are not needed.
        path = self.root / "nokey.toml"
        path.write_text(
            'key_file = false\n[access]\ndb_path = "/v/p.kdbx"\n'
            '[relays.r]\nhost = "h"\nallowed_hosts = ["*"]\n'
        )
        load_config(path, environ=self.environ())
        path.write_text(
            'key_file = false\n[relays.r]\nhost = "h"\nallowed_hosts = ["*"]\n'
        )
        with self.assertRaisesRegex(ConfigError, "db_path"):
            load_config(path, environ=self.environ())

    def environ(self):
        return {"HOME": str(self.root), "XDG_RUNTIME_DIR": str(self.runtime)}

    def _load_overriding(self, extra):
        # A later key replaces the earlier one only through this table.
        base = {
            "host": '"intermediary"',
            "allowed_hosts": '["127.0.0.1"]',
            "key_dir": '"/srv/keys"',
            "key_name": '"pass.keyx"',
        }
        for line in extra.strip().splitlines():
            key, value = line.split(" = ", 1)
            base[key] = value
        body = "".join(f"{k} = {v}\n" for k, v in base.items())
        path = self.root / "invalid.toml"
        path.write_text(
            f"key_file = {json.dumps(str(self.key_file))}\n"
            '[access]\ndb_path = "/v/p.kdbx"\n[relays.r]\n' + body
        )
        return load_config(path, environ=self.environ())


class ServicesTest(Base):
    def test_unit_properties(self):
        from kp_sync import services

        config = self.load(top="[ui]\ndialog_timeout = 120\n")
        calls = []

        def runner(argv, **kwargs):
            calls.append(argv)
            if argv[:3] == ["systemctl", "--user", "is-active"]:
                return mock.Mock(returncode=3, stdout="inactive\n", stderr="")
            return mock.Mock(returncode=0, stdout="", stderr="")

        with mock.patch(
            "kp_sync.sessions.session.kp_sync_executable",
            return_value="/bin/kp-sync",
        ):
            services.manage_service(
                config, "start", "relay", "office", runner=runner
            )
        run = next(argv for argv in calls if argv[0] == "systemd-run")
        self.assertIn("--property=TimeoutStopSec=220", run)
        self.assertIn("--property=After=kp-sync.service", run)
        self.assertIn("--property=StandardInput=null", run)
        self.assertEqual(run[-3:], ["service-run", "relay", "office"])
        self.assertTrue(
            any(a.startswith("--unit=kp-sync-relay-") for a in run)
        )

    def test_upgrade_refuses_while_a_relay_runs(self):
        import fcntl

        from kp_sync import upgrade

        config = self.load()
        directory = ensure_run_dir(None, xdg_runtime_dir=self.runtime)
        with mock.patch.dict(
            os.environ, {"XDG_RUNTIME_DIR": str(self.runtime)}
        ):
            with (
                mock.patch.object(upgrade, "running_apps", return_value=[]),
                mock.patch.object(
                    upgrade, "keepassxc_on_dbus", return_value=False
                ),
                mock.patch.object(upgrade, "SystemdUser") as systemd,
            ):
                systemd.return_value.active_units.return_value = []
                self.assertEqual(upgrade.use_refusals(config, {}), [])
                fd = os.open(directory / "relay.lock", os.O_RDWR | os.O_CREAT)
                self.addCleanup(os.close, fd)
                fcntl.flock(fd, fcntl.LOCK_EX)
                # post-install's check (use_refusals) and upgrade's.
                used = upgrade.use_refusals(config, {})
                with mock.patch.object(
                    upgrade, "read_status", return_value={}
                ):
                    reasons = upgrade.refusals(config, directory, stopped=True)
        self.assertTrue(any("a relay is running" in r for r in used))
        self.assertTrue(any("a relay is running" in r for r in reasons))

    def test_another_profiles_relay_does_not_hold_this_daemon(self):
        # A settings change restarts only this profile's daemon: the
        # relay of another profile keeps working through its own.
        import fcntl

        from kp_sync import upgrade

        config = self.load()
        other = ensure_run_dir("other", xdg_runtime_dir=self.runtime)
        with mock.patch.dict(
            os.environ, {"XDG_RUNTIME_DIR": str(self.runtime)}
        ):
            fd = os.open(other / "relay.lock", os.O_RDWR | os.O_CREAT)
            self.addCleanup(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX)
            with (
                mock.patch.object(upgrade, "running_apps", return_value=[]),
                mock.patch.object(
                    upgrade, "keepassxc_on_dbus", return_value=False
                ),
                mock.patch.object(upgrade, "SystemdUser") as systemd,
            ):
                systemd.return_value.active_units.return_value = [
                    "kp-sync-access-owner-profile-other-office.service"
                ]
                own = upgrade.use_refusals(config, {}, every_profile=False)
                every = upgrade.use_refusals(config, {})
        self.assertEqual(own, [])
        self.assertTrue(any("a relay is running" in r for r in every))
        self.assertTrue(any("kp-access owner" in r for r in every))


class ServeBase(Base):
    """``run_relay`` with the fake ssh and a fake daemon."""

    def start_relay(self, config=None, *, save_wait=5, client=None):
        if not self.certificate:
            self.skipTest("requires openssl")
        self.config = config or self.load()
        self.run_dir = ensure_run_dir(None, xdg_runtime_dir=self.runtime)
        self.staging, self.database, _ = access_paths(
            self.config, self.run_dir
        )
        if not self.database.exists() and not any(self.staging.iterdir()):
            self.database.write_bytes(kdbx4_bytes(b"staged"))
        self.client = client or DaemonClient(self.config, self.run_dir)
        self.stop = threading.Event()
        self.result = {}
        options = {
            "ssh_prefix": [str(self.fake_ssh)],
            "remote_dir": str(self.remote),
            "backoff": (0.2,),
        }

        def run():
            self.result["status"] = service.run_relay(
                self.config,
                "office",
                client=self.client,
                stop=self.stop,
                install_signals=False,
                units=lambda pattern: [],
                confirm=lambda text: True,
                notice=self.log.info,
                channel_options=options,
                save_wait=save_wait,
                poll=0.1,
            )

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        self.addCleanup(self.finish)

    def finish(self):
        self.stop.set()
        self.thread.join(60)

    def listening(self):
        self.assertTrue(self.log.seen("listening on"), self.log.lines)

    def https(
        self,
        method,
        path="/vault/pass.kdbx",
        body=None,
        headers=None,
        user="alice:secret",
    ):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        connection = httpclient.HTTPSConnection(
            "127.0.0.1", self.port, context=context, timeout=30
        )
        headers = dict(headers or {})
        if user:
            token = base64.b64encode(user.encode()).decode()
            headers["Authorization"] = f"Basic {token}"
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response.status, data


class ServeTest(ServeBase):
    def test_a_failed_channel_stops_the_relay(self):
        with mock.patch.object(
            service.Channel, "run", side_effect=TypeError("bad event")
        ):
            self.start_relay()
            self.thread.join(30)
        self.assertFalse(self.thread.is_alive())
        self.assertEqual(self.result["status"], 1)
        self.assertTrue(self.log.seen("ssh channel failed: TypeError"))
        self.assertEqual(self.client.operations(), ["BEGIN", "END"])

    def test_a_start_clears_what_a_killed_relay_left(self):
        config = self.load()
        run_dir = ensure_run_dir(None, xdg_runtime_dir=self.runtime)
        create_upload(config, run_dir, b"cut short")
        with mock.patch.object(service.Channel, "run", return_value=0):
            self.start_relay(config)
            self.assertTrue(self.log.seen("cleared 1 request"))
            self.finish()
        self.assertEqual(list(self.staging.iterdir()), [])

    def test_refusals_are_recorded_for_the_page(self):
        # PLAN 40: the channel's refusals land in the profile's runtime
        # directory, under the relay's name.
        from kp_sync.relay import refusals

        def run(channel):
            channel.on_refused("192.0.2.7")
            return 0

        with mock.patch.object(
            service.Channel, "run", autospec=True, side_effect=run
        ):
            self.start_relay()
            self.thread.join(30)
        self.assertEqual(
            [item["peer"] for item in refusals.recent(self.run_dir, "office")],
            ["192.0.2.7"],
        )

    def test_start_serve_and_stop_in_order(self):
        channels = []

        class Recorded(service.Channel):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                channels.append(self)

        patcher = mock.patch.object(service, "Channel", Recorded)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.start_relay()
        self.listening()
        # PLAN 39: a listening relay program counts as reached.
        self.assertTrue(channels[0].listened)
        argv = eval(self.ssh_log.read_text().splitlines()[0])
        for option in (
            "ControlPath=none",
            "ForwardAgent=no",
            "ForwardX11=no",
            "BatchMode=yes",
            "ExitOnForwardFailure=yes",
        ):
            self.assertIn(option, argv)
        # ssh gives up (and says why) before the bootstrap kills it.
        timeout = next(o for o in argv if o.startswith("ConnectTimeout="))
        self.assertLess(
            int(timeout.split("=")[1]), relay_channel.BOOTSTRAP_TIMEOUT
        )
        self.assertEqual(argv[argv.index("--") + 1], "intermediary")
        self.assertEqual(self.client.operations(), ["BEGIN"])
        status, data = self.https("GET")
        self.assertEqual(status, 200)
        self.assertEqual(data, self.database.read_bytes())
        self.assertEqual(
            (self.remote / "keys" / "pass.keyx").read_bytes(), b"KEY BYTES"
        )

        def at_end(fields):
            if fields["operation"] == "END":
                self.assertTrue(self.exited.exists())

        self.client.hook = at_end
        self.stop.set()
        self.thread.join(60)
        self.assertEqual(self.result["status"], 0)
        self.assertEqual(self.client.operations(), ["BEGIN", "GET", "END"])
        self.assertFalse((self.remote / "keys" / "pass.keyx").exists())
        self.assertFalse((self.run_dir / "relay" / "http.sock").exists())

    def test_stop_in_the_middle_of_a_save_finishes_it(self):
        self.start_relay()
        self.listening()
        payload = kdbx4_bytes(b"windows save")
        self.assertEqual(
            self.https("PUT", "/vault/pass.kdbx.tmp", body=payload)[0], 204
        )
        self.stop.set()
        self.assertTrue(self.log.seen("stopping"))
        self.assertEqual(self.https("GET")[0], 503)
        self.assertEqual(self.https("DELETE")[0], 204)
        self.assertEqual(
            self.https(
                "MOVE",
                "/vault/pass.kdbx.tmp",
                headers={"Destination": "/vault/pass.kdbx"},
            )[0],
            204,
        )
        self.thread.join(60)
        self.assertEqual(
            self.client.operations(),
            ["BEGIN", "PUT", "DELETE", "MOVE", "END"],
        )
        self.assertEqual(self.database.read_bytes(), payload)
        self.assertTrue(
            self.log.seen("saved the database from 127.0.0.1 (alice)")
        )

    def test_a_save_never_finished_is_left_to_end(self):
        self.start_relay(save_wait=1)
        self.listening()
        payload = kdbx4_bytes(b"windows save")
        self.https("PUT", "/vault/pass.kdbx.tmp", body=payload)
        self.stop.set()
        self.thread.join(60)
        self.assertTrue(self.log.seen("a save is still unfinished"))
        self.assertEqual(self.client.operations()[-1], "END")
        self.assertEqual(
            (self.staging / "pass.kdbx.tmp").read_bytes(), payload
        )

    def test_a_cut_save_is_completed_at_stop(self):
        self.start_relay()
        self.listening()
        payload = kdbx4_bytes(b"windows save")
        self.https("PUT", "/vault/pass.kdbx.tmp", body=payload)
        self.https("DELETE")
        self.stop.set()
        self.thread.join(60)
        self.assertEqual(
            self.client.operations(),
            ["BEGIN", "PUT", "DELETE", "MOVE", "END"],
        )
        self.assertEqual(self.client.requests[3]["identified_user"], "alice")
        self.assertEqual(self.database.read_bytes(), payload)
        self.assertTrue(self.log.seen("completed an interrupted save"))

    def test_reconnects_and_supersedes(self):
        self.start_relay()
        self.listening()
        first = eval(self.ssh_log.read_text().splitlines()[0])
        # Kill the fake ssh and what it runs, as a lost connection
        # would end them: the channel reconnects.
        for pid in self.ssh_processes():
            os.kill(pid, 9)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            listening = sum("listening on" in line for line in self.log.lines)
            if listening >= 2:
                break
            time.sleep(0.1)
        self.assertGreaterEqual(listening, 2, self.log.lines)
        second = eval(self.ssh_log.read_text().splitlines()[1])
        self.assertNotEqual(
            first[first.index("-R") + 1], second[second.index("-R") + 1]
        )
        self.assertEqual(self.https("GET")[0], 200)

    def ssh_processes(self):
        parents, found = {}, []
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                argv = (entry / "cmdline").read_bytes().split(b"\0")
                stat = (entry / "stat").read_text()
            except OSError:
                continue
            parents[int(entry.name)] = int(stat.rsplit(")", 1)[1].split()[1])
            if len(argv) > 1 and argv[1] == str(self.fake_ssh).encode():
                found.append(int(entry.name))
        result = list(found)
        while True:
            more = [
                pid
                for pid, parent in parents.items()
                if parent in result and pid not in result
            ]
            if not more:
                return result
            result += more

    def test_lock_and_access_owner_refusals(self):
        self.start_relay()
        self.listening()
        status = service.run_relay(
            self.config,
            "office",
            client=self.client,
            install_signals=False,
            units=lambda pattern: [],
        )
        self.assertEqual(status, 1)
        self.assertTrue(self.log.seen("another relay of this profile"))
        self.stop.set()
        self.thread.join(60)
        status = service.run_relay(
            self.config,
            "office",
            client=self.client,
            install_signals=False,
            # A unit of this profile, as the glob asked for.
            units=lambda pattern: [pattern.replace("*", "x")],
        )
        self.assertEqual(status, 1)
        self.assertTrue(self.log.seen("kp-access owner of this profile"))

    def test_start_completes_a_cut_save_before_begin(self):
        config = self.load()
        self.run_dir = ensure_run_dir(None, xdg_runtime_dir=self.runtime)
        staging, database, _ = access_paths(config, self.run_dir)
        payload = kdbx4_bytes(b"newer windows save")
        (staging / "pass.kdbx.tmp").write_bytes(payload)
        self.start_relay(config)
        self.listening()
        self.assertEqual(self.client.operations()[:2], ["MOVE", "BEGIN"])
        self.assertEqual(
            self.client.requests[0]["identified_user"], "relay-recovery"
        )
        self.assertEqual(database.read_bytes(), payload)
        self.assertEqual(self.https("GET")[1], payload)

    def test_too_old_remote_python_stops_with_end(self):
        old = self.root / "python2"
        old.write_text(
            "#!/bin/sh\necho '  SyntaxError: invalid syntax' >&2\nexit 1\n"
        )
        old.chmod(0o700)
        config = self.load(relay=f'remote_python = "{old}"\n')
        self.start_relay(config)
        self.thread.join(60)
        self.assertEqual(self.result["status"], 1)
        self.assertTrue(self.log.seen("older than 3.7"))
        self.assertTrue(self.log.seen("remote_python in [relays.office]"))
        self.assertEqual(self.client.operations(), ["BEGIN", "END"])

    def test_a_missing_remote_python_names_the_setting(self):
        missing = self.root / "no-such" / "python3.12"
        config = self.load(relay=f'remote_python = "{missing}"\n')
        self.start_relay(config)
        self.thread.join(60)
        self.assertEqual(self.result["status"], 1)
        self.assertTrue(self.log.seen("remote_python in [relays.office]"))
        out = io.StringIO()
        status = commands.check_command(
            config,
            "office",
            ssh_prefix=[str(self.fake_ssh)],
            remote_dir=str(self.remote),
            out=out,
        )
        self.assertEqual(status, 1)
        self.assertIn("connection: ERROR", out.getvalue())
        self.assertIn("remote_python in [relays.office]", out.getvalue())


class BeginTest(unittest.TestCase):
    """BEGIN waits for the previous relay's cleanup, and only for it."""

    def begin(self, errors, wait=60):
        calls = []

        def perform(config, client, *, operation):
            calls.append(operation)
            if errors:
                raise errors.pop(0)

        stop = threading.Event()
        with (
            mock.patch.object(
                service.daemon_ops, "perform", side_effect=perform
            ),
            mock.patch.object(service, "BEGIN_RETRY", 0.01),
        ):
            service._begin(None, None, "office", stop, wait)
        return calls

    def test_retries_while_the_cleanup_is_pending(self):
        pending = DaemonRefused(f"{CLEANUP_PENDING}; retry later")
        with mock.patch.object(service.log, "info") as info:
            calls = self.begin([pending, pending])
        self.assertEqual(calls, ["BEGIN"] * 3)
        info.assert_called_once()
        self.assertIn("previous relay's cleanup", info.call_args.args[0])

    def test_other_refusals_and_a_long_wait_fail(self):
        with self.assertRaises(DaemonRefused):
            self.begin([DaemonRefused("the relay's pre-sync is pending")])
        pending = DaemonRefused(CLEANUP_PENDING)
        with self.assertRaises(DaemonRefused):
            self.begin([pending] * 1000, wait=0.05)


class NoticeTest(Base):
    def test_notice_is_a_notification_not_a_dialog(self):
        config = self.load()
        with (
            mock.patch(
                "kp_sync.daemon.apps.notify_user",
                autospec=True,
                return_value=True,
            ) as notify,
            mock.patch(
                "kp_sync.ui.factory.create_ui", autospec=True
            ) as create_ui,
        ):
            service._desktop_notice(config)("completed")
        notify.assert_called_once_with("completed")
        create_ui.assert_not_called()
        quiet = self.load(top="[ui]\nnotify = false\n")
        with mock.patch(
            "kp_sync.daemon.apps.notify_user", autospec=True
        ) as notify:
            service._desktop_notice(quiet)("completed")
        notify.assert_not_called()

    def test_approval_asks_the_gui_with_the_relay_timeout(self):
        config = self.load()
        settings_ = dict(config.relays["office"], approve_timeout=7)
        confirm = service._confirm(config, settings_)
        with (
            mock.patch.dict(os.environ, {"DISPLAY": ":9"}),
            mock.patch(
                "kp_sync.ui.factory.create_ui", autospec=True
            ) as create_ui,
        ):
            create_ui.return_value.confirm.return_value = True
            self.assertIs(confirm("Allow?"), True)
        create_ui.assert_called_once_with(
            "gui", timeout=7, gui=config.ui["gui"]
        )
        create_ui.return_value.confirm.assert_called_once_with("Allow?")
        with (
            mock.patch.dict(
                os.environ, {"DISPLAY": "", "WAYLAND_DISPLAY": ""}
            ),
            mock.patch(
                "kp_sync.ui.factory.create_ui", autospec=True
            ) as create_ui,
        ):
            self.assertIsNone(confirm("Allow?"))
        create_ui.assert_not_called()


class BindErrorTest(Base):
    def test_persistent_bind_error_is_reported_once(self):
        config = self.load()
        settings_ = config.relays["office"]
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", self.port))
            taken.listen(1)
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            local = self.root / "local.sock"
            server.bind(str(local))
            server.listen(1)
            self.addCleanup(server.close)
            channel = relay_channel.Channel(
                "office",
                settings_,
                local,
                key=None,
                ssh_prefix=[str(self.fake_ssh)],
                remote_dir=str(self.remote),
                backoff=(0.1,),
            )
            with mock.patch.object(relay_channel, "BIND_ERROR_AFTER", 1):
                thread = threading.Thread(target=channel.run, daemon=True)
                thread.start()
                self.assertTrue(self.log.seen("is in use by another program"))
                channel.close()
                thread.join(30)
        errors = [x for x in self.log.lines if "in use by another" in x]
        self.assertEqual(len(errors), 1)


class RecoveryTest(Base):
    """The start-time completion of a cut save, with the real daemon."""

    def controller(self, config):
        from kp_sync.daemon.server import Controller
        from kp_sync.engine import SyncResult

        class Engine:
            def sync(self, *, dry_run=False):
                return SyncResult(
                    current=None, action="unchanged", classifications={}
                )

        with mock.patch.dict(
            os.environ, {"XDG_RUNTIME_DIR": str(self.runtime)}
        ):
            controller = Controller(
                config, engine_factory=lambda _ui: Engine()
            )
        self.addCleanup(controller.watch.close)
        self.addCleanup(lambda: controller.pool.shutdown(wait=True))
        self.addCleanup(lambda: controller.requests.shutdown(wait=True))

        class Client:
            directory = controller.directory

            def request(self, command, *, wait, ui, **fields):
                return controller.handle(
                    {"command": command, "ui": "none", **fields}
                )

        return Client()

    def test_cut_save_is_moved_before_begin(self):
        config = self.load()
        client = self.controller(config)
        staging, database, _ = access_paths(config, client.directory)
        (self.root / "hub.kdbx").write_bytes(kdbx4_bytes(b"older hub"))
        payload = kdbx4_bytes(b"newer windows save")
        (staging / "pass.kdbx.tmp").write_bytes(payload)
        (staging / "pass.kdbx.tmp").chmod(0o600)
        mark_transit(
            client.directory, now=time.time() - ACCESS_TTL_SECONDS - 5
        )
        self.assertTrue(service.recover_interrupted_save(config, client))
        self.assertEqual(database.read_bytes(), payload)
        self.assertFalse((staging / "pass.kdbx.tmp").exists())
        self.assertFalse(service.recover_interrupted_save(config, client))

    def test_a_killed_relays_upload_blocks_end_until_cleared(self):
        config = self.load()
        client = self.controller(config)
        staging, database, _ = access_paths(config, client.directory)
        (self.root / "hub.kdbx").write_bytes(kdbx4_bytes(b"hub"))
        payload = kdbx4_bytes(b"cut request")
        service.daemon_ops.perform(config, client, operation="BEGIN")
        identifier = create_upload(config, client.directory, payload)
        with self.assertRaisesRegex(AccessOperationError, identifier):
            service.daemon_ops.perform(config, client, operation="END")
        service.clear_abandoned(config, client.directory)
        service.daemon_ops.perform(config, client, operation="END")
        self.assertFalse(staging.exists())
        self.assertIn(
            payload,
            [
                item.read_bytes()
                for item in (client.directory / "backups").iterdir()
            ],
        )

    def test_invalid_or_ambiguous_uploads_stop_the_start(self):
        config = self.load()
        client = self.controller(config)
        staging, database, _ = access_paths(config, client.directory)
        (staging / "pass.kdbx.tmp").write_bytes(b"not a database")
        with self.assertRaisesRegex(service.RelayError, "restore --merge"):
            service.recover_interrupted_save(config, client)
        self.assertEqual(
            (staging / "pass.kdbx.tmp").read_bytes(), b"not a database"
        )
        self.assertFalse(database.exists())
        (staging / "pass.kdbx.old").write_bytes(b"x")
        with self.assertRaisesRegex(service.RelayError, "several"):
            service.recover_interrupted_save(config, client)


class CommandsTest(Base):
    def test_users_round_trip(self):
        config = self.load()
        path = self.root / "relay" / "users.ini"
        answers = iter(["pw", "pw", "a", "b"])

        def ask(prompt):
            return next(answers)

        self.assertEqual(
            commands.users_command(config, "add", "bob", path, ask=ask), 0
        )
        self.assertEqual(
            commands.users_command(config, "add", "eve", path, ask=ask), 1
        )
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            self.assertEqual(
                commands.users_command(config, "list", file=path), 0
            )
        self.assertEqual(out.getvalue(), "bob\n")
        self.assertTrue(users.verify(users.load(path), "bob", "pw"))
        self.assertEqual(
            commands.users_command(config, "remove", "bob", path), 0
        )
        self.assertEqual(
            commands.users_command(config, "remove", "bob", path), 1
        )

    def test_users_file_of_a_chosen_relay(self):
        second = (
            '[relays.home]\nhost = "h"\nallowed_hosts = ["*"]\n'
            'key_dir = "/k"\nkey_name = "k"\n'
        )
        config = self.load(relay=second)
        own = config.relays["home"]["users_file"]
        self.assertNotEqual(own, self.users_file)
        with self.assertRaisesRegex(users.UsersError, "--relay NAME"):
            commands.users_file(config)
        self.assertEqual(commands.users_file(config, "home"), own)
        self.assertEqual(
            commands.users_file(config, "office"), self.users_file
        )
        with self.assertRaisesRegex(users.UsersError, "no configured"):
            commands.users_file(config, "other")
        answers = iter(["pw", "pw"])
        self.assertEqual(
            commands.users_command(
                config, "add", "bob", relay="home", ask=lambda _: next(answers)
            ),
            0,
        )
        self.assertEqual(list(users.load(own)), ["bob"])
        self.assertEqual(commands.users_command(config, "list"), 1)

    @unittest.skipUnless(shutil.which("openssl"), "requires openssl")
    def test_cert(self):
        cert, key = (
            self.root / "relay" / "c.crt",
            self.root / "relay" / "c.key",
        )
        config = self.load(relay="")
        config.relays["office"]["tls_cert"] = cert
        config.relays["office"]["tls_key"] = key
        self.assertEqual(
            commands.cert_command(config, "office", "relay.example", days=2), 0
        )
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(cert), str(key))
        before = cert.read_bytes()
        self.assertEqual(
            commands.cert_command(config, "office", "relay.example"), 1
        )
        self.assertEqual(cert.read_bytes(), before)
        self.assertEqual(
            commands.cert_command(
                config, "office", "10.0.0.1", days=2, force=True
            ),
            0,
        )
        self.assertNotEqual(cert.read_bytes(), before)
        self.assertEqual(commands.cert_command(config, "office", "-bad"), 1)

    @unittest.skipUnless(shutil.which("openssl"), "requires openssl")
    def test_cert_import(self):
        source = self.root / "kp-access"
        source.mkdir()

        def pair(stem, *passphrase):
            cert, key = source / f"{stem}.crt", source / f"{stem}.key"
            subprocess.run(
                [
                    "openssl",
                    "req",
                    "-x509",
                    "-newkey",
                    "ec",
                    "-pkeyopt",
                    "ec_paramgen_curve:P-256",
                    "-days",
                    "2",
                    "-subj",
                    f"/CN={stem}",
                    "-keyout",
                    str(key),
                    "-out",
                    str(cert),
                    *(
                        ["-passout", "pass:secret"]
                        if passphrase
                        else ["-nodes"]
                    ),
                ],
                check=True,
                capture_output=True,
            )
            return cert, key

        first, second, locked = pair("one"), pair("two"), pair("three", 1)
        cert, key = (
            self.root / "relay" / "c.crt",
            self.root / "relay" / "c.key",
        )
        config = self.load(relay="")
        config.relays["office"]["tls_cert"] = cert
        config.relays["office"]["tls_key"] = key
        originals = {path: path.read_bytes() for path in (*first, *second)}
        self.assertEqual(commands.import_command(config, "office", *first), 0)
        self.assertEqual(cert.read_bytes(), first[0].read_bytes())
        self.assertEqual(key.read_bytes(), first[1].read_bytes())
        self.assertEqual(key.stat().st_mode & 0o777, 0o600)
        self.assertEqual(cert.stat().st_mode & 0o777, 0o600)
        # Existing files need --force.
        self.assertEqual(commands.import_command(config, "office", *second), 1)
        self.assertEqual(cert.read_bytes(), first[0].read_bytes())
        # A key of another certificate, or one with a passphrase.
        for bad in ((first[0], second[1]), locked):
            self.assertEqual(
                commands.import_command(config, "office", *bad, force=True), 1
            )
            self.assertEqual(cert.read_bytes(), first[0].read_bytes())
            self.assertEqual(key.read_bytes(), first[1].read_bytes())
        self.assertEqual(
            commands.import_command(config, "office", *second, force=True), 0
        )
        self.assertEqual(cert.read_bytes(), second[0].read_bytes())
        self.assertEqual(
            {path: path.read_bytes() for path in originals}, originals
        )
        self.assertEqual(
            commands.import_command(
                config, "office", source / "missing", second[1], force=True
            ),
            1,
        )
        self.assertEqual(
            commands.import_command(config, "other", *second, force=True), 1
        )
        # No temporary file is left next to them.
        self.assertEqual(sorted(cert.parent.iterdir()), sorted([cert, key]))

    def test_check(self):
        config = self.load()
        out = io.StringIO()
        status = commands.check_command(
            config,
            "office",
            ssh_prefix=[str(self.fake_ssh)],
            remote_dir=str(self.remote),
            out=out,
        )
        text = out.getvalue()
        self.assertEqual(status, 0, text)
        self.assertIn("ssh forward: OK: ok", text)
        self.assertIn(f"port {self.port}: OK: free", text)
        self.assertIn("key_dir: OK: missing (will be created)", text)
        with socket.socket() as taken:
            taken.bind(("127.0.0.1", self.port))
            taken.listen(1)
            out = io.StringIO()
            self.assertEqual(
                commands.check_command(
                    config,
                    "office",
                    ssh_prefix=[str(self.fake_ssh)],
                    remote_dir=str(self.remote),
                    out=out,
                ),
                1,
            )
            self.assertIn(f"port {self.port}: ERROR", out.getvalue())
        with mock.patch.dict(os.environ, {"FAKE_SSH_REFUSE_FORWARD": "1"}):
            out = io.StringIO()
            self.assertEqual(
                commands.check_command(
                    config,
                    "office",
                    ssh_prefix=[str(self.fake_ssh)],
                    remote_dir=str(self.remote),
                    out=out,
                ),
                1,
            )
        self.assertIn("unix-socket forwarding", out.getvalue())


class DoctorTest(Base):
    def test_checks(self):
        config = self.load(relay="http_port = 8080\nreapprove_window = 5\n")
        checks = {
            name: (ok, message)
            for name, ok, message in doctor.relay_checks(config)
        }
        self.assertTrue(checks["relay:key-file"][0])
        if self.certificate:
            self.assertTrue(checks["relay:office:tls"][0])
        self.assertIn("1 user(s)", checks["relay:office:users"][1])
        self.assertTrue(checks["relay:office:http"][1].startswith("WARNING"))
        self.assertTrue(
            checks["relay:office:reapprove"][1].startswith("WARNING")
        )
        self.key_file.write_bytes(b"x" * (settings.MAX_KEY_FILE + 1))
        self.users_file.chmod(0o666)
        checks = {name: ok for name, ok, _ in doctor.relay_checks(config)}
        self.assertFalse(checks["relay:key-file"])
        self.assertFalse(checks["relay:office:users"])


@unittest.skipIf(sshd_harness.SKIP_REASON, sshd_harness.SKIP_REASON)
class RealSshTest(ServeBase):
    """A real ssh -R unix-socket forward to an isolated sshd."""

    def test_https_get_end_to_end(self):
        if not self.certificate:
            self.skipTest("requires openssl")
        sshd_root = Path(tempfile.mkdtemp(prefix="relay-sshd-"))
        self.addCleanup(shutil.rmtree, sshd_root, True)
        try:
            context = sshd_harness.isolated_sshd(
                sshd_root, "StreamLocalBindUnlink yes\n"
            )
            options = context.__enter__()
        except RuntimeError as exc:
            self.fail(str(exc))
        self.addCleanup(context.__exit__, None, None, None)
        config = self.load()
        config.relays["office"]["host"] = "127.0.0.1"
        self.config = config
        self.run_dir = ensure_run_dir(None, xdg_runtime_dir=self.runtime)
        _, self.database, _ = access_paths(config, self.run_dir)
        self.database.write_bytes(kdbx4_bytes(b"staged"))
        self.client = DaemonClient(config, self.run_dir)
        self.stop = threading.Event()
        self.result = {}

        def run():
            self.result["status"] = service.run_relay(
                config,
                "office",
                client=self.client,
                stop=self.stop,
                install_signals=False,
                units=lambda pattern: [],
                confirm=lambda text: True,
                notice=self.log.info,
                channel_options={
                    "ssh_prefix": ["ssh", *options],
                    "remote_dir": str(self.remote),
                    "backoff": (0.5,),
                },
                save_wait=2,
                poll=0.1,
            )

        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()
        self.addCleanup(self.finish)
        self.assertTrue(self.log.seen("listening on", 40), self.log.lines)
        status, data = self.https("GET")
        self.assertEqual(status, 200)
        self.assertEqual(data, self.database.read_bytes())
        self.assertEqual(
            (self.remote / "keys" / "pass.keyx").read_bytes(), b"KEY BYTES"
        )
        self.stop.set()
        self.thread.join(60)
        self.assertEqual(self.result["status"], 0)
        self.assertFalse((self.remote / "keys" / "pass.keyx").exists())
        self.assertEqual(self.client.operations(), ["BEGIN", "GET", "END"])


if __name__ == "__main__":
    unittest.main()
