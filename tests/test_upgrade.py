# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Tests for upgrade and post-install with fake pip and systemd."""

import ast
import contextlib
import fcntl
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from kp_sync import upgrade as up
from kp_sync.config import load_config
from kp_sync.lock import file_lock
from kp_sync.pending import PendingStore
from kp_sync.services import ServiceError

WHEEL = b"synthetic wheel"
DIGEST = hashlib.sha256(WHEEL).hexdigest()
COMMAND = "/venv/bin/kp-sync"


def _urls(version, *, url=None, digest=DIGEST):
    name = f"kp_sync-{version}-py3-none-any.whl"
    return [
        {"filename": f"kp_sync-{version}.tar.gz"},
        {
            "filename": name,
            "url": url or f"https://files.pythonhosted.org/p/{name}",
            "digests": {"sha256": digest},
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
            data = json.dumps({"releases": self.releases}).encode()
        elif url.endswith("/json"):
            version = url.split("/")[-2]
            data = json.dumps({"urls": _urls(version, **self.urls)}).encode()
        else:
            data = self.wheel
        return contextlib.closing(io.BytesIO(data))


class FakeSystem:
    """Answers systemctl, pip and kp-sync, recording every call."""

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
        self.fail = set()
        self.post_install = 0
        self.on_stop = None
        self.on_install = None

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        out, code = "", 0
        if argv[:2] == ["systemctl", "--user"]:
            out, code = self.systemctl(argv[2:])
        elif "pip" in argv:
            out, code = self.pip(argv[argv.index("pip") + 1 :])
        elif argv == [COMMAND, "--version"]:
            out = f"kp-sync {self.installed}\n"
        elif argv[-1] == "post-install":
            code = self.post_install
            self.test.assertFalse(
                up.lock_held(self.test.run / "daemon.lock"),
                "the locks must be released before post-install",
            )
        return subprocess.CompletedProcess(argv, code, out, "failed")

    def systemctl(self, args):
        action, units = args[0], args[1:]
        if (action, "systemctl") in self.fail:
            return "", 1
        if action == "is-active":
            active = units[0] in self.active
            return ("active\n", 0) if active else ("inactive\n", 3)
        if action == "is-enabled":
            on = units[0] in self.enabled
            return ("enabled\n", 0) if on else ("disabled\n", 1)
        if action == "stop":
            self.active -= set(units)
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
            return self.pip_check, 1 if self.pip_check else 0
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
        for target, value in (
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

    def write_lease(self, name="drive:X", kind="drive"):
        row = {"name": name, "kind": kind, "owner": None, "expires": None}
        path = self.run / "leases.json"
        path.write_text(json.dumps({"version": 1, "leases": [row]}))
        path.chmod(0o600)

    @contextlib.contextmanager
    def daemon(self, status):
        """A running daemon: its lock held, answering ``status``."""
        with (
            file_lock(self.run / "daemon.lock", 0),
            patch.object(up, "Client") as client,
        ):
            client.return_value.request.return_value = status
            yield client


class UpgradeTest(Base):
    def test_installs_with_everything_stopped_then_hands_over(self):
        self.assertEqual(self.upgrade(), 0)
        calls = self.system.calls
        last = [COMMAND, "--profile", "t", "post-install"]
        self.assertEqual(calls[-1], last)
        stops = [call[3:] for call in self.system.ran("stop")]
        self.assertEqual(
            stops,
            [
                ["kp-sync@t.socket", "kp-sync-hub@t.path"],
                ["kp-sync@t.service"],
            ],
        )
        # post-install starts them, with the new release's code.
        self.assertEqual(self.system.ran("start"), [])
        self.assertIn(DIGEST, self.output.getvalue())
        self.assertEqual(list(self.run.glob("upgrade.*")), [])

    def test_pip_uses_the_verified_wheel_in_isolated_mode(self):
        self.upgrade()
        call = self.system.ran("pip", "install", "--quiet")[-1]
        self.assertEqual(call[:4], [sys.executable, "-I", "-m", "pip"])
        self.assertIn("only-if-needed", call)
        wheels = [word for word in call if word.endswith(".whl")]
        self.assertEqual(len(wheels), 1)
        self.assertTrue(wheels[0].startswith(str(self.run)))

    def test_configured_lookup_keeps_its_extra(self):
        self.config.credentials["keepassxc"] = {"url": "https://x.invalid"}
        self.upgrade()
        call = self.system.ran("pip", "install", "--quiet")[-1]
        self.assertTrue(any(word.endswith(".whl[keepassxc]") for word in call))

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

    def test_status_never_activates_the_daemon(self):
        with patch.object(up, "Client") as client:
            self.upgrade()
            client.assert_not_called()
        with self.daemon({}) as client:
            up.read_status(self.config, self.run)
            client.return_value.request.assert_called_once_with(
                "status", activate=False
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
                self.assertEqual(self.system.active, {"kp-sync@t.socket"})
                self.assertEqual(self.system.ran("post-install"), [])
                self.assertTrue(self.system.ran("reset-failed"))
                self.assertFalse(up.lock_held(self.run / "daemon.lock"))

    def test_an_interrupt_starts_the_triggers_again(self):
        self.system.on_install = Mock(side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            self.upgrade()
        self.assertIn("kp-sync@t.socket", self.system.active)
        self.assertFalse(up.lock_held(self.run / "daemon.lock"))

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

    def test_versions(self):
        self.refused("X.Y.Z", "../1")
        self.refused("has no post-install", "0.8.1")
        self.assertEqual(self.upgrade("0.9.0"), 0)
        self.assertIn("nothing to install", self.output.getvalue())
        self.pypi.releases = {"0.8.1": [{}]}
        self.assertEqual(self.upgrade(), 0)
        self.assertIn("installed version is newer", self.output.getvalue())
        self.assertEqual(self.system.ran("stop"), [])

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

    def environment(self, *, command=None, base="/usr", pip=0):
        distribution = Mock()
        distribution.locate_file.return_value = self.located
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
            return up.check_environment(runner=runner)

    def test_ordinary_installation_keeps_its_link(self):
        link = self.root / "kp-sync"
        link.symlink_to(self.program)
        self.assertEqual(self.environment(command=link), str(link))
        self.direct_url = '{"dir_info": {}, "url": "file:///x"}'
        self.environment()

    def test_refused_environments(self):
        with self.assertRaisesRegex(up.UpgradeError, "virtual environment"):
            self.environment(base=str(self.prefix))
        with self.assertRaisesRegex(up.UpgradeError, "no pip"):
            self.environment(pip=1)
        with self.assertRaisesRegex(up.UpgradeError, "not this environment"):
            self.environment(command="kp-sync")
        other = self.root / "other"
        other.write_text("")
        with self.assertRaisesRegex(up.UpgradeError, "not this environment"):
            self.environment(command=other)
        self.direct_url = '{"dir_info": {"editable": true}}'
        with self.assertRaisesRegex(up.UpgradeError, "editable"):
            self.environment()
        self.direct_url = "[]"
        with self.assertRaisesRegex(up.UpgradeError, "unreadable"):
            self.environment()
        self.direct_url = None
        self.located = self.root / "elsewhere"
        with self.assertRaisesRegex(up.UpgradeError, "checkout"):
            self.environment()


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

    def post_install(self):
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
            )

    def test_refreshes_restarts_and_starts_only_enabled_triggers(self):
        self.assertEqual(self.post_install(), 0)
        text = (self.units / "kp-sync@t.service").read_text()
        self.assertIn("KeyringMode=shared", text)
        self.assertEqual(
            self.system.ran("start"),
            [
                [
                    "systemctl",
                    "--user",
                    "start",
                    "kp-sync@t.socket",
                    "kp-sync-hub@t.path",
                ],
                ["systemctl", "--user", "start", "kp-sync@t.service"],
            ],
        )
        stop = self.system.calls.index(self.system.ran("stop")[0])
        start = self.system.calls.index(self.system.ran("start")[0])
        self.assertLess(stop, start)
        self.assertEqual(self.system.ran("enable"), [])
        self.ready.assert_called_once()
        self.assertFalse(self.entry.exists())

    def test_desktop_entries_only_when_they_are_this_profiles(self):
        mine = "[Desktop Entry]\nExec=/x/kp-sync --profile t run\n"
        for text, changed in (
            (mine, True),
            (mine.replace(" t ", " t2 "), False),
            (mine.replace(" --profile t", ""), False),
            ("[Desktop Entry]\nExec=keepassxc --profile t\n", False),
        ):
            with self.subTest(text):
                self.entry.write_text(text)
                self.assertEqual(self.post_install(), 0)
                self.assertEqual(self.entry.read_text() != text, changed)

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

    def test_lock_held_neither_creates_nor_keeps_the_lock(self):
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
