# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Daemon and session rules found missing by the 2026-12 review."""

import concurrent.futures
import contextlib
import dataclasses
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from kp_sync.access_names import ACCESS_LOCK_FILE
from kp_sync.access_ops import ACCESS_LEASE, AccessOperationError
from kp_sync.access_ops import create_upload
from kp_sync.config import ConfigError, load_config
from kp_sync.daemon.server import Controller, adopt_display
from kp_sync.engine import SyncEngine, SyncResult, session_endpoints
from kp_sync.lock import file_lock
from kp_sync.sessions.records import SessionError, SessionStore
from kp_sync.sessions.session import finish_session, run_session
from kp_sync.state import HistoryState
from kp_sync.ui.none import NoneUI
from tests.fixtures import kdbx4_bytes
from tests.test_baseline import FakeStore
from tests.test_sessions import KEY, FakeAuthKeys, record


def done(value):
    """Return a finished future with a result or an exception."""
    future = concurrent.futures.Future()
    if isinstance(value, Exception):
        future.set_exception(value)
    else:
        future.set_result(value)
    return future


def wait_for(condition, seconds=5):
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        time.sleep(0.01)


class ControllerCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.enterContext(
            patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.root)})
        )
        self.told = self.enterContext(
            patch("kp_sync.daemon.apps.notify_user", autospec=True)
        )
        profile = self.root / "config.toml"
        profile.write_text(
            "key_file = false\n"
            f"hub = {json.dumps(str(self.root / 'pass.kdbx'))}\n"
            '[access]\ndb_path = "/vault/pass.kdbx"\n'
        )
        self.config = load_config(
            profile,
            environ={
                "HOME": str(self.root),
                "XDG_RUNTIME_DIR": str(self.root),
            },
            hostname="alpha",
        )

    def controller(self):
        class Engine:
            def sync(self, *, dry_run=False):
                return SyncResult(
                    current=None, action="unchanged", classifications={}
                )

        controller = Controller(
            self.config, engine_factory=lambda ui: Engine()
        )
        self.assertTrue(controller.directory.is_relative_to(self.root))
        self.addCleanup(controller.watch.close)
        self.addCleanup(lambda: controller.pool.shutdown(wait=True))
        self.addCleanup(lambda: controller.requests.shutdown(wait=True))
        return controller

    def session(self, directory, **kwargs):
        """Save a writable session's record and make its folder."""
        rec = record(mode="rw", **kwargs)
        store = SessionStore(directory)
        store.save(rec)
        staging = store.staging_path(rec.id)
        staging.mkdir()
        return rec, staging / self.config.db_name


class SchedulingTest(ControllerCase):
    def test_a_dry_run_keeps_the_waiting_trigger(self):
        controller = self.controller()
        controller.triggers.trigger()
        controller.sync({"dry_run": True})
        self.assertIsNotNone(controller.triggers.due)
        controller.sync()
        self.assertIsNone(controller.triggers.due)

    def test_an_engine_that_cannot_be_made_is_not_retried_at_once(self):
        controller = self.controller()
        self.config.hub.write_bytes(b"saved")
        controller.engine_factory = Mock(side_effect=RuntimeError("no"))
        with self.assertRaisesRegex(RuntimeError, "no"):
            controller.sync()
        controller.tick()
        self.assertIsNone(controller.triggers.due)

    def test_a_stopped_daemon_leaves_no_run_to_join(self):
        controller = self.controller()
        controller.pool.shutdown()
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                controller.queue_sync()
        self.assertIsNone(controller.queued_sync)
        joined = []

        def refuse(*args):
            joined.append(controller.queue_sync())
            raise RuntimeError("shut down")

        with patch.object(controller.pool, "submit", side_effect=refuse):
            with self.assertRaises(RuntimeError):
                controller.queue_sync()
        self.assertTrue(joined[0].cancelled())

    def launch(self, failure):
        controller = self.controller()
        controller.apps = Mock()
        controller.apps.activate_existing.return_value = None
        controller.apps.refresh.return_value = []
        with patch.object(
            controller, "queue_sync", autospec=True, return_value=failure
        ):
            result = controller.handle({"command": "run", "ui": "none"})
        controller.apps.start.assert_called_once()
        return result

    def test_a_failed_pre_sync_launches_the_existing_hub(self):
        with self.assertRaisesRegex(RuntimeError, "synthetic"):
            self.launch(done(RuntimeError("synthetic")))
        self.config.hub.write_bytes(b"usable")
        result = self.launch(done(RuntimeError("synthetic")))
        self.assertEqual(result["action"], "pre-sync failed")
        self.assertIn("synthetic", self.told.call_args.args[0])

    def test_a_refused_hub_is_never_opened(self):
        self.config.hub.write_bytes(b"on unencrypted storage")
        with self.assertRaisesRegex(ConfigError, "not encrypted"):
            self.launch(done(ConfigError("not encrypted")))
        self.told.assert_not_called()

    def test_a_stopping_daemon_launches_nothing(self):
        self.config.hub.write_bytes(b"usable")
        cancelled = concurrent.futures.Future()
        cancelled.cancel()
        with self.assertRaises(concurrent.futures.CancelledError):
            self.launch(cancelled)

    def test_a_failed_unmount_tells_why(self):
        controller = self.controller()
        drive = SimpleNamespace(identity="S:F", mountpoint=self.root / "usb")
        failure = subprocess.CalledProcessError(
            32, ["umount"], stderr="umount: target is busy\n"
        )
        with (
            patch(
                "kp_sync.daemon.server.list_drives",
                autospec=True,
                return_value=[drive],
            ),
            patch("subprocess.run", side_effect=failure) as run,
            self.assertRaisesRegex(RuntimeError, "target is busy"),
        ):
            controller.handle({"command": "eject", "drive_id": "S:F"})
        self.assertTrue(run.call_args.kwargs["capture_output"])

    def depart(self, attached, **request):
        """Handle a request with these drives (name to folder)."""
        controller = self.controller()
        drives = [
            SimpleNamespace(identity=name, mountpoint=self.root / folder)
            for name, folder in attached.items()
        ]
        done_sync = done({"action": "unchanged"})
        with (
            patch(
                "kp_sync.daemon.server.list_drives",
                autospec=True,
                return_value=drives,
            ),
            patch.object(
                controller, "queue_sync", autospec=True, return_value=done_sync
            ) as self.synced,
            patch.object(controller, "_down", autospec=True),
            patch(
                "kp_sync.daemon.server.detach_drive", autospec=True
            ) as detached,
            patch("subprocess.run") as self.unmounted,
        ):
            controller.handle(request)
        return detached.call_args.args[1]

    def test_without_an_argument_the_only_drive_leaves(self):
        for command in ("eject", "detach", "down"):
            with self.subTest(command=command):
                self.assertEqual(
                    self.depart({"S:F": "usb"}, command=command), "S:F"
                )
        self.depart({"S:F": "usb"}, command="eject")
        self.assertEqual(
            self.unmounted.call_args.args[0][-1], str(self.root / "usb")
        )

    def test_without_an_argument_and_a_drive_it_says_so(self):
        for command in ("eject", "detach", "down"):
            with self.subTest(command=command):
                with self.assertRaisesRegex(
                    RuntimeError, "^no key drive is attached$"
                ):
                    self.depart({}, command=command)
                self.synced.assert_not_called()

    def test_the_profile_asked_is_named(self):
        self.config = dataclasses.replace(self.config, profile="beta")
        with self.assertRaisesRegex(
            RuntimeError, "^no key drive is attached to profile beta$"
        ):
            self.depart({}, command="eject")
        with self.assertRaisesRegex(
            RuntimeError, "kp-sync --profile beta eject MOUNTPOINT"
        ):
            self.depart({"S:F": "one", "T:G": "two"}, command="eject")

    def test_several_drives_are_listed_and_one_can_be_named(self):
        both = {"S:F": "one", "T:G": "two"}
        with self.assertRaises(RuntimeError) as caught:
            self.depart(both, command="eject")
        message = str(caught.exception)
        self.assertIn("kp-sync eject MOUNTPOINT", message)
        self.assertIn(f"{self.root / 'one'}, {self.root / 'two'}", message)
        self.synced.assert_not_called()
        self.unmounted.assert_not_called()
        two = str(self.root / "two")
        self.assertEqual(
            self.depart(both, command="eject", mountpoint=two), "T:G"
        )
        with self.assertRaisesRegex(RuntimeError, "no key drive at .*/other"):
            self.depart(
                both, command="eject", mountpoint=str(self.root / "other")
            )

    def test_a_drive_not_attached_is_refused_before_the_sync(self):
        with self.assertRaisesRegex(RuntimeError, "T:G: it is not attached"):
            self.depart({"S:F": "usb"}, command="eject", drive_id="T:G")
        self.synced.assert_not_called()
        # Its event may come after its record has gone.
        self.assertEqual(
            self.depart({}, command="detach", drive_id="T:G"), "T:G"
        )


class DisplayTest(unittest.TestCase):
    def adopt(self, present, offered):
        with patch.dict(os.environ, present, clear=True):
            adopt_display(offered)
            return dict(os.environ)

    def test_a_forwarded_display_never_replaces_the_desktop(self):
        forwarded = {"DISPLAY": "localhost:10.0", "XAUTHORITY": "/ssh"}
        for present in (
            {"DISPLAY": ":0", "XAUTHORITY": "/desktop"},
            {"WAYLAND_DISPLAY": "wayland-0"},
        ):
            self.assertEqual(self.adopt(present, forwarded), present)
        self.assertEqual(self.adopt({}, forwarded), forwarded)

    def test_a_later_ssh_login_replaces_an_ended_one(self):
        later = {"DISPLAY": "localhost:11.0"}
        self.assertEqual(
            self.adopt({"DISPLAY": "localhost:10.0"}, later), later
        )

    def test_a_desktop_replaces_any_display(self):
        for display in (":1", "unix:1"):
            self.assertEqual(
                self.adopt(
                    {"DISPLAY": "localhost:10.0"}, {"DISPLAY": display}
                ),
                {"DISPLAY": display},
            )


class RelayAccessTest(ControllerCase):
    PATH = "/vault/pass.kdbx"

    def request(self, operation, **fields):
        return {
            "command": "access-op",
            "operation": operation,
            "db_path": self.PATH,
            "ui": "none",
            **fields,
        }

    def staged(self, controller):
        staging = controller.directory / "staging"
        staging.mkdir(mode=0o700)
        database = staging / "pass.kdbx"
        database.write_bytes(kdbx4_bytes(b"before"))
        return database

    def test_a_save_is_accepted_without_the_cloud(self):
        controller = self.controller()
        database = self.staged(controller)
        offline = done({"action": "committed", "missing": ["cloud:x"]})
        saved = kdbx4_bytes(b"saved")
        who = {"identified_user": "alice"}
        # The first write also takes a lease that had expired.
        with patch.object(
            controller, "queue_sync", autospec=True, return_value=offline
        ) as sync:
            upload = create_upload(self.config, controller.directory, saved)
            temporary = self.PATH + ".tmp"
            controller.handle(
                self.request(
                    "PUT", file_path=temporary, upload_id=upload, **who
                )
            )
            self.assertIn(ACCESS_LEASE, controller.leases.leases)
            sync.assert_called_once()
            controller.handle(
                self.request("DELETE", file_path=self.PATH, **who)
            )
            controller.handle(
                self.request(
                    "MOVE", file_path=temporary, destination=self.PATH, **who
                )
            )
            self.assertEqual(sync.call_count, 2)
        self.assertEqual(database.read_bytes(), saved)

    def test_a_failed_begin_or_end_leaves_no_lease(self):
        controller = self.controller()
        database = self.staged(controller)
        failed = done(RuntimeError("synthetic"))
        for operation in ("BEGIN", "END"):
            with (
                self.subTest(operation),
                patch.object(
                    controller,
                    "queue_sync",
                    autospec=True,
                    return_value=failed,
                ),
            ):
                with self.assertRaisesRegex(RuntimeError, "synthetic"):
                    controller.handle(self.request(operation))
                self.assertNotIn(ACCESS_LEASE, controller.leases.leases)
                self.assertTrue(database.exists())
        incomplete = done({"action": "committed", "missing": ["cloud:x"]})
        with patch.object(
            controller, "queue_sync", autospec=True, return_value=incomplete
        ):
            with self.assertRaisesRegex(AccessOperationError, "pre-sync"):
                controller.handle(self.request("BEGIN"))
        self.assertNotIn(ACCESS_LEASE, controller.leases.leases)


class RetirementTest(ControllerCase):
    IDENTITY = "session:kp-access"

    def test_cleanup_waits_for_the_relay_outside_the_tick(self):
        controller = self.controller()
        store = controller.sessions.store
        store.prepare_retirement(self.IDENTITY, "access")
        controller.triggers.idle_exit = 0
        retired = []

        def retire(identity):
            state = HistoryState()
            state.retire(identity, "alpha")
            state.save(controller.directory / "state.json")
            retired.append(identity)
            return {"shared_stores": {}, "publication_error": None}

        controller._engine = lambda ui: SimpleNamespace(retire_session=retire)
        submit = self.enterContext(
            patch.object(
                controller.requests,
                "submit",
                side_effect=controller.requests.submit,
            )
        )
        with file_lock(controller.directory / ACCESS_LOCK_FILE, 1):
            started = time.monotonic()
            for _ in range(3):
                controller.next_session_scan = 0
                # Not idle while the cleanup is unfinished.
                self.assertFalse(controller.tick())
            self.assertLess(time.monotonic() - started, 1)
            self.assertTrue(controller.retiring)
        wait_for(lambda: not controller.retiring)
        submit.assert_called_once()
        self.assertEqual(retired, [self.IDENTITY])
        self.assertEqual(store.pending_retirements(), [])

    def test_failed_cleanup_is_tried_again_later(self):
        controller = self.controller()
        now = [1000.0]
        controller.clock = lambda: now[0]
        controller.sessions.store.prepare_retirement(self.IDENTITY, "access")
        attempts = []

        def fail(identity):
            attempts.append(identity)
            raise OSError("synthetic")

        controller._engine = lambda ui: SimpleNamespace(retire_session=fail)
        for expected, step in ((1, 0), (1, 3), (2, 10)):
            now[0] += step
            controller._start_retirements(now[0])
            wait_for(lambda: not controller.retiring)
            self.assertEqual(len(attempts), expected)

    def test_a_damaged_record_does_not_block_another_retirement(self):
        directory = self.controller().directory
        store = SessionStore(directory)
        store.ensure()
        store.record_path("99999999").write_text("damaged")
        identity = "session:remote:aabbccdd"
        store.prepare_retirement(identity, "aabbccdd")
        engine = SyncEngine(
            self.config,
            (),
            run_directory=directory,
            ui=NoneUI(),
            baseline_stores=(),
        )
        engine.retire_session(identity)
        self.assertIn(
            identity, HistoryState.load(directory / "state.json").retirements
        )


class SessionCopyTest(ControllerCase):
    def setUp(self):
        super().setUp()
        self.store = FakeStore(self.root / "store")

    def engine(self, directory):
        return SyncEngine(
            self.config,
            session_endpoints(self.config, directory),
            run_directory=directory,
            ui=NoneUI(),
            baseline_stores=(self.store,),
        )

    def test_a_link_never_leads_outside_the_session(self):
        directory = self.controller().directory
        self.config.hub.write_bytes(kdbx4_bytes(b"hub" * 9))
        rec, database = self.session(directory)
        database.write_bytes(self.config.hub.read_bytes())
        self.engine(directory).sync()
        private = self.root / "private.kdbx"
        private.write_bytes(self.config.hub.read_bytes())
        database.unlink()
        database.symlink_to(private)
        self.config.hub.write_bytes(kdbx4_bytes(b"new" * 9))
        outcome = self.engine(directory).sync()
        self.assertEqual(outcome.classifications[rec.identity], "missing")
        self.assertEqual(private.read_bytes(), kdbx4_bytes(b"hub" * 9))
        self.assertTrue(database.is_symlink())

    def test_a_link_put_there_before_the_read_is_refused(self):
        directory = self.controller().directory
        private = self.root / "private.kdbx"
        private.write_bytes(b"private")
        _, database = self.session(directory)
        database.symlink_to(private)
        endpoint = session_endpoints(self.config, directory)[0]
        with (
            patch.object(endpoint, "_validate_target"),
            self.assertRaisesRegex(RuntimeError, "cannot fetch"),
        ):
            endpoint.fetch(self.root / "fetched")

    def test_anything_in_place_of_the_copy_leaves_the_daemon_running(self):
        controller = self.controller()
        rec, database = self.session(controller.directory)
        database.mkdir()
        controller._refresh_sessions(force=True)
        self.assertIsNone(controller.triggers.due)
        database.rmdir()
        database.write_bytes(b"saved")
        controller._refresh_sessions(force=True)
        self.assertIsNotNone(controller.triggers.due)

    def test_an_endless_link_does_not_stop_the_daemon(self):
        controller = self.controller()
        rec, database = self.session(controller.directory)
        database.symlink_to("/dev/zero")
        controller._refresh_sessions(force=True)
        self.assertIsNone(controller.session_signatures[rec.id])

    def test_a_copy_the_post_sync_did_not_read_is_kept(self):
        controller = self.controller()
        manager = controller.sessions
        manager.authkeys = FakeAuthKeys()
        rec, database = self.session(controller.directory)
        unread = {
            "action": "unchanged",
            "missing": [],
            "classifications": {rec.identity: "missing"},
        }
        left = database.with_name("pass.kdbx\n.tmp")
        left.write_bytes(b"the remote's save")
        with patch("kp_sync.sessions.session.error") as reported:
            self.assertFalse(finish_session(manager, rec, lambda: unread))
        self.assertIn(r"'pass.kdbx\n.tmp'", reported.call_args.args[0])
        with patch.object(
            controller, "queue_sync", autospec=True, return_value=done(unread)
        ):
            controller._close_dead_session(rec)
        self.assertTrue(left.exists())
        left.unlink()
        self.assertTrue(finish_session(manager, rec, lambda: unread))

    def test_an_ending_session_removed_meanwhile_is_no_error(self):
        controller = self.controller()

        class Closing(dict):
            """Its worker finishes while the tick looks at it."""

            def __iter__(self):
                found = list(super().__iter__())
                self.clear()
                return iter(found)

        controller.closing_sessions = Closing({"aabbccdd": True})
        controller._refresh_sessions(force=True)


class RunSessionTest(ControllerCase):
    """The session client with ssh, the daemon and keys replaced."""

    def run_session(
        self, *, setup=0, waits=(0,), renew=None, tamper=None, key=None
    ):
        config = SimpleNamespace(
            profile=None,
            hub=self.config.hub,
            key_file=key,
            db_name="pass.kdbx",
            host="alpha",
            sessions={
                "enabled": True,
                "default_mode": "rw",
                "session_key_ttl": 3600,
                "tunnel_port": 2222,
                "mount_dir": "~/kp",
            },
            ui={"mode": "none"},
            sync={"lock_timeout": 1},
        )
        config.hub.write_bytes(b"hub")
        host_key = self.root / "host.pub"
        host_key.write_text(KEY + "\n")
        sessions = self.root / "kp-sync" / "sessions"
        self.sessions = sessions
        client = Mock()
        client.watching.side_effect = lambda _: contextlib.nullcontext(
            threading.Event()
        )
        client.connect.return_value.receive.return_value = {
            "type": "result",
            "result": {},
        }
        client.request.side_effect = RuntimeError("no daemon")
        self.client = client

        def runner(argv, **kwargs):
            if argv[0] == "ssh-keygen":
                if setup is None:
                    return SimpleNamespace(returncode=1, stderr="synthetic")
                private = Path(argv[-1])
                private.write_text("synthetic\n")
                Path(argv[-1] + ".pub").write_text(KEY + "\n")
                return SimpleNamespace(returncode=0, stderr="")
            if tamper is not None:
                next(sessions.glob("*/pass.kdbx")).write_bytes(tamper)
            return SimpleNamespace(returncode=setup, stderr="")

        process = Mock(pid=os.getpid(), stdin=None)
        process.wait.side_effect = list(waits)
        process.poll.return_value = 0
        with (
            patch(
                "kp_sync.sessions.session.find_bwrap", return_value="/bwrap"
            ),
            patch(
                "kp_sync.sessions.session.find_sftp_server",
                return_value="/sftp-server",
            ),
            patch("kp_sync.sessions.session.stop_ssh", autospec=True),
            patch(
                "kp_sync.sessions.session.SessionManager.renew",
                side_effect=renew,
            ),
            patch("kp_sync.daemon.client.LeaseConnection.ensure"),
            patch("kp_sync.sessions.session.error") as self.reported,
        ):
            return run_session(
                config,
                "remote.example",
                client=client,
                runner=runner,
                popen=lambda *args, **kwargs: process,
                executable="/usr/bin/kp-sync",
                authkeys=FakeAuthKeys(),
                host_key=host_key,
            )

    def test_a_failed_setup_leaves_nothing_behind(self):
        for setup, message in ((None, "ssh-keygen"), (255, "remote setup")):
            with self.subTest(setup=setup):
                with self.assertRaisesRegex(SessionError, message):
                    self.run_session(setup=setup)
                self.assertEqual(list(self.sessions.iterdir()), [])
                self.client.request.assert_not_called()

    def test_a_half_staged_session_leaves_nothing_behind(self):
        key = self.root / "pass.keyx"
        key.write_bytes(b"key")
        key.chmod(0)
        with self.assertRaises(PermissionError):
            self.run_session(key=key)
        self.assertEqual(list(self.sessions.iterdir()), [])
        self.client.request.assert_not_called()

    def test_a_copy_changed_during_setup_is_synchronized(self):
        with self.assertRaisesRegex(SessionError, "remote setup"):
            self.run_session(setup=255, tamper=b"changed")
        self.client.request.assert_called_once()
        kept = next(self.sessions.glob("*/pass.kdbx"))
        self.assertEqual(kept.read_bytes(), b"changed")

    def test_a_key_not_renewed_does_not_end_the_session(self):
        late = subprocess.TimeoutExpired("ssh", 2)
        attempts = []

        def renew(rec):
            attempts.append(rec)
            if len(attempts) < 3:
                raise SessionError("authorized_keys kept changing")
            return rec

        self.assertEqual(
            self.run_session(waits=(late, late, late, 7), renew=renew), 7
        )
        self.assertEqual(len(attempts), 3)
        told = [call.args[0] for call in self.reported.call_args_list]
        self.assertEqual(
            sum("key not renewed" in message for message in told), 1
        )


if __name__ == "__main__":
    unittest.main()
