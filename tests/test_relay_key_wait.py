# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""A relay whose key file comes with a key drive."""

import contextlib
import fcntl
import io
import os
import signal
import threading
import time
from unittest import mock

from kp_sync import services
from kp_sync.access_ops import COPIES_NOT_REACHED
from kp_sync.daemon.client import DaemonRefused
from kp_sync.gui import relay_setup
from kp_sync.relay import service, waiting
from tests.fixtures import kdbx4_bytes
from tests.test_relay_service import DaemonClient, ServeBase


class KeyWaitTest(ServeBase):
    def setUp(self):
        super().setUp()
        self.key_file = self.runtime / "boundvault/kp-sync/pass.key"
        self.key_file.parent.mkdir(parents=True)
        self.enterContext(
            mock.patch.dict(os.environ, XDG_RUNTIME_DIR=str(self.runtime))
        )
        for name in ("KEY_POLL", "BEGIN_RETRY", "ARRIVAL_RETRY"):
            self.enterContext(mock.patch.object(service, name, 0.02))

    def plug(self, content=b"KEY BYTES"):
        self.key_file.write_bytes(content)

    def notices(self):
        return [x for x in self.log.lines if "The relay office waits" in x]

    def ended(self, status):
        self.thread.join(60)
        self.assertFalse(self.thread.is_alive())
        self.assertEqual(self.result["status"], status, self.log.lines)

    def held_back(self, count=1):
        """The relay waits (for the ``count``-th time)."""
        deadline = time.monotonic() + 20
        while (
            len([x for x in self.log.lines if "office: waiting: the" in x])
            < count
        ):
            self.assertLess(time.monotonic(), deadline, self.log.lines)
            time.sleep(0.01)

    def status_lines(self, config):
        out = io.StringIO()

        def runner(argv, **_):
            return mock.Mock(returncode=0, stdout="active\n", stderr="")

        with contextlib.redirect_stdout(out):
            self.assertEqual(
                services.manage_service(
                    config, "status", "relay", "office", runner=runner
                ),
                0,
            )
        [row] = relay_setup.relays(config, runner=runner)
        self.assertEqual(row["state"], "active")
        return out.getvalue().splitlines(), row["waiting"]

    def test_it_waits_without_a_lease_and_goes_on(self):
        self.start_relay()
        self.held_back()
        lines, shown = self.status_lines(self.config)
        self.assertEqual(len(lines), 2)
        self.assertIn("comes with a key drive; plug it in", lines[1])
        self.assertIn("comes with a key drive; plug it in", shown)
        time.sleep(0.2)
        # Nothing was asked of the daemon, which would take the lease.
        self.assertEqual(self.client.requests, [])
        self.plug()
        self.listening()
        self.assertEqual(self.client.operations(), ["BEGIN"])
        self.assertEqual(self.https("GET")[0], 200)
        self.assertEqual(
            (self.remote / "keys" / "pass.keyx").read_bytes(), b"KEY BYTES"
        )
        self.assertEqual(self.notices(), [])
        self.assertFalse([x for x in self.log.lines if x.startswith("ERROR")])
        # A drive that leaves now changes nothing.
        self.key_file.unlink()
        lines, shown = self.status_lines(self.config)
        self.assertEqual((len(lines), shown), (1, None))
        self.assertEqual(self.https("GET")[0], 200)
        self.stop.set()
        self.ended(0)

    def test_a_stop_ends_the_waiting(self):
        self.start_relay()
        self.held_back()
        with open(self.run_dir / "relay.lock") as lock:
            with self.assertRaises(BlockingIOError):  # upgrades see it
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.stop.set()
        self.ended(0)
        self.assertEqual(self.client.requests, [])

    def test_a_signal_ends_the_waiting(self):
        config = self.load()
        run_dir = service.ensure_private_directory(self.runtime / "kp-sync")
        before = {
            number: signal.getsignal(number)
            for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
        }
        self.addCleanup(
            lambda: [signal.signal(n, h) for n, h in before.items()]
        )

        def terminate():
            self.held_back()
            os.kill(os.getpid(), signal.SIGTERM)

        # Never the signal's default action, which would end the tests.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        threading.Thread(target=terminate, daemon=True).start()
        guard = threading.Event()
        timer = threading.Timer(30, guard.set)
        timer.start()
        self.addCleanup(timer.cancel)
        client = DaemonClient(config, run_dir)
        with mock.patch.object(service, "KEY_POLL", 25):
            started = time.monotonic()
            status = service.run_relay(
                config,
                "office",
                client=client,
                stop=guard,
                units=lambda pattern: [],
                notice=self.log.info,
            )
        self.assertEqual(status, 0)
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(client.requests, [])

    def test_a_long_wait_is_notified_once(self):
        with mock.patch.object(service, "KEY_NOTICE", 0.1):
            self.start_relay()
            self.assertTrue(self.log.seen("The relay office waits"))
            time.sleep(0.3)
        self.assertEqual(len(self.notices()), 1)

    def test_what_a_killed_relay_left_does_not_hide_the_waiting(self):
        config = self.load()
        path = waiting.socket_path(self.runtime / "kp-sync")
        path.parent.mkdir(parents=True, mode=0o700)
        path.parent.parent.chmod(0o700)
        path.write_bytes(b"")
        self.start_relay(config)
        self.held_back()
        self.assertEqual(path, waiting.socket_path(self.run_dir))
        self.assertIsNotNone(self.status_lines(config)[1])

    def test_a_cut_save_is_completed_only_after_the_wait(self):
        config = self.load()
        run_dir = service.ensure_private_directory(self.runtime / "kp-sync")
        staging, _, _ = service.access_paths(config, run_dir)
        (staging / "pass.kdbx.tmp").write_bytes(kdbx4_bytes(b"newer"))
        self.start_relay(config)
        self.held_back()
        self.assertEqual(self.client.requests, [])
        self.plug()
        self.listening()
        self.assertEqual(self.client.operations(), ["MOVE", "BEGIN"])

    def test_a_drive_that_leaves_before_begin_is_waited_for_again(self):
        config = self.load()
        run_dir = service.ensure_private_directory(self.runtime / "kp-sync")
        client = DaemonClient(config, run_dir)
        begins = []

        def begin(fields):
            begins.append(fields["operation"])
            if len(begins) == 1:
                self.key_file.unlink()
                raise DaemonRefused("the pre-sync is pending")

        client.hook = begin
        self.plug(b"OLD")
        self.start_relay(config, client=client)
        self.held_back()
        self.assertEqual(begins, ["BEGIN"])
        client.hook = None
        self.plug()
        self.listening()
        self.https("GET")
        self.assertEqual(
            (self.remote / "keys" / "pass.keyx").read_bytes(), b"KEY BYTES"
        )

    def test_begin_is_repeated_while_the_drive_s_files_arrive(self):
        refusal = DaemonRefused(f"no database copy: {COPIES_NOT_REACHED}")
        self.plug()
        config = self.load()
        for errors, count in (
            ([refusal, refusal, None], 3),
            ([DaemonRefused("the pre-sync is pending")], 1),
        ):
            with self.subTest(count=count):
                with mock.patch.object(
                    service.daemon_ops, "perform", side_effect=errors
                ) as perform:
                    with (
                        contextlib.nullcontext()
                        if errors[-1] is None
                        else self.assertRaises(DaemonRefused)
                    ):
                        service._begin(
                            config, None, "office", threading.Event(), 30
                        )
                self.assertEqual(perform.call_count, count)
        # An ordinary key file has no drive whose files could arrive.
        self.key_file = self.root / "pass.keyx"
        with mock.patch.object(
            service.daemon_ops, "perform", side_effect=refusal
        ) as perform:
            with self.assertRaises(DaemonRefused):
                service._begin(
                    self.load(), None, "office", threading.Event(), 30
                )
        self.assertEqual(perform.call_count, 1)

    def test_other_faults_of_the_key_file_stay_errors(self):
        self.plug(b"x" * (service.MAX_KEY_FILE + 1))
        self.start_relay()
        self.ended(1)
        self.assertTrue(self.log.seen("larger than 512 KiB"))
        self.key_file = self.root / "absent.keyx"
        self.start_relay()
        self.ended(1)
        self.assertTrue(self.log.seen("cannot read key file"))
        self.assertEqual(self.client.requests, [])


del ServeBase
