# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Send Python code to a remote ``python3 -c 'eval(input())'``.

The remote partner is started with one fixed argument line (usually
through ssh, so nothing has to be installed or copied there)::

    python3 -c 'eval(input())'

Protocol, all on the remote's stdin/stdout, with no round trip before
the code is sent. The sender writes everything below in one go:

1. **Stage 1**, one short fixed ASCII line: a Python expression carrying
   a random token and the file name, read by ``input()`` and run by
   ``eval``.
2. **The code, one wire line per source line**: each line is
   ``ascii(line)``, a string literal with every non-ASCII character and
   the line's own end escaped, so it holds no raw newline. Stage 1 reads
   these lines with ``sys.stdin.readline()`` until the terminator line
   ``.`` (which cannot collide: every literal starts with a quote) and
   turns each back into its text with ``eval``, then joins them. The
   line ends travel inside the literals, so the sender's split need not
   match Python's: joining restores the text exactly. Everything is
   ASCII, so the remote locale's encoding does not matter (as long as it
   is ASCII-compatible). If the stream is cut, inside a literal or
   between lines (``readline()`` then returns ``''``), ``eval`` raises
   ``SyntaxError`` and the partner exits before the token.
3. Stage 1 compiles the text under the given file name. It also
   registers the text in ``linecache`` under that name, split into lines
   the way Python counts them, so tracebacks, warnings and ``inspect``
   show the code's file name, line numbers and source lines. Before
   Python 3.13 the built-in ``sys.excepthook`` reads source lines from
   disk, not ``linecache``, so stage 1 replaces it with
   ``traceback.print_exception``, which reads ``linecache``.
4. Only after the code has been compiled does stage 1 write
   ``\\nkp-bootstrap <token>\\n`` to stdout and then execute the code in
   a fresh namespace holding only ``__name__`` (``exec`` adds
   ``__builtins__``). ``sys.stdin`` is a buffered text wrapper that
   reads ahead, so stage 1 reads the code through it, never through
   ``sys.stdin.buffer``. The token proves that everything up to the
   terminator was read; since the sender sends nothing more until it
   sees the token, the wrapper holds nothing else. Stage 1 creates no
   global names: it is a lambda expression, and ``sys``, ``io`` and
   ``linecache`` are reached through ``__import__``.
5. The sender skips any output before the token (shell start-up noise,
   possibly without a final newline: the token is always written on a
   line of its own) and only then writes anything further. Output the
   code writes right after the token stays buffered in the caller's
   stdout file object. From here on stdin and stdout are binary channels
   for both sides: the executed code uses ``sys.stdin.buffer`` /
   ``sys.stdout.buffer`` (flush after writing) and must not read file
   descriptor 0 directly.

Unicode: the sender accepts ``str`` or ``bytes``. Bytes are decoded the
way Python decodes a source file (BOM, PEP 263 coding cookie, default
UTF-8). The remote compiles the decoded ``str``, so a coding cookie such
as ``latin-1`` in the source no longer applies there and cannot cause
double decoding. Text that cannot be encoded as UTF-8 (lone surrogates)
is refused before anything is sent. The source is also compiled locally
first, so syntax errors are reported before contacting the remote. A
remote compile error (an older remote Python rejecting newer syntax) or
a stream cut short makes the partner exit before the token, which the
sender reports; its stderr says which, and because stage 1 is short its
traceback stays readable.

Size: about 7 % over the source for ordinary code (quotes and a newline
per line, escaped quotes and backslashes), more for non-ASCII text (4 to
10 characters per character); decoding costs about 15 microseconds per
line.

Stage 1 avoids f-strings, the walrus operator and other recent syntax so
that it runs on any Python 3.
"""

import io
import secrets
import shlex
import threading
import tokenize

#: The remote command line, as a single string for ssh's remote shell.
REMOTE_COMMAND = "python3 -c 'eval(input())'"

#: The argument vector for running the partner locally (tests).
REMOTE_ARGV = ["python3", "-c", "eval(input())"]

_READY = b"kp-bootstrap "
_MAX_PREAMBLE = 64 * 1024


class BootstrapError(RuntimeError):
    """The remote partner could not be started or did not answer."""


def remote_command(python="python3"):
    """Return the remote command line for ssh, with ``python`` quoted.

    Args:
        python: The remote interpreter, a name or a path.
    """
    if not python or "\n" in python or "\0" in python:
        raise ValueError("remote python must be a non-empty single line")
    return shlex.quote(python) + " -c 'eval(input())'"


def source_text(source, filename="<remote>"):
    """Return ``source`` as text, decoded the way Python decodes files.

    Args:
        source: The code as ``str`` or ``bytes``.
        filename: Name used in error messages.

    Raises:
        SyntaxError: The bytes declare an unknown or wrong encoding.
    """
    if isinstance(source, str):
        return source
    if not isinstance(source, (bytes, bytearray)):
        raise TypeError("source must be str or bytes")
    encoding, _ = tokenize.detect_encoding(io.BytesIO(source).readline)
    try:
        return bytes(source).decode(encoding)
    except UnicodeDecodeError as exc:
        raise SyntaxError(
            "%s: not valid %s: %s" % (filename, encoding, exc)
        ) from None


def prepare_source(source, filename="<remote>", check=True):
    """Return ``source`` as text checked for sending.

    Args:
        source: The code as ``str`` or ``bytes``.
        filename: Name used in error messages.
        check: Compile the code locally first.

    Raises:
        SyntaxError: The code does not compile (or decode) locally.
        ValueError: The text holds lone surrogates.
    """
    text = source_text(source, filename)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(
            "%s: not valid Unicode text: %s" % (filename, exc)
        ) from None
    if check:
        compile(text, filename, "exec", dont_inherit=True)
    return text


def stage1_line(token, filename="<remote>"):
    """Return stage 1, the short first line (ASCII, one newline).

    ``ascii()`` escapes any non-ASCII character of ``filename``.
    """
    expression = (
        "(lambda s, f: (lambda c: ("
        "s.stdout.buffer.write(b'\\nkp-bootstrap %(token)s\\n'), "
        "s.stdout.buffer.flush(), "
        "setattr(s, 'excepthook', __import__('traceback').print_exception), "
        "exec(c, {'__name__': '__remote__'})))"
        "((lambda t: (__import__('linecache').cache.__setitem__(f, "
        "(len(t), None, __import__('io').StringIO(t, None).readlines(), "
        "f)), compile(t, f, 'exec', dont_inherit=True))[1])"
        "(''.join(map(eval, iter(s.stdin.readline, '.\\n'))))))"
        "(__import__('sys'), %(filename)s)"
    ) % {"token": token, "filename": ascii(filename)}
    line = expression.encode("ascii") + b"\n"
    assert line.count(b"\n") == 1
    return line


def code_lines(text):
    """Return the code as wire lines (``ascii()`` of each), then ``.``.

    Any split that keeps line ends works, since the ends travel inside
    the literals and stage 1 joins the texts back.
    """
    lines = [ascii(line) + "\n" for line in text.splitlines(True)]
    return "".join(lines).encode("ascii") + b".\n"


def _wait_ready(stdout, token):
    """Read ``stdout`` line by line up to the token line.

    Uses the buffered file object's ``readline``, so anything the
    executed code writes after the token stays in ``stdout``'s buffer
    for the caller.

    Returns:
        The output that preceded the token, as bytes.
    """
    expected = _READY + token.encode("ascii") + b"\n"
    lines = []
    size = 0
    while True:
        line = stdout.readline(_MAX_PREAMBLE + 1)
        if line == expected:
            # Stage 1 starts the token with a newline of its own.
            return b"".join(lines)[:-1]
        if not line or not line.endswith(b"\n"):
            raise BootstrapError(
                "partner ended before the token (python3 missing, a "
                "remote compile error, or a timeout: see its stderr)"
            )
        lines.append(line)
        size += len(line)
        if size > _MAX_PREAMBLE:
            raise BootstrapError("no token in the first 64 KiB")


def send_code(proc, source, filename="<remote>", timeout=30, check=True):
    """Start ``source`` on a partner running ``eval(input())``.

    Args:
        proc: The partner, a ``subprocess.Popen`` (or alike) with binary
            ``stdin``/``stdout`` pipes and ``kill()``.
        source: The code, ``str`` or ``bytes`` (see module docstring).
        filename: Shown in remote tracebacks.
        timeout: Seconds to wait for the token, or None. On expiry the
            partner is killed.
        check: Compile the code locally first.

    Returns:
        Any output the partner printed before the token. Afterwards the
        caller talks through ``proc.stdin``/``proc.stdout``.

    Raises:
        SyntaxError: The code does not compile locally.
        ValueError: The text holds lone surrogates.
        BootstrapError: The partner did not get ready.
    """
    token = secrets.token_hex(16)
    data = stage1_line(token, filename) + code_lines(
        prepare_source(source, filename, check)
    )
    timer = None
    if timeout is not None:
        timer = threading.Timer(timeout, proc.kill)
        timer.daemon = True
        timer.start()
    try:
        try:
            proc.stdin.write(data)
            proc.stdin.flush()
        except BrokenPipeError:
            pass  # reported below: no token will arrive
        return _wait_ready(proc.stdout, token)
    finally:
        if timer is not None:
            timer.cancel()
