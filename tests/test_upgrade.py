# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Tests for upgrade and post-install with fake pip and systemd."""

import ast
import contextlib
import dataclasses
import fcntl
import hashlib
import http.client
import io
import json
import os
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path, PurePosixPath
from unittest.mock import Mock, patch

from kp_sync import boundvault
from kp_sync import upgrade as up
from kp_sync.config import load_config
from kp_sync.daemon import apps
from kp_sync.daemon.client import ClientError
from kp_sync.daemon.dbus import DBusError
from kp_sync.daemon.server import Controller, Server
from kp_sync.daemon_restart import restart_refusals
from kp_sync.lock import file_lock
from kp_sync.pending import PendingStore
from kp_sync.services import ServiceError
from kp_sync.sessions.records import SessionRecord, SessionStore
from tests.test_drive_sealing import FakeBoundvault

WHEEL = b"synthetic wheel"
DIGEST = hashlib.sha256(WHEEL).hexdigest()
COMMAND = "/venv/bin/kp-sync"


def _urls(version, *, url=None, digest=DIGEST, yanked=False):
    name = f"kp_sync-{version}-py3-none-any.whl"
    return [
        {"filename": f"kp_sync-{version}.tar.gz", "yanked": False},
        {
            "filename": name,
            "url": url or f"https://files.pythonhosted.org/p/{name}",
            "digests": {"sha256": digest},
            "yanked": yanked,
            "yanked_reason": "broken" if yanked else None,
        },
    ]


class FakePyPI:
    def __init__(self, releases, **urls):
        self.releases = releases
        self.urls = urls
        self.wheel = WHEEL
        self.asked = []

    def __call__(self, url, timeout):
        self.asked.append(url)
        if url == up.PYPI_JSON:
            # As PyPI: each file named; a test gives only what differs.
            releases = {
                version: [
                    {"filename": f"kp_sync-{version}-py3-none-any.whl", **f}
                    for f in files
                ]
                for version, files in self.releases.items()
            }
            data = json.dumps({"releases": releases}).encode()
        elif url.endswith("/json"):
            version = url.split("/")[-2]
            data = json.dumps({"urls": _urls(version, **self.urls)}).encode()
        else:
            data = self.wheel
        return contextlib.closing(io.BytesIO(data))


class FakeAppManager:
    """A daemon's application manager: it looks again only when forced,
    as the real one does between polls."""

    foreign_writers = False

    def __init__(self, running):
        self.running = set(running)
        self.found = set()
        self.forced = 0
        self.fail = None

    def refresh(self, *, force=False):
        if force:
            self.forced += 1
            if self.fail:
                raise self.fail
            self.found = set(self.running)
        return set(self.found)

    def hub_opened(self):
        pass

    def hub_updated(self):
        pass

    def running_pids(self):
        return set()

    def close(self):
        pass


class FakeSystem:
    """Answers systemctl, busctl, pip and kp-sync, recording calls."""

    def __init__(self, test):
        self.test = test
        self.calls = []
        self.active = {
            "kp-sync@t.socket",
            "kp-sync-hub@t.path",
            "kp-sync@t.service",
        }
        self.enabled = {"kp-sync@t.socket", "kp-sync-hub@t.path"}
        self.installed = "0.9.0"
        self.installs = "0.11.0"
        self.pip_check = ""
        self.pip_check_code = 1
        self.check_ok = 0
        self.version_code = 0
        self.app_units = []
        # KeePassXC's D-Bus name: owned, free, or the bus fails (None).
        self.dbus_owner = False
        self.kwargs = {}
        self.boundvault = None  # a runner for it, when installed
        self.fail = set()
        self.post_install = 0
        self.on_stop = None
        self.on_install = None
        self.daemon_exits = None
        self.on_post_install = None

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        self.kwargs[tuple(argv)] = kwargs
        if argv[0] == "boundvault":
            if self.boundvault is None:
                raise FileNotFoundError("boundvault")
            return self.boundvault(argv, **kwargs)
        out, code = "", 0
        if argv[:2] == ["systemctl", "--user"]:
            out, code = self.systemctl(argv[2:])
        elif argv[:2] == ["busctl", "--user"]:
            self.test.assertEqual(
                argv[-3:], ["NameHasOwner", "s", up.KEEPASSXC_NAME]
            )
            if self.dbus_owner is None:
                return subprocess.CompletedProcess(argv, 1, "", "no bus")
            out = "b true\n" if self.dbus_owner else "b false\n"
        elif "pip" in argv:
            out, code = self.pip(argv[argv.index("pip") + 1 :])
        elif argv == [COMMAND, "--version"]:
            out, code = f"kp-sync {self.installed}\n", self.version_code
        elif "post-install" in argv:
            # Held by the upgrade and given to post-install.
            self.test.assertTrue(
                up.lock_held(self.test.runtime / "kp-sync" / "upgrade.lock")
            )
            lock = int(argv[argv.index("--upgrade-lock") + 1])
            self.test.assertEqual(kwargs.get("pass_fds"), (lock,))
            self.test.assertTrue(
                os.path.samestat(
                    os.fstat(lock),
                    os.stat(self.test.runtime / "kp-sync" / "upgrade.lock"),
                )
            )
            self.active_at_post_install = set(self.active)
            if self.on_post_install:
                self.on_post_install()
            if isinstance(self.post_install, Exception):
                raise self.post_install
            code = self.post_install
            if code == 0:  # what it does to this profile
                self.active |= {
                    argv[i + 1]
                    for i, word in enumerate(argv)
                    if word == "--start"
                }
            self.test.assertFalse(
                up.lock_held(self.test.run / "daemon.lock"),
                "the locks must be released before post-install",
            )
        return subprocess.CompletedProcess(argv, code, out, "failed")

    def systemctl(self, args):
        action, units = args[0], args[1:]
        if action in self.fail and action == "reset-failed":
            raise subprocess.TimeoutExpired(args, 15)
        if action == "start" and set(units) & self.fail:
            return "", 1
        if action == "list-units":
            prefix = units[-1].split("*")[0]
            return (
                "".join(
                    f"{unit} loaded active running x\n"
                    for unit in self.app_units
                    if unit.startswith(prefix)
                ),
                0,
            )
        if action == "is-active":
            active = units[0] in self.active
            return ("active\n", 0) if active else ("inactive\n", 3)
        if action == "is-enabled":
            on = units[0] in self.enabled
            if "is-enabled" in self.fail:
                return "", 1
            return ("enabled\n", 0) if on else ("disabled\n", 1)
        if action == "stop":
            self.active -= set(units)
            if self.daemon_exits and "kp-sync@t.service" in units:
                self.daemon_exits()
            if self.on_stop and "kp-sync@t.service" in units:
                self.on_stop()
        if action == "start":
            self.active |= set(units)
        if action == "show":
            return (
                "Result=success\nExecMainCode=1\nExecMainStatus=0\n"
                "ActiveState=inactive\n"
            ), 0
        return "", 0

    def pip(self, args):
        if args[0] == "check":
            return self.pip_check, (
                self.pip_check_code if self.pip_check else self.check_ok
            )
        if args[0] == "install" and "--dry-run" in args:
            if "dry-run" in self.fail:
                return "", 1
            report = {
                "install": [
                    {"metadata": {"name": "kp-sync", "version": "0.11.0"}}
                ]
            }
            Path(args[args.index("--report") + 1]).write_text(
                json.dumps(report)
            )
        elif args[0] == "install":
            for name in ("daemon.lock", "access-op.lock", "lock"):
                self.test.assertTrue(up.lock_held(self.test.run / name), name)
            self.test.assertEqual(self.active, set())
            for path in Path(args[-2]).parent.iterdir():
                mode = stat.S_IMODE(path.stat().st_mode)
                self.test.assertEqual(mode, 0o600, path)
            if self.on_install:
                self.on_install()
            if "install" in self.fail:
                return "", 1
            self.installed = self.installs
        return "", 0

    def ran(self, *words):
        return [
            call for call in self.calls if all(word in call for word in words)
        ]


class Base(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o022))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.runtime = self.root / "run"
        self.runtime.mkdir(mode=0o700)
        self.home = self.root / "home"
        profiles = self.home / ".config" / "kp-sync"
        profiles.mkdir(parents=True)
        (profiles / "t.toml").write_text("")
        environ = {
            "HOME": str(self.home),
            "XDG_RUNTIME_DIR": str(self.runtime),
        }
        patcher = patch.dict(os.environ, environ)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = load_config(None, profile="t", environ=environ)
        self.run = up.ensure_run_dir("t")
        self.assertEqual(self.run, self.runtime / "kp-sync-t")
        self.system = FakeSystem(self)
        self.pypi = FakePyPI({"0.9.0": [{}], "0.11.0": [{}]})
        self.processes = set()
        for target, value in (
            ("scan_processes", lambda root, names: self.processes),
            ("check_environment", Mock(return_value=COMMAND)),
            ("installed_executable", Mock(return_value=COMMAND)),
        ):
            patcher = patch.object(up, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch("kp_sync.upgrade.kp_sync.__version__", "0.9.0")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.output = io.StringIO()

    def upgrade(self, version=None, *, yes=True, **kwargs):
        with (
            contextlib.redirect_stdout(self.output),
            contextlib.redirect_stderr(self.output),
        ):
            return up.upgrade(
                self.config,
                version,
                yes=yes,
                home=self.home,
                runner=self.system,
                opener=self.pypi,
                **kwargs,
            )

    def refused(self, pattern, *args, **kwargs):
        """The upgrade is refused before anything was stopped."""
        with self.assertRaisesRegex(up.UpgradeError, pattern):
            self.upgrade(*args, **kwargs)
        self.assertEqual(self.system.ran("stop"), [])
        self.assertEqual(self.system.installed, "0.9.0")

    def write_lease(self, name="drive:X", kind="drive", expires=None):
        row = {"name": name, "kind": kind, "owner": None, "expires": expires}
        path = self.run / "leases.json"
        path.write_text(json.dumps({"version": 1, "leases": [row]}))
        path.chmod(0o600)

    def write_session(self, *, pid=2**22 + 1, lasts=3600):
        """A session record; its owner is dead by default."""
        store = SessionStore(self.run)
        start = 1
        if pid == os.getpid():
            fields = Path("/proc/self/stat").read_text().rpartition(")")[2]
            start = int(fields.split()[19])
        now = time.time()
        record = SessionRecord(
            "0123abcd", "host", None, "rw", pid, start, None, None, True,
            now, now + lasts,
        )  # fmt: skip
        store.save(record)
        return record

    @contextlib.contextmanager
    def real_daemon(self, **adapters):
        """A real daemon server in a thread: its lock and its socket."""
        controller = Controller(self.config, **adapters)
        server = Server(self.config, controller=controller)
        thread = threading.Thread(
            target=lambda: server.serve(startup_sync=False)
        )

        def stop():
            server.stop_event.set()
            thread.join(10)

        with patch("kp_sync.daemon.server.list_drives", return_value=[]):
            thread.start()
            # Stopping its service ends it, and frees its lock.
            self.system.daemon_exits = stop
            try:
                deadline = time.monotonic() + 10
                while not (self.run / "control.sock").exists():
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
                # It looks for applications only after it listens.
                while getattr(controller.apps, "forced", 1) == 0:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
                yield controller
            finally:
                self.system.daemon_exits = None
                stop()
        self.assertFalse(thread.is_alive())

    @contextlib.contextmanager
    def daemon(self, status):
        """A running daemon: its lock held, answering ``status``."""
        with (
            contextlib.ExitStack() as running,
            patch.object(up, "Client", autospec=True) as client,
        ):
            running.enter_context(file_lock(self.run / "daemon.lock", 0))
            # Stopping its service ends it, and frees its lock.
            self.system.daemon_exits = running.close
            client.return_value.request.return_value = status
            try:
                yield client
            finally:
                self.system.daemon_exits = None


class UpgradeTest(Base):
    def test_installs_with_everything_stopped_then_hands_over(self):
        self.assertEqual(self.upgrade(), 0)
        calls = self.system.calls
        # It is told what was running: it starts it in order.
        last = [
            COMMAND, "--profile", "t", "post-install",
            "--start", "kp-sync@t.socket", "--start", "kp-sync-hub@t.path",
            "--upgrade-lock",
        ]  # fmt: skip
        self.assertEqual(calls[-1][:-1], last)
        from kp_sync.cli import _build_parser

        parsed = _build_parser().parse_args(calls[-1][1:])
        self.assertEqual(parsed.upgrade_lock, int(calls[-1][-1]))
        self.assertEqual(self.system.active_at_post_install, set())
        stops = [call[3:] for call in self.system.ran("stop")]
        self.assertEqual(
            stops,
            [
                ["kp-sync@t.socket", "kp-sync-hub@t.path"],
                ["kp-sync@t.service"],
            ],
        )
        self.assertEqual(self.system.ran("start"), [])
        self.assertIn(DIGEST, self.output.getvalue())
        self.assertEqual(list(self.run.glob("upgrade.*")), [])

    def test_pip_uses_the_verified_wheel_in_isolated_mode(self):
        self.upgrade()
        call = self.system.ran("pip", "install", "--quiet")[-1]
        self.assertEqual(call[:4], [sys.executable, "-I", "-m", "pip"])
        self.assertIn("only-if-needed", call)
        wheels = [word for word in call if ".whl" in word]
        self.assertEqual(len(wheels), 1)
        self.assertTrue(wheels[0].startswith(str(self.run)))

    def test_install_args_keep_only_extras_in_use(self):
        present = {"PySide6-Essentials", "tomlkit", "PyNaCl"}

        def distribution(name):
            if name in present:
                return object()
            raise up.importlib.metadata.PackageNotFoundError(name)

        self.assertEqual(
            up._extras(self.config, distribution=distribution),
            ["gui", "keepassxc"],
        )
        present.remove("tomlkit")
        self.assertEqual(
            up._extras(self.config, distribution=distribution), ["keepassxc"]
        )
        present.add("PySide6")
        self.assertEqual(
            up._extras(self.config, distribution=distribution), ["keepassxc"]
        )
        present.remove("PyNaCl")
        self.config.credentials["keepassxc"] = {"url": "https://x.invalid"}
        self.assertEqual(
            up._extras(self.config, distribution=distribution), ["keepassxc"]
        )

    def test_planned_install_keeps_the_detected_extras(self):
        with patch.object(up, "_extras", return_value=["gui", "keepassxc"]):
            self.assertEqual(
                up._planned(
                    self.config,
                    self.run / "kp_sync-0.12.0.whl",
                    runner=self.system,
                ),
                ["kp-sync 0.11.0"],
            )
        call = self.system.ran("pip", "install", "--dry-run")[-1]
        self.assertTrue(
            any(word.endswith(".whl[gui,keepassxc]") for word in call)
        )

    def test_check_and_confirmation_name_the_extras(self):
        with patch.object(up, "_extras", return_value=["gui"]):
            self.assertEqual(self.upgrade(check=True), 0)
            self.assertIn("extras to keep: gui", self.output.getvalue())
            self.output.seek(0)
            self.output.truncate()
            ask = Mock(return_value="n")
            self.assertEqual(
                self.upgrade(yes=False, interactive=True, ask=ask), 1
            )
            self.assertIn("extras to keep: gui", self.output.getvalue())

    def test_post_install_failure_is_reported(self):
        self.system.post_install = 1
        self.assertEqual(self.upgrade(), 1)
        self.assertIn("post-install' again", self.output.getvalue())

    def test_each_state_refuses_before_anything_stops(self):
        with self.subTest("pending decision"):
            store = PendingStore(self.run)
            store.save("k", "reason")
            self.refused("1 pending decision")
            store.pending_path.unlink()
        with self.subTest("saved lease"):
            self.write_lease()
            self.refused("drive:X .unplug the key drive")
            (self.run / "leases.json").unlink()
        with self.subTest("malformed leases"):
            (self.run / "leases.json").write_text("{}")
            (self.run / "leases.json").chmod(0o600)
            self.refused("cannot read the status")
            (self.run / "leases.json").unlink()
        with self.subTest("drive attachment"):
            marker = up.ensure_run_dir() / "keydisk-up-x.pending"
            marker.touch()
            self.refused("attachment is not finished")
            marker.unlink()
        with self.subTest("kp-access owner"):
            unit = "kp-sync-access-owner-profile-other-office.service"
            self.system.app_units.append(unit)
            self.refused(
                "kp-access owner is running .*office.*"
                "'systemctl --user stop kp-sync-access-owner-"
            )
            self.system.app_units.remove(unit)
        with self.subTest("another profile"):
            other = up.ensure_run_dir("other")
            with file_lock(other / "daemon.lock", 0):
                self.refused("another profile.*kp-sync-other")
        with self.subTest("default profile"):
            with file_lock(up.ensure_run_dir() / "daemon.lock", 0):
                self.refused("another profile")
        for summary, pattern in (
            ({"summary": {"hub_unsynced": 1}}, "saved since the last sync"),
            ({"rescue_needed": True}, "only copy"),
            ({"sessions": {"s": {"lifecycle": "live"}}}, "live session"),
            ({"leases": {"app:k": {"kind": "app"}}}, "quit the application"),
        ):
            with self.subTest(pattern), self.daemon(summary):
                self.refused(pattern)
        self.assertEqual(self.upgrade(), 0)

    def test_all_reasons_are_listed_together(self):
        PendingStore(self.run).save("k", "reason")
        self.write_lease()
        self.refused("(?s)pending decision.*drive:X")

    def test_a_real_daemon_is_asked(self):
        with self.real_daemon() as controller:
            self.assertTrue(up.lock_held(self.run / "daemon.lock"))
            self.assertEqual(up.refusals(self.config, self.run,
                                         runner=self.system), [])  # fmt: skip
            # Known only to the daemon.
            controller.leases.take("app:memory", "app")
            self.refused("app:memory")

    def test_a_hub_that_is_the_only_copy_refuses_without_a_daemon(self):
        hub = Path(self.config.hub)
        hub.parent.mkdir(parents=True, exist_ok=True)
        hub.write_bytes(b"synthetic")
        self.refused("only copy")
        with patch.object(up, "hub_is_safe_to_remove", return_value=True):
            self.assertEqual(self.upgrade(), 0)
        self.system = FakeSystem(self)
        self.config = dataclasses.replace(self.config, hub_persistent=True)
        self.assertEqual(self.upgrade(), 0)

    def test_an_unfinished_session_refuses_without_a_daemon(self):
        self.write_session()
        self.refused("session-proc:0123abcd")

    def test_a_session_appearing_while_stopping_refuses(self):
        self.system.on_stop = self.write_session
        with self.assertRaisesRegex(up.UpgradeError, "session-proc"):
            self.upgrade()
        self.assertEqual(self.system.installed, "0.9.0")

    def test_status_never_activates_the_daemon(self):
        with patch.object(up, "Client", autospec=True) as client:
            self.upgrade()
            client.assert_not_called()
        with self.daemon({}) as client:
            up.read_status(self.config, self.run)
            client.return_value.request.assert_called_once_with(
                "status", activate=False, refresh=True
            )

    def test_daemon_outside_systemd_refuses(self):
        self.system.active.discard("kp-sync@t.service")
        with self.daemon({}):
            self.refused("not managed by systemd")

    def test_state_is_checked_again_once_stopped(self):
        self.system.on_stop = self.write_lease
        with self.assertRaisesRegex(up.UpgradeError, "drive:X"):
            self.upgrade()
        self.assertEqual(self.system.installed, "0.9.0")
        self.assertIn("kp-sync@t.socket", self.system.active)

    def test_a_busy_lock_refuses_and_starts_the_triggers_again(self):
        path = self.run / "access-op.lock"
        self.config.sync["lock_timeout"] = 0
        with file_lock(path, 0):
            with self.assertRaisesRegex(up.UpgradeError, "busy"):
                self.upgrade()
        self.assertEqual(self.system.installed, "0.9.0")
        self.assertIn("kp-sync@t.socket", self.system.active)

    def test_failures_start_exactly_the_stopped_triggers_again(self):
        cases = (
            ("pip", lambda s: s.fail.add("install"), "pip install failed"),
            (
                "check",
                lambda s: setattr(s, "pip_check", "kp-sync 1 needs x"),
                "requirements are broken",
            ),
            (
                "version",
                lambda s: setattr(s, "installs", "0.10.5"),
                "reports 0.10.5, expected 0.11.0",
            ),
        )
        for name, prepare, pattern in cases:
            with self.subTest(name):
                self.system = FakeSystem(self)
                self.system.active.discard("kp-sync-hub@t.path")
                prepare(self.system)
                with self.assertRaisesRegex(up.UpgradeError, pattern):
                    self.upgrade()
                # And the daemon, which was running.
                self.assertEqual(
                    self.system.active,
                    {"kp-sync@t.socket", "kp-sync@t.service"},
                )
                self.assertEqual(self.system.ran("post-install"), [])
                self.assertTrue(self.system.ran("reset-failed"))
                self.assertFalse(up.lock_held(self.run / "daemon.lock"))

    def test_an_interrupt_starts_the_triggers_again(self):
        self.system.on_install = Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            self.upgrade()
        self.assertIn("kp-sync@t.socket", self.system.active)
        self.assertFalse(up.lock_held(self.run / "daemon.lock"))

    def test_applications_are_seen_without_the_daemon(self):
        # App leases live in the daemon's memory, lost when it stops.
        self.processes = {123}
        self.refused("app:keepassxc .quit the application")
        with self.daemon({}):
            self.refused("app:keepassxc")
        self.processes = set()
        self.system.app_units = ["kp-sync-app-t-keepassxc.service"]
        self.refused("app:keepassxc")
        # One no longer configured is still running.
        self.system.app_units = ["kp-sync-app-t-removed.service"]
        self.refused("app:removed")
        # Other profiles' units also match the prefix.
        profiles = self.home / ".config" / "kp-sync"
        (profiles / "t-x.toml").write_text("")
        self.system.app_units = ["kp-sync-app-t-x-keepassxc.service"]
        self.assertEqual(self.upgrade(), 0)
        self.system = FakeSystem(self)
        self.system.app_units = ["kp-sync-app-work-keepassxc.service"]
        (profiles / "work.toml").write_text("")
        default = dataclasses.replace(self.config, profile=None)
        self.assertEqual(up.running_apps(default, runner=self.system), set())
        # Without that profile, it may be the default profile's.
        (profiles / "work.toml").unlink()
        self.assertEqual(
            up.running_apps(default, runner=self.system),
            {"app:work-keepassxc"},
        )

    def test_the_daemon_looks_for_applications_before_answering(self):
        # It found KeePassXC (say through D-Bus only, which the direct
        # scan cannot see); KeePassXC then exits before its next poll.
        manager = FakeAppManager({"app:keepassxc"})
        with self.real_daemon(apps=manager) as controller:
            self.assertIn("app:keepassxc", controller.leases.leases)
            self.refused("app:keepassxc")
            manager.running = set()
            self.assertIn("app:keepassxc", controller.leases.leases)
            # Dropping the lease queues the post-sync: until it has
            # run, stopping the daemon would cut it short.
            started, release = threading.Event(), threading.Event()

            def post_sync(*_args, **_kwargs):
                started.set()
                release.wait(10)
                return {"action": "unchanged"}

            with patch.object(controller, "sync", post_sync):
                try:
                    self.refused("a synchronization is running")
                    self.assertTrue(started.wait(10))
                    self.assertNotIn("app:keepassxc", controller.leases.leases)
                finally:
                    release.set()
                deadline = time.monotonic() + 10
                while controller.queued_sync is not None:
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
            self.assertEqual(self.upgrade(), 0)

    def test_keepassxc_on_d_bus_refuses_whatever_daemon_runs(self):
        # Its process has another name; an older daemon, or none.
        self.system.dbus_owner = True
        self.refused("app:keepassxc .quit the application")
        with self.daemon({}):
            self.refused("app:keepassxc")
        # Without discovery only the KeePassXC this profile started.
        self.config = dataclasses.replace(
            self.config, apps={"keepassxc": {"discover": False}}
        )
        self.assertEqual(self.upgrade(), 0)

    def test_no_session_bus_relies_on_the_daemon_and_the_scan(self):
        # SSH, a TTY or cron: busctl reaches no bus.
        self.system.dbus_owner = None
        self.assertEqual(self.upgrade(), 0)
        self.system = FakeSystem(self)
        self.system.dbus_owner = None
        self.processes = {123}
        self.refused("app:keepassxc")

    def test_a_failed_discovery_still_answers_with_the_last_leases(self):
        manager = FakeAppManager({"app:keepassxc"})
        with self.real_daemon(apps=manager):
            manager.fail = DBusError("synthetic busctl timeout")
            manager.running = set()
            # Not "cannot read the status": the lease it last saw.
            self.refused("in use: app:keepassxc")

    def test_no_discovery_while_the_daemon_stops(self):
        manager = FakeAppManager(set())
        with self.real_daemon(apps=manager) as controller:
            forced = manager.forced
            controller.stopping = True
            try:
                up.read_status(self.config, self.run)
            finally:
                controller.stopping = False
            self.assertEqual(manager.forced, forced)

    def test_an_older_discovery_never_overwrites_a_newer_one(self):
        manager = FakeAppManager({"app:keepassxc"})
        with self.real_daemon(apps=manager) as controller:
            guard = controller.guard

            class Late:
                """A newer discovery applies first: KeePassXC exited."""

                hook = True

                def __enter__(self):
                    if self.hook:
                        Late.hook = False
                        manager.running = set()
                        controller._refresh_apps(force=True)
                    return guard.__enter__()

                def __exit__(self, *exc):
                    return guard.__exit__(*exc)

            controller.guard = Late()
            try:
                controller._refresh_apps(force=True)
            finally:
                controller.guard = guard
            self.assertNotIn("app:keepassxc", controller.leases.leases)

    def test_an_older_daemon_is_asked_plainly(self):
        stale = {"leases": {"app:keepassxc": {"kind": "app"}}}
        with self.daemon(stale) as client:
            request = client.return_value.request
            request.side_effect = [
                ClientError("unknown request field"),
                stale,
            ]
            self.refused("app:keepassxc")
        self.assertEqual(
            [call.kwargs for call in request.call_args_list],
            [{"activate": False, "refresh": True}, {"activate": False}],
        )

    def test_a_restart_counts_the_running_daemons_applications(self):
        # Settings turned discovery off while KeePassXC is open: the
        # running daemon (old rules) still holds it.
        manager = FakeAppManager({"app:keepassxc"})
        edited = dataclasses.replace(
            self.config, apps={"keepassxc": {"discover": False}}
        )
        scan = patch.object(
            up,
            "scan_processes",
            lambda root, names: {123} if "keepassxc" in names else set(),
        )
        scan.start()
        self.addCleanup(scan.stop)
        self.assertEqual(up.running_apps(edited, runner=self.system), set())
        with self.real_daemon(apps=manager):
            reasons = restart_refusals(edited, self.run, runner=self.system)
            self.assertIn("app:keepassxc", " ".join(reasons))
            manager.running = set()
            # Its exit queues the post-sync, which a restart waits for.
            deadline = time.monotonic() + 10
            while reasons := restart_refusals(
                edited, self.run, runner=self.system
            ):
                self.assertEqual(reasons, ["a synchronization is running"])
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)

    def test_an_application_started_at_the_question_refuses(self):
        def ask(_):
            self.processes = {123}
            return "y"

        self.refused("app:keepassxc", yes=False, interactive=True, ask=ask)

    def test_an_application_started_while_stopping_refuses(self):
        def start():
            self.processes = {123}

        self.system.on_stop = start
        with self.assertRaisesRegex(up.UpgradeError, "app:keepassxc"):
            self.upgrade()
        self.assertEqual(self.system.installed, "0.9.0")
        self.assertIn("kp-sync@t.socket", self.system.active)

    def test_an_expired_lease_does_not_refuse(self):
        self.write_lease("access:a", "access", time.time() + 60)
        self.refused("stop the relay")
        self.write_lease("access:a", "access", time.time() - 1)
        self.assertEqual(self.upgrade(), 0)

    def test_a_failing_pip_check_is_not_success(self):
        self.system.check_ok = 2
        with self.assertRaisesRegex(up.UpgradeError, "pip check failed"):
            self.upgrade()

    def test_a_failing_version_command_is_not_success(self):
        self.system.version_code = 1
        with self.assertRaisesRegex(up.UpgradeError, "unknown .exit 1"):
            self.upgrade()

    def test_interrupted_after_installing_names_post_install(self):
        self.system.on_install = lambda: os.kill(os.getpid(), signal.SIGTERM)
        with self.assertRaisesRegex(up.UpgradeError, "interrupted"):
            self.upgrade()
        hint = f"{COMMAND} --profile t post-install"
        self.assertIn(f"not complete; run '{hint}'", self.output.getvalue())
        # And so does the next attempt, which has nothing to install.
        self.output = io.StringIO()
        with patch("kp_sync.upgrade.kp_sync.__version__", "0.11.0"):
            self.assertEqual(self.upgrade(), 0)
        self.assertIn(hint, self.output.getvalue())

    def test_nothing_installed_names_no_post_install(self):
        self.system.fail.add("install")
        with self.assertRaises(up.UpgradeError):
            self.upgrade()
        self.assertNotIn("post-install", self.output.getvalue())

    def test_a_broken_installation_names_a_repair(self):
        # Neither release runs: post-install could not either.
        self.system.fail.add("install")
        self.system.version_code = 1
        with self.assertRaises(up.UpgradeError):
            self.upgrade()
        output = self.output.getvalue()
        self.assertIn("kp-sync does not run; repair it with", output)
        self.assertIn("kp-sync==0.9.0", output)
        self.assertNotIn("post-install", output)

    def test_ignored_signals_stay_ignored(self):
        before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        self.addCleanup(signal.signal, signal.SIGHUP, before)
        self.system.on_install = lambda: os.kill(os.getpid(), signal.SIGHUP)
        self.assertEqual(self.upgrade(), 0)
        self.assertIs(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)

    def test_triggers_that_were_active_but_not_enabled_come_back(self):
        self.system.enabled = set()
        self.assertEqual(self.upgrade(), 0)
        self.assertIn("kp-sync@t.socket", self.system.active)
        self.assertIn("kp-sync-hub@t.path", self.system.active)

    def test_end_of_input_at_the_question_means_no(self):
        ask = Mock(side_effect=EOFError)
        self.assertEqual(self.upgrade(yes=False, interactive=True, ask=ask), 1)
        self.assertEqual(self.system.ran("stop"), [])

    def test_failed_hand_over_starts_the_triggers_again(self):
        for failure in (1, OSError("no program")):
            with self.subTest(failure):
                self.system = FakeSystem(self)
                self.system.post_install = failure
                self.assertEqual(self.upgrade(), 1)
                self.assertEqual(
                    self.system.active,
                    {
                        "kp-sync@t.socket",
                        "kp-sync-hub@t.path",
                        "kp-sync@t.service",
                    },
                )
                self.assertIn("post-install' again", self.output.getvalue())

    def test_termination_waits_for_pip_then_recovers(self):
        for number in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
            for moment in ("on_stop", "on_install"):
                with self.subTest(signal=number, moment=moment):
                    self.system = FakeSystem(self)
                    before = signal.getsignal(number)
                    # Fails the test instead of killing it.
                    self.addCleanup(signal.signal, number, before)
                    signal.signal(number, Mock())
                    expected = signal.getsignal(number)
                    setattr(
                        self.system,
                        moment,
                        lambda: os.kill(os.getpid(), number),
                    )
                    with self.assertRaisesRegex(
                        up.UpgradeError, "interrupted"
                    ):
                        self.upgrade()
                    self.assertIs(signal.getsignal(number), expected)
                    self.assertIn("kp-sync@t.socket", self.system.active)
                    self.assertEqual(
                        self.system.installed,
                        "0.11.0" if moment == "on_install" else "0.9.0",
                    )
                    self.assertEqual(self.system.ran("post-install"), [])

    def test_only_the_installation_leaves_the_terminals_group(self):
        self.upgrade()
        call = self.system.ran("pip", "install", "--quiet")[-1]
        self.assertNotIn("--dry-run", call)
        self.assertTrue(
            self.system.kwargs[tuple(call)].get("start_new_session")
        )

    def test_the_hand_over_is_out_of_the_terminals_reach(self):
        self.upgrade()
        call = self.system.ran("post-install")[-1]
        self.assertTrue(
            self.system.kwargs[tuple(call)].get("start_new_session")
        )

    def test_a_signal_with_a_failed_hand_over_is_not_finished(self):
        handler = Mock()
        before = signal.signal(signal.SIGTERM, handler)
        self.addCleanup(signal.signal, signal.SIGTERM, before)
        self.system.post_install = 1
        self.system.on_post_install = lambda: os.kill(
            os.getpid(), signal.SIGTERM
        )
        self.assertEqual(self.upgrade(), 1)
        output = self.output.getvalue()
        self.assertIn("interrupted (SIGTERM)", output)
        self.assertNotIn("but finished", output)
        self.assertIn("post-install failed", output)

    def test_other_profiles_are_held_and_started_again(self):
        units = self.home / ".config" / "systemd" / "user"
        units.mkdir(parents=True)
        (units / "kp-sync@o.service").write_text("")
        (units / "kp-sync@.service").write_text("")
        (units / "kp-sync.service").write_text("")
        others = {"kp-sync@o.socket", "kp-sync-sync@o.timer"}
        own = {"kp-sync@t.socket"}

        def held():
            for profile in ("o", None):
                for name in ("daemon.lock", "lock"):
                    path = up.ensure_run_dir(profile) / name
                    self.assertTrue(up.lock_held(path), path)

        for prepare in (
            lambda s: None,
            lambda s: s.fail.add("install"),
            lambda s: setattr(s, "post_install", 1),
        ):
            self.system = FakeSystem(self)
            self.system.active = others | own
            self.system.on_install = held
            prepare(self.system)
            with contextlib.suppress(up.UpgradeError):
                self.upgrade()
            self.assertTrue(others <= self.system.active)

    def test_another_profile_starting_up_is_busy(self):
        units = self.home / ".config" / "systemd" / "user"
        units.mkdir(parents=True)
        (units / "kp-sync@o.service").write_text("")
        lock = up.ensure_run_dir("o") / "daemon.lock"
        with patch.object(up, "DAEMON_LOCK_TIMEOUT", 0):
            with contextlib.ExitStack() as stack:
                self.system.on_stop = lambda: stack.enter_context(
                    file_lock(lock, 0)
                )
                with self.assertRaisesRegex(up.UpgradeError, "busy"):
                    self.upgrade()
        self.assertEqual(self.system.installed, "0.9.0")

    def test_a_daemon_that_was_not_running_is_not_started(self):
        self.system.active = {"kp-sync@t.socket"}
        self.system.fail.add("install")
        with self.assertRaises(up.UpgradeError):
            self.upgrade()
        self.assertEqual(self.system.active, {"kp-sync@t.socket"})

    def test_a_slow_reset_does_not_keep_the_triggers_stopped(self):
        self.system.fail |= {"install", "reset-failed"}
        with self.assertRaises(up.UpgradeError):
            self.upgrade()
        self.assertIn("kp-sync@t.socket", self.system.active)

    def test_a_signal_during_the_hand_over_is_reported_after_it(self):
        handler = Mock()
        before = signal.signal(signal.SIGTERM, handler)
        self.addCleanup(signal.signal, signal.SIGTERM, before)
        self.system.on_post_install = lambda: os.kill(
            os.getpid(), signal.SIGTERM
        )
        self.assertEqual(self.upgrade(), 0)
        handler.assert_not_called()
        self.assertIn("kp-sync@t.socket", self.system.active)
        output = self.output.getvalue()
        self.assertIn("interrupted (SIGTERM), but finished", output)
        self.assertNotIn("post-install failed", output)

    def test_one_upgrade_at_a_time(self):
        lock = up.ensure_run_dir() / "upgrade.lock"
        with file_lock(lock, 0):
            self.refused("another kp-sync upgrade")
            self.assertEqual(self.upgrade(check=True), 0)
        # Not mistaken for a daemon: the first one holds its lock too.
        with file_lock(lock, 0), file_lock(self.run / "daemon.lock", 0):
            self.refused("another kp-sync upgrade")

        def held():
            self.assertTrue(up.lock_held(lock))

        self.system.on_install = held
        self.assertEqual(self.upgrade(), 0)
        self.assertFalse(up.lock_held(lock))

    def test_check_sees_an_only_copy_the_daemon_has_not(self):
        hub = Path(self.config.hub)
        hub.parent.mkdir(parents=True, exist_ok=True)
        hub.write_bytes(b"synthetic")
        with self.real_daemon():
            self.refused("only copy", check=True)

    def test_other_packages_problems_do_not_matter(self):
        self.system.pip_check = "flask 1 requires x, which is not installed."
        self.assertEqual(self.upgrade(), 0)

    def test_unresolvable_dependencies_change_nothing(self):
        self.system.fail.add("dry-run")
        self.refused("nothing was changed")

    def test_confirmation(self):
        self.refused("--yes is needed", yes=False)
        ask = Mock(return_value="n")
        self.assertEqual(self.upgrade(yes=False, interactive=True, ask=ask), 1)
        self.assertEqual(self.system.ran("stop"), [])
        ask.return_value = "y"
        self.assertEqual(self.upgrade(yes=False, interactive=True, ask=ask), 0)

    def test_check_downloads_and_changes_nothing(self):
        self.assertEqual(self.upgrade(check=True), 0)
        self.assertFalse(any(u.endswith(".whl") for u in self.pypi.asked))
        self.assertEqual(self.system.ran("stop"), [])
        self.assertEqual(self.system.ran("pip", "install"), [])
        self.write_lease()
        self.refused("drive:X", check=True)

    def test_check_json_reports_versions_extras_and_refusals(self):
        with patch.object(up, "_extras", return_value=["gui"]):
            self.assertEqual(self.upgrade(check=True, json_output=True), 0)
        report = json.loads(self.output.getvalue().splitlines()[-1])
        self.assertEqual(report["installed"], "0.9.0")
        self.assertEqual(report["newest"], "0.11.0")
        self.assertEqual(report["extras"], ["gui"])
        self.assertTrue(report["can_upgrade"])
        self.assertEqual(report["refusals"], [])
        self.output.seek(0)
        self.output.truncate()
        self.write_lease()
        with patch.object(up, "_extras", return_value=["gui"]):
            self.assertEqual(self.upgrade(check=True, json_output=True), 1)
        report = json.loads(self.output.getvalue().splitlines()[-1])
        self.assertFalse(report["can_upgrade"])
        self.assertTrue(any("drive:X" in item for item in report["refusals"]))

    def test_check_json_reports_a_checkout_as_a_refusal(self):
        refused = Mock(side_effect=up.UpgradeError("runs from a checkout"))
        for newest in ("0.11.0", "0.9.0"):
            self.pypi.releases = {newest: [{}]}
            self.output.seek(0)
            self.output.truncate()
            with (
                patch.object(up, "check_environment", refused),
                patch.object(up, "_extras", return_value=[]),
            ):
                status = self.upgrade(check=True, json_output=True)
            self.assertEqual(status, 1)
            report = json.loads(self.output.getvalue().splitlines()[-1])
            self.assertEqual(report["newest"], newest)
            self.assertEqual(report["refusals"][0], "runs from a checkout")
            self.assertFalse(report["can_upgrade"])
        # Without --json it is still an error before anything else.
        self.system.calls.clear()
        self.pypi.asked.clear()
        with patch.object(up, "check_environment", refused):
            with self.assertRaisesRegex(up.UpgradeError, "checkout"):
                self.upgrade(check=True)
        self.assertEqual(self.system.calls, [])
        self.assertEqual(self.pypi.asked, [])

    def test_custom_configuration_file_is_refused(self):
        path = self.root / "custom.toml"
        path.write_text("")
        self.config = load_config(path)
        with self.assertRaisesRegex(ServiceError, "--config"):
            self.upgrade()
        # Its units would be the default profile's.
        self.assertEqual(self.system.calls, [])
        self.assertEqual(self.pypi.asked, [])


class ReleaseTest(Base):
    def test_newest_is_numeric_final_and_not_yanked(self):
        self.pypi.releases = {
            "0.9.0": [{}],
            "0.10.0": [{"yanked": False}],
            "0.12.0": [{"yanked": True}],
            "0.11.0rc1": [{}],
            "0.13.0": [],
        }
        found = up.find_release(None, opener=self.pypi)
        self.assertEqual(found.version, "0.10.0")
        # Its wheel yanked, its sdist not: not current either.
        self.pypi.releases["0.12.0"] = [
            {"yanked": True},
            {"filename": "kp_sync-0.12.0.tar.gz", "yanked": False},
        ]
        found = up.find_release(None, opener=self.pypi)
        self.assertEqual(found.version, "0.10.0")

    def test_a_yanked_release_asked_for_is_named_so(self):
        self.pypi.urls["yanked"] = True
        with contextlib.redirect_stdout(self.output):
            found = up.find_release("0.11.0", opener=self.pypi)
        self.assertEqual(found.version, "0.11.0")
        self.assertIn(
            "0.11.0 is yanked on PyPI (broken)", self.output.getvalue()
        )

    def test_versions(self):
        self.refused("X.Y.Z", "../1")
        self.refused("has no post-install", "0.8.1")
        self.assertEqual(self.upgrade("0.9.0"), 0)
        self.assertIn("nothing to install", self.output.getvalue())
        self.pypi.releases = {"0.8.1": [{}]}
        self.assertEqual(self.upgrade(), 0)
        self.assertIn("installed version is newer", self.output.getvalue())
        self.assertEqual(self.system.ran("stop"), [])

    def test_installed_pre_releases(self):
        order = ["0.10.0", "0.11.0rc1", "0.11.0", "0.11.1.dev0"]
        self.assertEqual(sorted(order[::-1], key=up.installed_key), order)
        self.assertEqual(
            up.installed_key("0.11.0+local"), up.installed_key("0.11.0")
        )
        # A post-release is newer than its final: no silent downgrade.
        self.assertLess(
            up.installed_key("0.11.0"), up.installed_key("0.11.0.post1")
        )
        with patch("kp_sync.upgrade.kp_sync.__version__", "0.11.0.post1"):
            self.assertEqual(self.upgrade(), 0)
        self.assertIn("installed version is newer", self.output.getvalue())
        self.assertEqual(self.system.installed, "0.9.0")
        with self.assertRaisesRegex(up.UpgradeError, "unknown installed"):
            up.installed_key("unknown")
        with patch("kp_sync.upgrade.kp_sync.__version__", "0.11.0rc1"):
            self.assertEqual(self.upgrade(), 0)
        self.assertEqual(self.system.installed, "0.11.0")

    def test_an_explicit_older_release_is_a_rollback(self):
        self.system.installs = "0.10.0"
        with patch("kp_sync.upgrade.kp_sync.__version__", "0.11.0"):
            self.assertEqual(self.upgrade("0.10.0"), 0)
        self.assertEqual(self.system.installed, "0.10.0")

    def test_checksums(self):
        self.refused("not the given one", sha256="0" * 64)
        self.refused("64 hexadecimal", sha256="abc")
        self.assertEqual(self.upgrade(sha256=DIGEST.upper()), 0)
        self.system = FakeSystem(self)
        self.pypi.wheel = b"other"
        self.refused("fails its checksum")

    def test_only_pypis_file_host_over_https(self):
        for url in (
            "http://files.pythonhosted.org/x",
            "https://files.pythonhosted.org.invalid/x",
            "file:///tmp/x",
        ):
            with self.subTest(url):
                self.pypi.urls = {"url": url}
                self.refused("unexpected download location")

    def test_unreachable_and_malformed_pypi(self):
        with self.assertRaisesRegex(up.UpgradeError, "cannot read"):
            up.find_release(None, opener=Mock(side_effect=OSError("down")))
        for data in (b"[]", b"{}", b"not json", b'{"releases": []}'):
            with self.subTest(data):
                with self.assertRaisesRegex(up.UpgradeError, "cannot read"):
                    up.find_release(
                        None,
                        opener=lambda url, timeout: contextlib.closing(
                            io.BytesIO(data)
                        ),
                    )
        cut = Mock(side_effect=http.client.IncompleteRead(b""))
        with self.assertRaisesRegex(up.UpgradeError, "cannot read"):
            up.find_release(None, opener=cut)
        release = up.find_release("0.11.0", opener=self.pypi)
        with self.assertRaisesRegex(up.UpgradeError, "cannot download"):
            up.download(release, self.run, opener=cut)
        with patch.object(up, "MAX_WHEEL", 3):
            self.refused("larger than expected")


class EnvironmentTest(Base):
    def setUp(self):
        super().setUp()
        self.check = up.check_environment
        patch.stopall()
        os.umask(0o022)
        self.prefix = self.root / "venv"
        (self.prefix / "bin").mkdir(parents=True)
        self.program = self.prefix / "bin" / "kp-sync"
        self.program.write_text("")
        self.direct_url = None
        self.located = up.kp_sync.__file__
        # The record's paths, as pip writes them.
        self.files = [PurePosixPath("../../../bin/kp-sync")]
        (self.prefix / "lib" / "python3" / "site-packages").mkdir(parents=True)

    def environment(
        self, *, command=None, base="/usr", pip=0, replace=True, profile=None
    ):
        distribution = Mock()
        distribution.files = self.files
        distribution.locate_file.side_effect = lambda path: (
            self.located
            if str(path) == "kp_sync/__init__.py"
            else self.prefix / "lib" / "python3" / "site-packages" / path
        )
        distribution.read_text.return_value = self.direct_url
        runner = Mock(
            return_value=subprocess.CompletedProcess([], pip, "", "")
        )
        with (
            patch.object(up.sys, "prefix", str(self.prefix)),
            patch.object(up.sys, "base_prefix", base),
            patch.object(
                up.importlib.metadata,
                "distribution",
                return_value=distribution,
            ),
            patch.object(
                up,
                "installed_executable",
                return_value=str(command or self.program),
            ),
        ):
            return up.check_environment(
                replace=replace, profile=profile, runner=runner
            )

    def test_post_install_needs_this_installations_program(self):
        # A wrapper reporting the same version is not this one.
        wrapper = self.root / "wrapper" / "kp-sync"
        wrapper.parent.mkdir()
        wrapper.write_text("")
        link = self.root / "kp-sync"
        link.symlink_to(self.program)
        with patch.object(up, "_version", return_value=up.kp_sync.__version__):
            with self.assertRaisesRegex(up.UpgradeError, "not this kp-sync"):
                self.environment(command=wrapper, replace=False)
            self.assertEqual(
                self.environment(command=link, replace=False), str(link)
            )
            # Without a record, none can be told apart.
            self.files = None
            with self.assertRaisesRegex(up.UpgradeError, "not this kp-sync"):
                self.environment(command=link, replace=False)

    def test_no_pip_names_this_profiles_post_install(self):
        for profile, words in (("work", "--profile work "), (None, "")):
            with self.assertRaisesRegex(
                up.UpgradeError, f"kp-sync {words}post-install'"
            ):
                self.environment(pip=1, profile=profile)

    def test_ordinary_installation_keeps_its_link(self):
        link = self.root / "kp-sync"
        link.symlink_to(self.program)
        self.assertEqual(self.environment(command=link), str(link))
        self.direct_url = '{"dir_info": {}, "url": "file:///x"}'
        self.environment()

    def test_refused_environments(self):
        with self.assertRaisesRegex(up.UpgradeError, "virtual environment"):
            self.environment(base=str(self.prefix))
        # post-install only needs the units to name this release.
        with patch.object(up, "_version", return_value=up.kp_sync.__version__):
            self.environment(base=str(self.prefix), replace=False)
            self.environment(replace=False, pip=1)
            with self.assertRaisesRegex(up.UpgradeError, "not this kp-sync"):
                self.environment(command="kp-sync", replace=False)
        with patch.object(up, "_version", return_value="0.1.0"):
            with self.assertRaisesRegex(up.UpgradeError, "not this kp-sync"):
                self.environment(replace=False)
        with self.assertRaisesRegex(up.UpgradeError, "no pip"):
            self.environment(pip=1)
        with self.assertRaisesRegex(up.UpgradeError, "not this environment"):
            self.environment(command="kp-sync")
        other = self.root / "other"
        other.write_text("")
        with self.assertRaisesRegex(up.UpgradeError, "not this environment"):
            self.environment(command=other)
        self.direct_url = '{"dir_info": {"editable": true}}'
        for replace in (True, False):
            with self.assertRaisesRegex(up.UpgradeError, "editable"):
                self.environment(replace=replace)
        self.direct_url = "[]"
        with self.assertRaisesRegex(up.UpgradeError, "unreadable"):
            self.environment()
        self.direct_url = None
        self.located = self.root / "elsewhere"
        for replace in (True, False):
            with self.assertRaisesRegex(up.UpgradeError, "checkout"):
                self.environment(replace=replace)


class PostInstallTest(Base):
    def setUp(self):
        super().setUp()
        self.units = self.home / ".config" / "systemd" / "user"
        self.units.mkdir(parents=True)
        (self.units / "kp-sync@t.service").write_text(
            "[Service]\nExecStart=/venv/bin/kp-sync --profile t daemon\n"
        )
        self.entry = (
            self.home / ".local/share/applications"
        ) / "org.keepassxc.KeePassXC.desktop"
        self.entry.parent.mkdir(parents=True)
        self.ready = Mock(return_value=True)

    def post_install(self, **kwargs):
        with (
            contextlib.redirect_stdout(self.output),
            contextlib.redirect_stderr(self.output),
            patch(
                "kp_sync.integration.installed_executable",
                return_value=COMMAND,
            ),
            patch(
                "kp_sync.integration.unit_executable_problem",
                return_value=None,
            ),
        ):
            return up.post_install(
                self.config,
                home=self.home,
                runner=self.system,
                readiness=self.ready,
                **kwargs,
            )

    def test_refreshes_restarts_and_starts_only_enabled_triggers(self):
        self.assertEqual(self.post_install(), 0)
        text = (self.units / "kp-sync@t.service").read_text()
        self.assertIn("KeyringMode=shared", text)
        self.assertEqual(
            self.steps(),
            [
                "stop kp-sync@t.socket kp-sync-hub@t.path",
                "stop kp-sync@t.service",
                "start kp-sync@t.socket kp-sync-hub@t.path",
                "start kp-sync@t.service",
            ],
        )
        self.assertEqual(self.system.ran("daemon-reload")[0][-1],
                         "daemon-reload")  # fmt: skip
        self.assertEqual(self.system.ran("enable"), [])
        self.ready.assert_called_once()
        self.assertFalse(self.entry.exists())

    def steps(self):
        return [
            " ".join(call[2:])
            for call in self.system.calls
            if call[2:3] in (["stop"], ["start"])
        ]

    def test_boundvault_s_action_is_registered_as_this_release_does(self):
        vault = self.system.boundvault = FakeBoundvault()
        old = ["/old/kp-sync", "--profile", "t", "drive-sync", "up"]
        vault.registered = {"kp-sync": {"arrived": old, "timeout": 300}}
        self.assertEqual(self.post_install(), 0)
        wanted = boundvault.registration(COMMAND, ["--profile", "t"])
        # The time limit is the user's.
        self.assertEqual(
            vault.registered["kp-sync"], {**wanted, "timeout": 300}
        )
        vault.changes.clear()
        self.assertEqual(self.post_install(), 0)
        self.assertEqual(vault.changes, [])

    def test_a_profile_file_stays_in_the_registration(self):
        config = dataclasses.replace(
            self.config, profile=None, source=self.home / "p.toml"
        )
        chosen = ["--config", str(self.home / "p.toml")]
        vault = self.system.boundvault = FakeBoundvault()
        vault.registered = {
            "kp-sync": boundvault.registration("/old/kp-sync", chosen)
        }
        with contextlib.redirect_stdout(self.output):
            up._refresh_boundvault(config, COMMAND, self.system)
        self.assertEqual(
            vault.registered["kp-sync"],
            boundvault.registration(COMMAND, chosen),
        )

    def test_every_action_of_the_profile_is_renewed_by_its_name(self):
        vault = self.system.boundvault = FakeBoundvault()
        chosen = ["--profile", "t"]
        old = boundvault.registration("/old/kp-sync", chosen)
        other = boundvault.registration("/old/kp-sync", ["--profile", "o"])
        vault.registered = {"kp-sync": other, "one": old, "two": old}
        self.assertEqual(self.post_install(), 0)
        new = boundvault.registration(COMMAND, chosen)
        self.assertEqual(
            vault.registered, {"kp-sync": other, "one": new, "two": new}
        )

    def test_no_other_boundvault_action_is_touched(self):
        vault = self.system.boundvault = FakeBoundvault()
        other = {"arrived": ["/b/kp-sync", "--profile", "o", "drive-sync"]}
        for registered in ({}, {"kp-sync": other}):
            with self.subTest(registered):
                vault.registered = dict(registered)
                self.assertEqual(self.post_install(), 0)
                self.assertEqual(vault.registered, registered)

    def test_boundvault_s_trouble_does_not_stop_an_upgrade(self):
        vault = self.system.boundvault = FakeBoundvault()
        vault.failing["action"] = (1, "failed", "it is broken")
        self.assertEqual(self.post_install(), 0)
        self.assertRegex(self.output.getvalue(), "WARNING.*it is broken")
        self.ready.assert_called_once()

    def test_the_timer_starts_last_and_stops_first(self):
        # Starting it can synchronize at once, with a daemon that must
        # not be stopped then; and a socket takes its new settings only
        # when it is started again.
        timer = "kp-sync-sync@t.timer"
        self.system.active |= {timer, "kp-sync-sync@t.service"}
        self.assertEqual(self.post_install(), 0)
        self.assertEqual(
            self.steps(),
            [
                f"stop kp-sync@t.socket kp-sync-hub@t.path {timer}",
                "stop kp-sync-sync@t.service",
                "stop kp-sync@t.service",
                "start kp-sync@t.socket kp-sync-hub@t.path",
                "start kp-sync@t.service",
                f"start {timer}",
            ],
        )

    def test_the_triggers_upgrade_stopped_are_started(self):
        self.system.active = set()
        self.system.enabled = set()
        timer = "kp-sync-sync@t.timer"
        self.assertEqual(
            self.post_install(start=["kp-sync@t.socket", timer]), 0
        )
        self.assertEqual(
            self.steps(),
            [
                "start kp-sync@t.socket",
                "start kp-sync@t.service",
                f"start {timer}",
            ],
        )
        (self.units / "kp-sync@t.service").unlink()
        self.system = FakeSystem(self)
        self.system.active = set()
        self.assertEqual(self.post_install(start=["kp-sync@t.socket"]), 0)
        self.assertEqual(self.system.active, {"kp-sync@t.socket"})

    def test_only_this_profiles_triggers_can_be_given(self):
        for unit in ("kp-sync@o.socket", "kp-sync@t.service", "x"):
            with self.assertRaisesRegex(up.UpgradeError, "not this prof"):
                self.post_install(start=[unit])
        self.assertEqual(self.system.calls, [])

    def test_a_failure_starts_everything_again(self):
        before = set(self.system.active)
        for failure in ("stop", "start", "readiness", "signal"):
            with self.subTest(failure):
                self.system = FakeSystem(self)
                self.ready = Mock(return_value=True)
                if failure == "stop":
                    # Unclean: the triggers are stopped by then.
                    self.system.on_stop = Mock(side_effect=ServiceError)
                elif failure == "start":
                    self.system.active.add("kp-sync-sync@t.timer")
                    self.system.fail.add("kp-sync-sync@t.timer")
                elif failure == "readiness":
                    self.ready.return_value = False
                else:
                    self.ready.side_effect = KeyboardInterrupt
                with self.assertRaises((ServiceError, KeyboardInterrupt)):
                    self.post_install()
                self.assertTrue(before <= self.system.active)

    def test_termination_waits_for_the_restart(self):
        # Not lost: reported once the daemon is back, as finished.
        handler = Mock()
        before = signal.signal(signal.SIGHUP, handler)
        self.addCleanup(signal.signal, signal.SIGHUP, before)
        self.system.on_stop = lambda: os.kill(os.getpid(), signal.SIGHUP)
        self.assertEqual(self.post_install(), 0)
        handler.assert_not_called()
        self.assertIs(signal.getsignal(signal.SIGHUP), handler)
        self.assertIn("kp-sync@t.service", self.system.active)
        self.assertIn(
            "interrupted (SIGHUP), but finished", self.output.getvalue()
        )

    def test_an_application_started_while_stopping_refuses(self):
        def start():
            self.processes = {123}

        self.system.on_stop = start
        with self.assertRaisesRegex(up.UpgradeError, "app:keepassxc"):
            self.post_install()
        self.assertIn("kp-sync@t.service", self.system.active)
        self.assertIn("kp-sync@t.socket", self.system.active)

    def test_the_upgrades_lock_is_taken_over(self):
        lock = up.ensure_run_dir() / "upgrade.lock"
        child = (
            "import sys\n"
            "from kp_sync import upgrade as up\n"
            "with up._one_at_a_time(int(sys.argv[1])):\n"
            "    print('held', up.lock_held(up.ensure_run_dir()"
            " / 'upgrade.lock'))\n"
        )

        def run(fd):
            return subprocess.run(
                [sys.executable, "-c", child, str(fd)],
                pass_fds=(fd,),
                env={**os.environ, "PYTHONPATH": str(Path(up.__file__)
                                                     .parents[1])},
                capture_output=True,
                text=True,
                timeout=60,
                stdin=subprocess.DEVNULL,
            )  # fmt: skip

        with file_lock(lock, 0) as fd:
            result = run(fd)
            self.assertEqual(result.stdout, "held True\n", result.stderr)
            # Closing its copy did not release the upgrade's lock.
            self.assertTrue(up.lock_held(lock))
            with open(lock) as other:
                # Another process's lock is not this upgrade's.
                result = run(other.fileno())
                self.assertIn("another kp-sync upgrade", result.stderr)
        with open(self.root / "elsewhere", "w") as stray:
            result = run(stray.fileno())
            self.assertIn("not the upgrade lock", result.stderr)
        self.assertFalse(up.lock_held(lock))

    def test_an_unsafe_desktop_entry_is_reported_and_skipped(self):
        text = "[Desktop Entry]\nExec=/x/kp-sync --profile t run\n"
        self.entry.write_text(text)
        self.entry.chmod(0o664)
        self.assertEqual(self.post_install(), 0)
        self.assertEqual(self.entry.read_text(), text)
        self.assertIn("not refreshed", self.output.getvalue())
        self.assertIn("start kp-sync@t.service", self.steps())

    def test_the_upgrade_handing_over_gives_its_lock(self):
        with file_lock(up.ensure_run_dir() / "upgrade.lock", 0) as fd:
            # Its own copy: post-install closes it.
            self.assertEqual(self.post_install(upgrade_lock=os.dup(fd)), 0)

    def test_not_during_an_upgrade(self):
        with file_lock(up.ensure_run_dir() / "upgrade.lock", 0):
            with self.assertRaisesRegex(up.UpgradeError, "another kp-sync"):
                self.post_install()
        self.assertEqual(self.system.calls, [])

    def test_what_earlier_upgrades_pass_is_still_accepted(self):
        # Kept for good: 0.10.0's upgrade runs the installed release's
        # post-install like this ("Upgrading an installation").
        from kp_sync.cli import main

        argv = [
            "--profile", "t", "post-install",
            "--start", "kp-sync@t.socket", "--start", "kp-sync-hub@t.path",
            "--start", "kp-sync-sync@t.timer", "--upgrade-lock", "3",
        ]  # fmt: skip
        with patch.object(up, "post_install", return_value=0) as run:
            self.assertEqual(main(argv), 0)
        self.assertEqual(
            run.call_args.kwargs.get("start"),
            [
                "kp-sync@t.socket",
                "kp-sync-hub@t.path",
                "kp-sync-sync@t.timer",
            ],
        )
        self.assertEqual(run.call_args.kwargs.get("upgrade_lock"), 3)

    def test_command_line(self):
        from kp_sync.cli import main

        with patch.object(up, "post_install", return_value=0) as run:
            main(["--profile", "t", "post-install", "--start", "a",
                  "--start", "b"])  # fmt: skip
        self.assertEqual(
            run.call_args.kwargs, {"start": ["a", "b"], "upgrade_lock": None}
        )

    def test_each_desktop_entry_is_refreshed_only_when_it_is_ours(self):
        autostart = self.home / ".config/autostart/kp-sync-keepassxc.desktop"
        autostart.parent.mkdir(parents=True)
        mine = "[Desktop Entry]\nExec=/x/kp-sync --profile t run\n"
        cases = (
            (mine, True),
            (mine.replace(" t ", " t2 "), False),
            (mine.replace(" --profile t", ""), False),
            ("[Desktop Entry]\nExec=keepassxc --profile t\n", False),
            (mine + "Hidden=true\n", False),
            (mine + "X-GNOME-Autostart-enabled = false\n", False),
        )
        for first, second in (
            (self.entry, autostart),
            (autostart, self.entry),
        ):
            for text, changed in cases:
                with self.subTest(text, entry=first.name):
                    first.write_text(text)
                    second.unlink(missing_ok=True)
                    self.assertEqual(self.post_install(), 0)
                    self.assertEqual(first.read_text() != text, changed)
                    self.assertFalse(second.exists())

    def test_unreadable_enablement_fails_before_stopping(self):
        self.system.fail.add("is-enabled")
        with self.assertRaises(ServiceError):
            self.post_install()
        self.assertEqual(self.system.ran("stop"), [])

    def test_an_application_refuses_without_a_daemon(self):
        self.processes = {123}
        with self.assertRaisesRegex(up.UpgradeError, "app:keepassxc"):
            self.post_install()
        self.assertEqual(self.system.ran("stop"), [])

    def test_a_lease_refuses_but_a_pending_decision_does_not(self):
        PendingStore(self.run).save("k", "reason")
        with self.daemon(
            {
                "decisions": {"k": {}},
                "leases": {"pending": {"kind": "pending"}},
            }
        ):
            self.assertEqual(self.post_install(), 0)
        before = len(self.system.ran("stop"))
        self.system.active.add("kp-sync@t.service")
        with self.daemon({"leases": {"app:k": {"kind": "app"}}}):
            with self.assertRaisesRegex(up.UpgradeError, "quit the appl"):
                self.post_install()
        self.assertEqual(len(self.system.ran("stop")), before)

    def test_an_unfinished_session_does_not_refuse(self):
        # The restarted daemon finds it again from its record.
        record = self.write_session()
        self.assertEqual(self.post_install(), 0)
        lease = {"leases": {f"session-proc:{record.id}": {"kind": "session"}}}
        self.system.active.add("kp-sync@t.service")
        with self.daemon(lease):
            self.assertEqual(self.post_install(), 0)

    def test_a_kp_access_owner_refuses(self):
        # The release removed its access-op command (relay chapter).
        self.system.app_units.append(
            "kp-sync-access-owner-default-office.service"
        )
        with self.assertRaisesRegex(up.UpgradeError, "migrate to the relay"):
            self.post_install()
        self.assertEqual(self.system.ran("stop"), [])

    def test_a_live_session_refuses(self):
        for lasts in (3600, -1):  # its key may have expired
            self.write_session(pid=os.getpid(), lasts=lasts)
            with self.assertRaisesRegex(up.UpgradeError, "session"):
                self.post_install()
        self.assertEqual(self.system.ran("stop"), [])

    def test_a_real_daemon_is_asked(self):
        self.system.active.add("kp-sync@t.service")
        with self.real_daemon() as controller:
            controller.leases.take("app:memory", "app")
            with self.assertRaisesRegex(up.UpgradeError, "app:memory"):
                self.post_install()
            self.assertEqual(self.system.ran("stop"), [])
            controller.leases.release("app:memory")
            self.assertEqual(self.post_install(), 0)

    def test_triggers_enabled_until_reboot_are_started(self):
        for state, expected in (
            ("enabled", True),
            ("enabled-runtime", True),
            ("disabled", False),
            ("linked", False),
        ):
            runner = Mock(
                return_value=subprocess.CompletedProcess([], 0, state, "")
            )
            self.assertEqual(up._enabled("unit", runner), expected, state)

    def test_without_units_it_explains_and_changes_nothing(self):
        (self.units / "kp-sync@t.service").unlink()
        self.assertEqual(self.post_install(), 0)
        self.assertEqual(self.system.calls, [])
        self.assertIn("install daemon --desktop", self.output.getvalue())

    def test_other_profiles_are_named(self):
        (self.units / "kp-sync@other.service").write_text("")
        (self.units / "kp-sync.service").write_text("")
        (self.units / "kp-sync-sync@third.service").write_text("")
        self.post_install()
        text = self.output.getvalue()
        self.assertIn("profile other also", text)
        self.assertIn("profile (default) also", text)
        self.assertNotIn("third", text)

    def test_an_unready_daemon_fails(self):
        self.ready.return_value = False
        with self.assertRaisesRegex(ServiceError, "did not become ready"):
            self.post_install()


class ScanTest(unittest.TestCase):
    def test_a_process_that_exits_meanwhile_is_skipped(self):
        with tempfile.TemporaryDirectory() as root:
            for pid in ("1", "2"):
                entry = Path(root) / pid
                entry.mkdir()
                (entry / "comm").write_text("app")
                (entry / "cmdline").write_bytes(b"app\0")
            real = Path.read_text

            def read(path, **kwargs):
                if path.parent.name == "1":
                    raise ProcessLookupError(3, "No such process")
                return real(path, **kwargs)

            with patch.object(Path, "read_text", read):
                found = apps.scan_processes(Path(root), ["app"])
        self.assertEqual(found, {2})


class LockTableTest(unittest.TestCase):
    def test_a_lock_skipped_in_one_reading_is_still_seen(self):
        with tempfile.TemporaryDirectory() as root:
            lock = Path(root) / "daemon.lock"
            lock.write_text("")
            metadata = lock.stat()
            key = (
                f"{os.major(metadata.st_dev):02x}:"
                f"{os.minor(metadata.st_dev):02x}:{metadata.st_ino}"
            )
            held = f"2: FLOCK  ADVISORY  WRITE 7 {key} 0 EOF\n"
            other = "1: FLOCK  ADVISORY  WRITE 9 00:00:1 0 EOF\n"
            table = Path(root) / "locks"
            # As the kernel can serve it while other locks change: the
            # held lock skipped in the first reading, not the second.
            readings = iter([other, other + "3: x\n", other + held])
            real = Path.read_text

            def read(path, **kwargs):
                if path == table:
                    return next(readings)
                return real(path, **kwargs)

            with patch.object(Path, "read_text", read):
                self.assertTrue(up.lock_held(lock, table=table))
            # Two identical readings without it: not held, no more read.
            readings = iter([other, other, other + held])
            with patch.object(Path, "read_text", read):
                self.assertFalse(up.lock_held(lock, table=table))
            self.assertEqual(next(readings), other + held)


class ImportTest(unittest.TestCase):
    def test_nothing_is_imported_after_the_installation(self):
        # A late import would load the new release into the old process.
        for module in (up.__file__, sys.modules["kp_sync.log"].__file__):
            tree = ast.parse(Path(module).read_text(encoding="utf-8"))
            late = [
                node.lineno
                for function in ast.walk(tree)
                if isinstance(function, ast.FunctionDef)
                for node in ast.walk(function)
                if isinstance(node, (ast.Import, ast.ImportFrom))
            ]
            self.assertEqual(late, [], module)

    def test_lock_held_never_takes_the_lock(self):
        # A daemon starting meanwhile would fail to take it.
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "lock"
            path.touch()
            with patch.object(fcntl, "flock") as flock:
                self.assertFalse(up.lock_held(path))
            flock.assert_not_called()
            table = Path(root) / "locks"
            info = path.stat()
            key = (
                f"{os.major(info.st_dev):02x}:{os.minor(info.st_dev):02x}:"
                f"{info.st_ino}"
            )
            for line, held in (
                (f"1: FLOCK  ADVISORY  WRITE 1 {key} 0 EOF", True),
                (f"1: -> FLOCK  ADVISORY  WRITE 1 {key} 0 EOF", False),
                (f"1: POSIX  ADVISORY  WRITE 1 {key} 0 EOF", False),
                (f"1: FLOCK  ADVISORY  WRITE 1 {key}9 0 EOF", False),
            ):
                table.write_text(line + "\n")
                self.assertEqual(up.lock_held(path, table=table), held, line)

    def test_lock_held_sees_real_locks_and_creates_nothing(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "lock"
            self.assertFalse(up.lock_held(path))
            self.assertFalse(path.exists())
            path.touch()
            self.assertFalse(up.lock_held(path))
            with path.open("r+") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertTrue(up.lock_held(path))


if __name__ == "__main__":
    unittest.main()
