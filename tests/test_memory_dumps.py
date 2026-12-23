# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""No process of kp-sync leaves its memory in a crash report."""

import os
import subprocess
import sys
import textwrap
import unittest
from pathlib import Path

from kp_sync import memory_dumps
from kp_sync.daemon.apps import scan_processes
from kp_sync.sessions.records import process_start

#: Runs the entry point as the installed command does, then tells
#: whether the process is dumpable (PR_GET_DUMPABLE is 3).
SCRIPT = textwrap.dedent("""
    import ctypes, sys
    from unittest.mock import patch
    from kp_sync import cli
    def dumpable():
        return ctypes.CDLL(None).prctl(3, 0, 0, 0, 0)
    def dialog(arguments):
        print("dialog", dumpable())
    sys.argv = ["kp-sync", *sys.argv[1:]]
    with patch("kp_sync.gui.dialog.main", dialog):
        try:
            cli.main()
        except SystemExit:
            pass
    print("end", dumpable(), flush=True)
    sys.stdin.read()
    """)


class MemoryDumpTest(unittest.TestCase):
    def start(self, *arguments, **environ):
        process = subprocess.Popen(
            [sys.executable, "-c", SCRIPT, *arguments],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            env={**os.environ, **environ},
        )
        self.addCleanup(process.wait, 30)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.stdin.close)
        lines = []
        while not lines or not lines[-1].startswith("end"):
            line = process.stdout.readline()
            self.assertTrue(line, "it ended early")
            lines.append(line.strip())
        return process, lines

    def test_every_command_is_covered_before_it_runs(self):
        self.assertEqual(self.start("--version")[1][-1], "end 0")
        _, lines = self.start("gui-dialog")
        self.assertEqual(lines, ["dialog 0", "end 0"])

    def test_the_variable_allows_reports(self):
        for value, dumpable in (("1", 1), ("no", 0), ("", 0)):
            environ = {memory_dumps.VARIABLE: value}
            _, lines = self.start("--version", **environ)
            self.assertEqual(lines[-1], f"end {dumpable}", value)

    def test_a_command_run_inside_a_program_leaves_it_alone(self):
        script = SCRIPT.replace("cli.main()", "cli.main(['--version'])")
        done = subprocess.run(
            [sys.executable, "-c", script],
            input="",
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertIn("end 1", done.stdout)

    def test_kp_sync_still_recognises_such_a_process(self):
        process, _ = self.start("--version")
        self.assertIsNotNone(process_start(process.pid))
        name = Path(sys.executable).name
        self.assertIn(process.pid, scan_processes(Path("/proc"), [name]))


if __name__ == "__main__":
    unittest.main()
