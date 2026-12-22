# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Tests for remote_bootstrap, with a local partner process."""

import ast
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from kp_sync import remote_bootstrap as rb
from tests import sshd_harness

# The partner echoes length-prefixed binary frames until a 0 length,
# then reports its global names and those __main__ got from stage 1.
ECHO = """\
import sys
inp, out = sys.stdin.buffer, sys.stdout.buffer
greeting = "¡hola, ñandú! ✓ 🔑"
out.write(greeting.encode("utf-8") + b"\\n")
out.flush()
while True:
    n = int.from_bytes(inp.read(4), "big")
    if not n:
        break
    out.write(n.to_bytes(4, "big") + inp.read(n))
    out.flush()
import __main__
report = {
    "globals": sorted(globals()),
    "main": sorted(vars(__main__)),
    "name": __name__,
}
out.write(__import__("json").dumps(report).encode() + b"\\n")
out.flush()
"""


def start(argv=None):
    return subprocess.Popen(
        argv or rb.REMOTE_ARGV,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def close_pipes(proc):
    # Unsent bytes buffered for a partner that already exited make
    # closing stdin raise BrokenPipeError; that is expected here.
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        try:
            stream.close()
        except BrokenPipeError:
            pass


def frame(data):
    return len(data).to_bytes(4, "big") + data


class BootstrapTest(unittest.TestCase):
    def run_echo(self, argv=None, source=ECHO):
        proc = start(argv)
        try:
            preamble = rb.send_code(proc, source)
            greeting = proc.stdout.readline().decode("utf-8")
            self.assertEqual(greeting, "¡hola, ñandú! ✓ 🔑\n")
            for data in (bytes(range(256)), b"\n" * 3, os.urandom(1 << 20)):
                proc.stdin.write(frame(data))
                proc.stdin.flush()
                self.assertEqual(proc.stdout.read(4 + len(data)), frame(data))
            proc.stdin.write(frame(b""))
            proc.stdin.close()
            report = json.loads(proc.stdout.readline())
            self.assertEqual(proc.wait(10), 0, proc.stderr.read())
            return preamble, report
        finally:
            proc.kill()
            proc.wait()
            for stream in (proc.stdout, proc.stderr):
                stream.close()

    def test_round_trip_and_minimal_globals(self):
        preamble, report = self.run_echo()
        self.assertEqual(preamble, b"")
        self.assertEqual(report["name"], "__remote__")
        self.assertEqual(
            set(report["globals"]),
            {
                "__name__",
                "__builtins__",
                "sys",
                "inp",
                "out",
                "greeting",
                "n",
                "__main__",
            },
        )
        # Stage 1 added nothing to __main__ (a fresh -c module).
        baseline = subprocess.run(
            ["python3", "-c", "print(sorted(vars(__import__('__main__'))))"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.assertEqual(repr(report["main"]) + "\n", baseline)

    def test_remote_shell_and_startup_noise(self):
        # As ssh runs it: the remote shell parses REMOTE_COMMAND, and
        # login scripts may print first (without a final newline too).
        argv = ["sh", "-c", "echo motd; printf partial; " + rb.REMOTE_COMMAND]
        preamble, _ = self.run_echo(argv)
        self.assertEqual(preamble, b"motd\npartial")

    def test_bytes_with_latin1_cookie(self):
        source = (
            "# -*- coding: latin-1 -*-\n"
            "import sys\n"
            "sys.stdout.buffer.write(('ñ' * 3 + '\\n').encode('utf-8'))\n"
        ).encode("latin-1")
        self.assertEqual(self.simple(source), "ñññ\n")

    def test_bytes_with_bom(self):
        source = "\ufeffprint('ok', end='\\n')".encode("utf-8")
        self.assertEqual(self.simple(source), "ok\n")

    def test_unicode_identifiers_and_filename(self):
        source = "ñ = 'ü'\nprint(ñ)\nraise SystemExit(3)\n"
        proc = start()
        rb.send_code(proc, source, "código.py")
        self.assertEqual(proc.stdout.read(), "ü\n".encode())
        self.assertEqual(proc.wait(10), 3)
        close_pipes(proc)

        proc = start()
        rb.send_code(proc, "1/0\n", "código.py")
        self.assertEqual(proc.wait(10), 1)
        self.assertIn('File "código.py", line 1', proc.stderr.read().decode())
        close_pipes(proc)

    def test_file_name_line_numbers_and_source_lines(self):
        # CRLF and a lone CR are line ends for Python; a form feed and
        # U+2028 inside a string are not, and must not shift the lines.
        source = (
            "# -*- coding: utf-8 -*-\r\n"
            "import inspect, warnings\r"
            "s = '\x0c\u2028'\n"
            "\n"
            "def f():\n"
            "    warnings.warn('cuidado ñ')\n"
            "    return 1 / 0\n"
            "\n"
            "print(inspect.getsource(f), end='')\n"
            "f()\n"
        )
        proc = start()
        rb.send_code(proc, source, "relé.py")
        self.assertEqual(proc.wait(10), 1)
        out = proc.stdout.read().decode("utf-8")
        err = proc.stderr.read().decode("utf-8")
        close_pipes(proc)
        self.assertEqual(
            out,
            "def f():\n    warnings.warn('cuidado ñ')\n" "    return 1 / 0\n",
        )
        self.assertIn(
            "relé.py:6: UserWarning: cuidado ñ\n"
            "  warnings.warn('cuidado ñ')\n",
            err,
        )
        self.assertIn('File "relé.py", line 10, in <module>\n    f()', err)
        self.assertIn('File "relé.py", line 7, in f\n    return 1 / 0', err)
        self.assertTrue(err.endswith("ZeroDivisionError: division by zero\n"))

    def test_tracebacks_read_the_registered_source(self):
        # Before 3.13 the built-in hook reads source lines from disk
        # (CI's 3.11 and 3.12 showed none); traceback's reads linecache.
        proc = start()
        rb.send_code(
            proc,
            "import sys, traceback\n"
            "print(sys.excepthook is traceback.print_exception)\n",
        )
        self.assertEqual(proc.wait(10), 0)
        out = proc.stdout.read().decode("utf-8")
        close_pipes(proc)
        self.assertEqual(out, "True\n")

    def test_refused_before_sending(self):
        for source, error in (
            ("def (:\n", SyntaxError),
            ("x = '\ud800'\n", ValueError),
            (b"x = '\xff'\n", SyntaxError),
            (42, TypeError),
        ):
            with self.subTest(source=source):
                with self.assertRaises(error):
                    rb.prepare_source(source)

    def test_partner_failure(self):
        proc = start(["sh", "-c", "echo 'python3: not found' >&2; exit 127"])
        with self.assertRaises(rb.BootstrapError):
            rb.send_code(proc, "pass\n")
        proc.wait()
        close_pipes(proc)

    def test_timeout(self):
        proc = start(["sleep", "5"])
        with self.assertRaises(rb.BootstrapError):
            rb.send_code(proc, "pass\n", timeout=0.3)
        proc.wait()
        close_pipes(proc)

    def test_stream_cut_short(self):
        # A connection lost anywhere before the terminator: the partner
        # exits before the token, with a SyntaxError from eval.
        stage1 = rb.stage1_line("t" * 32)
        body = rb.code_lines("print('never')\n" * 100)
        first = len(stage1) + len(rb.code_lines("print('never')\n")) - 2
        cuts = {
            "inside stage 1": 5,
            "inside a literal": len(stage1) + 7,
            "between lines": first,
            "terminator missing": len(stage1) + len(body) - 2,
            # '.' alone is not the terminator '.\n': eval('.') fails.
            "terminator without its newline": len(stage1) + len(body) - 1,
        }
        for name, cut in cuts.items():
            with self.subTest(name):
                proc = start()
                proc.stdin.write((stage1 + body)[:cut])
                proc.stdin.close()
                with self.assertRaises(rb.BootstrapError):
                    rb._wait_ready(proc.stdout, "t" * 32)
                self.assertEqual(proc.wait(10), 1)
                self.assertIn(b"SyntaxError", proc.stderr.read())
                self.assertEqual(proc.stdout.read(), b"")
                proc.stdout.close(), proc.stderr.close()

    def test_remote_compile_error_comes_before_token(self):
        # E.g. an older remote Python rejecting newer syntax.
        proc = start()
        with self.assertRaises(rb.BootstrapError):
            rb.send_code(proc, "def (:\n", check=False)
        self.assertEqual(proc.wait(10), 1)
        self.assertIn(b"SyntaxError", proc.stderr.read())
        close_pipes(proc)

    def test_large_code_and_immediate_output(self):
        # Code far larger than a pipe buffer; its first output follows
        # the token at once and must not be lost.
        source = "x = %r\nprint(len(x))\n" % ("ñ" * 300000)
        self.assertEqual(self.simple(source), "300000\n")

    def test_one_write_before_reading(self):
        events = []

        class In:
            def write(self, data):
                events.append(("write", len(data)))

            def flush(self):
                events.append(("flush",))

        class Out:
            def readline(self, limit):
                events.append(("read",))
                return line

        class Proc:
            stdin, stdout = In(), Out()

            def kill(self):
                pass

        line = b"kp-bootstrap " + b"a" * 32 + b"\n"
        with mock.patch.object(rb.secrets, "token_hex", return_value="a" * 32):
            rb.send_code(Proc(), "pass\n")
        self.assertEqual([e[0] for e in events], ["write", "flush", "read"])

    def test_wire_is_ascii_and_exact(self):
        text = "ñ = '\\n\\'\"'\r\n\x0c 🔑\rx\n.\n'.'\nlast"
        stage1 = rb.stage1_line("ab", "ñ\n'\"")
        stage1.decode("ascii")
        self.assertEqual(stage1.count(b"\n"), 1)
        self.assertTrue(stage1.endswith(b"\n"))
        body = rb.code_lines(text)
        lines = body.decode("ascii").split("\n")
        self.assertEqual(lines[-2:], [".", ""])
        # Every code line is a literal (so never the terminator), and
        # they join back to exactly the same text.
        self.assertTrue(all(line[0] in "'\"" for line in lines[:-2]))
        self.assertEqual("".join(map(ast.literal_eval, lines[:-2])), text)
        self.assertEqual(rb.code_lines(""), b".\n")

    def test_empty_code(self):
        self.assertEqual(self.simple(""), "")

    def simple(self, source):
        proc = start()
        rb.send_code(proc, source)
        proc.stdin.close()
        out = proc.stdout.read().decode("utf-8")
        self.assertEqual(proc.wait(10), 0, proc.stderr.read())
        proc.stdout.close(), proc.stderr.close()
        return out

    def test_remote_command_quotes_the_interpreter(self):
        self.assertEqual(rb.remote_command(), rb.REMOTE_COMMAND)
        self.assertEqual(
            rb.remote_command("/opt/py 3/bin/python3"),
            "'/opt/py 3/bin/python3' -c 'eval(input())'",
        )
        for bad in ("", "a\nb", "a\0b"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                rb.remote_command(bad)
        # The quoted command runs through a shell as ssh runs it.
        proc = start(["sh", "-c", rb.remote_command("python3")])
        rb.send_code(proc, "print('quoted')\n")
        self.assertEqual(proc.stdout.read(), b"quoted\n")
        self.assertEqual(proc.wait(10), 0)
        close_pipes(proc)


OLDER_PYTHONS = [
    name
    for name in ("python3.7", "python3.8", "python3.9")
    if shutil.which(name)
]


@unittest.skipUnless(OLDER_PYTHONS, "no older python3 installed")
class OlderPythonTest(unittest.TestCase):
    """Stage 1 runs on the oldest remote Python the relay supports."""

    def test_stage1_on_older_pythons(self):
        source = "import sys\nprint(sys.version_info[:2], 'ñ')\n"
        for name in OLDER_PYTHONS:
            with self.subTest(name):
                proc = start([shutil.which(name), "-c", "eval(input())"])
                rb.send_code(proc, source)
                out = proc.stdout.read().decode("utf-8")
                self.assertEqual(proc.wait(10), 0, proc.stderr.read())
                close_pipes(proc)
                version = name[len("python") :].split(".")
                self.assertEqual(
                    out, "(%s, %s) ñ\n" % (version[0], version[1])
                )


@unittest.skipIf(sshd_harness.SKIP_REASON, sshd_harness.SKIP_REASON)
class SshTest(unittest.TestCase):
    """The bootstrap over a real ssh connection to an isolated sshd."""

    def test_echo_over_ssh(self):
        with tempfile.TemporaryDirectory() as root:
            try:
                with sshd_harness.isolated_sshd(root) as options:
                    argv = ["ssh", "-T", "-o", "BatchMode=yes", *options]
                    argv += ["--", "127.0.0.1", rb.remote_command()]
                    BootstrapTest.run_echo(self, argv)
            except RuntimeError as exc:
                self.fail(str(exc))


if __name__ == "__main__":
    unittest.main()
