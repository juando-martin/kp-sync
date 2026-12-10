# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Tests for message levels, --verbose/--debug and their safety."""

import contextlib
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from kp_sync import cli, log
from kp_sync.classify import Classification, CopyState
from kp_sync.endpoints.base import EndpointFingerprint, EndpointUnavailable
from kp_sync.endpoints.command import CommandEndpoint
from kp_sync.engine import _debug_classification
from kp_sync.history import CopyRecord


def _capture(function, *args, **kwargs):
    stream = io.StringIO()
    with contextlib.redirect_stderr(stream):
        function(*args, **kwargs)
    return stream.getvalue()


class LevelTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(log.restore_settings, log.settings())

    def test_details_are_hidden_only_on_an_interactive_terminal(self):
        log.configure(interactive=True, environ={})
        self.assertEqual(_capture(log.detail, "routine"), "")
        self.assertEqual(_capture(log.info, "outcome"), "INFO: outcome\n")
        self.assertIn("ERROR: bad", _capture(log.error, "bad"))
        log.configure(interactive=True, verbose=True, environ={})
        self.assertEqual(_capture(log.detail, "routine"), "INFO: routine\n")
        log.configure(interactive=False, environ={})
        self.assertEqual(_capture(log.detail, "routine"), "INFO: routine\n")

    def test_debug_needs_the_flag_or_environment_and_implies_verbose(self):
        log.configure(interactive=True, environ={})
        self.assertEqual(_capture(log.debug, "why"), "")
        self.assertFalse(log.debug_enabled())
        log.configure(interactive=True, debug=True, environ={})
        self.assertEqual(_capture(log.debug, "why"), "DEBUG: why\n")
        self.assertEqual(_capture(log.detail, "routine"), "INFO: routine\n")
        for value, expected in (
            ("1", True),
            ("yes", True),
            ("", False),
            ("0", False),
            ("False", False),
            ("off", False),
        ):
            with self.subTest(value=value):
                log.configure(environ={log.DEBUG_VARIABLE: value})
                self.assertEqual(log.debug_enabled(), expected)


class WriteFailureTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(log.restore_settings, log.settings())
        log.configure(debug=True, environ={})

    def test_failed_writes_never_reach_the_caller(self):
        class Broken(io.StringIO):
            def write(self, _):
                raise OSError(28, "No space left on device")

        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as tmp:
            log.set_log_file(Path(tmp) / "log")
            self.addCleanup(log.set_log_file, None)
            with (
                patch.object(log, "_log_file", Broken()),
                contextlib.redirect_stderr(Broken()),
            ):
                log.debug("kept going")
                log.info("kept going")
                log.error("kept going")


class CliLoggingTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(log.restore_settings, log.settings())

    def configured(self, argv, terminal):
        args = cli._build_parser().parse_args(argv)
        with (
            patch("kp_sync.cli._stderr_is_terminal", return_value=terminal),
            patch("kp_sync.log.configure") as configure,
        ):
            cli._configure_logging(args)
        return configure.call_args.kwargs

    def test_only_terminal_user_commands_hide_details(self):
        self.assertTrue(
            self.configured(["status"], terminal=True)["interactive"]
        )
        self.assertFalse(
            self.configured(["status"], terminal=False)["interactive"]
        )
        for argv in (
            ["daemon"],
            ["relay-serve", "office"],
            ["sftp-serve", "ID"],
            ["service-run", "ssh-session", "office"],
            ["drive-sync", "up", "--mode", "main", "--drive-id", "S:U"],
        ):
            with self.subTest(argv=argv):
                self.assertFalse(
                    self.configured(argv, terminal=True)["interactive"]
                )

    def test_flags_are_passed_in_either_position_for_the_daemon(self):
        self.assertTrue(
            self.configured(["--verbose", "sync"], True)["verbose"]
        )
        self.assertTrue(self.configured(["--debug", "sync"], True)["debug"])
        self.assertTrue(self.configured(["daemon", "--debug"], True)["debug"])
        self.assertFalse(self.configured(["sync"], True)["debug"])

    def test_request_debug_is_tagged_forwarded_and_stays_in_context(self):
        import concurrent.futures

        log.configure(environ={})
        forwarded = []
        request = log.RequestDebug(7, forwarded.append)
        token = log.set_requests([request])
        try:
            self.assertTrue(log.debug_enabled())
            output = _capture(log.debug, "decided")
            self.assertEqual(output, "DEBUG: [r7] decided\n")
            self.assertEqual(forwarded, ["DEBUG: decided"])
            with concurrent.futures.ThreadPoolExecutor(1) as pool:
                # A plain submit starts from an empty context ...
                self.assertFalse(pool.submit(log.debug_enabled).result())
                # ... a carried one works for the same request.
                self.assertTrue(
                    pool.submit(log.carried(log.debug_enabled)).result()
                )
                pool.submit(log.carried(log.debug), "in a thread").result()
            self.assertEqual(forwarded[-1], "DEBUG: in a thread")
            request.close()
            self.assertEqual(_capture(log.debug, "after the reply"), "")
            # Nothing reaches the client once its reply is sent.
            request.send("DEBUG: late")
            self.assertEqual(len(forwarded), 2)
        finally:
            log.reset_requests(token)
        self.assertFalse(log.debug_enabled())
        self.assertEqual(_capture(log.debug, "other request"), "")

    def test_request_joining_a_run_and_a_gone_client(self):
        import concurrent.futures
        import threading

        log.configure(environ={})
        listeners, started, go = [], threading.Event(), threading.Event()

        def run():
            started.set()
            go.wait(5)
            log.debug("inside the run")

        forwarded = []

        def gone(line):
            raise BrokenPipeError

        with concurrent.futures.ThreadPoolExecutor(1) as pool:
            future = pool.submit(log.run_for, listeners, run)
            started.wait(5)
            listeners.append(log.RequestDebug(1, forwarded.append))
            listeners.append(log.RequestDebug(2, gone))
            with contextlib.redirect_stderr(io.StringIO()) as stderr:
                go.set()
                future.result(5)
        self.assertEqual(forwarded, ["DEBUG: inside the run"])
        self.assertIn("DEBUG: [r1][r2] inside the run", stderr.getvalue())
        # A client that went away stops being forwarded to, silently.
        listeners[1].send("again")
        listeners[0].send("long" * 10000)
        self.assertEqual(len(forwarded[-1]), log.FORWARD_LIMIT)

    def test_main_restores_settings_and_nested_commands_keep_them(self):
        log.configure(interactive=False, environ={})
        before = log.settings()
        with (
            patch("kp_sync.cli._stderr_is_terminal", return_value=True),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            cli.main([])
        self.assertEqual(log.settings(), before)
        seen = []
        with patch(
            "kp_sync.cli.main",
            side_effect=lambda argv: seen.append(cli._nested.active) or 0,
        ):
            self.assertEqual(cli._submit_nested(["up"]), 0)
        self.assertEqual(seen, [True])
        self.assertFalse(cli._nested.active)


class DebugContentTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(log.restore_settings, log.settings())
        log.configure(debug=True, environ={})

    def test_command_endpoint_shows_its_command_line_not_output(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR")) as tmp:
            fetch = [
                sys.executable,
                "-c",
                "import sys; print('OUT' + 'PUT'); sys.exit(3)",
                "token-ARG",
                "{file}",
            ]
            endpoint = CommandEndpoint("nas", fetch, ["true", "{file}"])
            stream = io.StringIO()
            with (
                contextlib.redirect_stderr(stream),
                self.assertRaises(EndpointUnavailable),
            ):
                endpoint.fetch(Path(tmp) / "copy")
            stream_ok = io.StringIO()
            source = Path(tmp) / "source"
            source.write_bytes(b"x")
            ok = CommandEndpoint(
                "nas",
                ["true", "{file}"],
                ["true", "{file}"],
                probe=["echo", "token"],
            )
            with contextlib.redirect_stderr(stream_ok):
                ok.store(source)
                ok.probe()
        self.assertIn(f"DEBUG: run: true {source}\n", stream_ok.getvalue())
        self.assertIn("DEBUG: run: echo token\n", stream_ok.getvalue())
        self.assertRegex(
            stream_ok.getvalue(), r"command store for nas: [0-9.]+s \(ok\)"
        )
        self.assertRegex(
            stream_ok.getvalue(), r"command probe for nas: [0-9.]+s \(ok\)"
        )
        output = stream.getvalue()
        self.assertIn("token-ARG", output)
        self.assertIn(str(Path(tmp) / "copy"), output)
        self.assertRegex(output, r"DEBUG: command fetch for nas: [0-9.]+s")
        self.assertIn("(failed)", output)
        self.assertNotIn("OUTPUT", output)

    def test_logged_runs_pass_through_and_quote_arguments(self):
        runner = Mock(return_value="result")
        output = _capture(
            lambda: self.assertEqual(
                log.logged(runner)(["rclone", "a b"], check=True), "result"
            )
        )
        runner.assert_called_once_with(["rclone", "a b"], check=True)
        self.assertEqual(output, "DEBUG: run: rclone 'a b'\n")

    def test_dialog_and_notification_text_is_hidden(self):
        output = _capture(
            log.debug_command,
            ["zenity", "--question", "--text", "Entry Bank?", "--width=400"],
            hide_text=True,
        )
        self.assertEqual(
            output,
            "DEBUG: run: zenity --question --text --width (text not shown)\n",
        )

    def test_nothing_is_logged_without_debug(self):
        log.configure(environ={})
        self.assertEqual(_capture(log.debug_command, ["rclone"]), "")

    def test_classification_explains_each_copy(self):
        version = "a" * 64
        resave = "b" * 64
        record = CopyRecord(version, 1, "2026-11-04T00:00:00Z", "host")
        downloaded = SimpleNamespace(
            sha256=resave,
            fingerprint=EndpointFingerprint(resave),
            local_path=Path("/run/copy"),
        )
        listed = SimpleNamespace(
            sha256=version,
            fingerprint=EndpointFingerprint(version, token="t"),
            local_path=None,
        )
        missing = SimpleNamespace(
            sha256=None, fingerprint=None, local_path=None
        )
        output = _capture(
            _debug_classification,
            {
                "hub:host": Classification(
                    "hub:host", CopyState.UNCHANGED, version, record
                ),
                "cloud:remote": Classification(
                    "cloud:remote", CopyState.UNCHANGED, version, record
                ),
                "drive:S:U": Classification(
                    "drive:S:U", CopyState.MISSING, None, None
                ),
            },
            {
                "hub:host": downloaded,
                "cloud:remote": listed,
                "drive:S:U": missing,
            },
            {"hub:host": version, "cloud:remote": version, "drive:S:U": None},
        )
        self.assertIn(
            "DEBUG: copy hub:host: unchanged (observed bbbbbbbbbbbb, same "
            "content as aaaaaaaaaaaa, recorded aaaaaaaaaaaa, content read)",
            output,
        )
        self.assertIn(
            "copy cloud:remote: unchanged (observed aaaaaaaaaaaa, recorded "
            "aaaaaaaaaaaa, identified without download)",
            output,
        )
        self.assertIn(
            "copy drive:S:U: missing (observed none, recorded none, "
            "not observed)",
            output,
        )

    def test_daemon_requests_show_field_names_not_values(self):
        from kp_sync.daemon.server import Controller

        controller = SimpleNamespace(_handle=Mock(return_value={"ok": 1}))
        output = _capture(
            Controller.handle,
            controller,
            {"command": "sync", "ui": "none", "mountpoint": "/media/SECRET"},
        )
        self.assertIn("DEBUG: request sync (mountpoint, ui)", output)
        self.assertNotIn("SECRET", output)


if __name__ == "__main__":
    unittest.main()
