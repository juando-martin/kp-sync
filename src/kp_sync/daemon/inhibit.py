# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Bounded logind delay inhibitor for shutdown and sleep syncs."""

from __future__ import annotations

import contextlib
import os
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from typing import Any

from kp_sync.log import info, logged

#: Seconds before replacing an inhibitor that exited by itself.
RETRY = 60
#: The same while logind refuses because it is suspending, waking up or
#: shutting down, which it says in these words (never translated).
BUSY_RETRY = 5
BUSY = "is already running"
#: Seconds without pending work before an announced suspend or shutdown
#: may go on: an application can still save while the screen is locked.
SETTLE = 2


class InhibitError(RuntimeError):
    """Raised when logind inhibitor acquisition or release fails."""

    pass


class LogindWatch:
    """Learn from logind's signals that the system suspends or stops."""

    _SIGNAL = re.compile(
        r"\.Manager\.(PrepareForSleep|PrepareForShutdown) \((true|false),"
    )

    def __init__(
        self,
        *,
        popen: Callable = subprocess.Popen,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Create the watch; :meth:`poll` starts ``gdbus``."""
        self._popen = popen
        self._process: Any | None = None
        self._buffer = b""
        self._begun: set[str] = set()
        self._clock = clock
        self._retry_at = 0.0

    def poll(self) -> bool:
        """Whether a suspend or shutdown has been announced.

        ``False`` as well when it cannot be known.
        """
        if self._process is None:
            if self._clock() < self._retry_at:
                return False
            try:
                self._process = logged(self._popen)(
                    [
                        "gdbus",
                        "monitor",
                        "--system",
                        "--dest",
                        "org.freedesktop.login1",
                        "--object-path",
                        "/org/freedesktop/login1",
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
            except OSError:
                return False
            os.set_blocking(self._process.stdout.fileno(), False)
        with contextlib.suppress(BlockingIOError):
            self._buffer += os.read(self._process.stdout.fileno(), 65536)
        *lines, self._buffer = self._buffer.split(b"\n")
        for line in lines:
            found = self._SIGNAL.search(line.decode("utf-8", "replace"))
            if found and found[2] == "true":
                self._begun.add(found[1])
            elif found:
                self._begun.discard(found[1])
        if self._process.poll() is not None:
            # The end of it would not be seen. Another one is started,
            # but not at every tick.
            self.close()
            self._retry_at = self._clock() + RETRY
        return bool(self._begun)

    def close(self) -> None:
        """Stop ``gdbus`` and forget what it said."""
        process, self._process = self._process, None
        self._buffer = b""
        self._begun.clear()
        if process is None:
            return
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
        process.stdout.close()


class LogindInhibitor:
    """Hold a delay inhibitor through systemd-inhibit's open stdin."""

    def __init__(
        self,
        *,
        popen: Callable = subprocess.Popen,
        timeout: float = 5,
        release_timeout: float = 3,
        command: Sequence[str] = ("systemd-inhibit",),
        clock: Callable[[], float] = time.monotonic,
        watch: LogindWatch | None = None,
    ) -> None:
        """Configure the inhibitor subprocess and bounded timeouts.

        Args:
            popen: Injectable process launcher.
            timeout: Maximum startup wait in seconds, capped at 30.
            release_timeout: Per-signal wait, capped at 10 seconds.
            command: Executable and fixed arguments for systemd-inhibit.
            clock: Monotonic clock for the retry after an early exit.
            watch: Tells when a suspend or shutdown begins; without it
                the inhibitor is held until logind's limit.

        Raises:
            ValueError: If either timeout is not positive.
        """
        if timeout <= 0 or release_timeout <= 0:
            raise ValueError("inhibitor timeouts must be positive")
        self._popen = popen
        self.timeout = min(timeout, 30)
        self.release_timeout = min(release_timeout, 10)
        self.command = tuple(command)
        self._clock = clock
        self._retry_at = 0.0
        self._busy = False
        self._watch = watch
        # When an announced suspend or shutdown last had to wait.
        self._waited: float | None = None
        self._process: Any | None = None

    @property
    def acquired(self) -> bool:
        """Whether the inhibitor child is still running."""
        return self._process is not None and self._process.poll() is None

    def acquire(self) -> None:
        """Acquire a delay inhibitor for shutdown and sleep.

        Raises:
            InhibitError: If startup fails or the process exits early.
        """
        if self.acquired:
            return
        self.release()
        argv = [
            *self.command,
            "--what=shutdown:sleep",
            "--mode=delay",
            "--who=kp-sync",
            "--why=finish the pending KeePass sync",
            "--",
            "cat",
        ]
        try:
            process = logged(self._popen)(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=False,
            )
        except OSError as exc:
            raise InhibitError(
                f"cannot acquire logind delay inhibitor: {exc}"
            ) from exc
        self._process = process
        if process.poll() is not None:
            detail = ""
            if process.stderr is not None:
                detail = (
                    process.stderr.read().decode("utf-8", "replace").strip()
                )
            self._process = None
            if self._refused_for_now(detail):
                return
            raise InhibitError(
                "systemd-inhibit exited before acquiring the lock: "
                f"{detail or process.returncode}"
            )

    def release(self) -> None:
        """Release the inhibitor and bound child shutdown."""
        process, self._process = self._process, None
        if process is None:
            return
        if process.poll() is not None:
            return
        try:
            if process.stdin is not None:
                process.stdin.close()
            process.wait(timeout=self.release_timeout)
        except subprocess.TimeoutExpired:
            process.terminate()
            try:
                process.wait(timeout=self.release_timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=self.release_timeout)
        except OSError as exc:
            raise InhibitError(
                f"cannot release logind delay inhibitor: {exc}"
            ) from exc

    def _refused_for_now(self, detail: str) -> bool:
        """Whether logind is only busy: then retry soon, say it once."""
        if BUSY not in detail:
            return False
        self._retry_at = self._clock() + BUSY_RETRY
        if not self._busy:
            self._busy = True
            info(
                "shutdown and sleep are not delayed for a sync yet: the "
                "system is just suspending, waking up or shutting down"
            )
        return True

    def _may_go(self, pending: bool) -> bool:
        """Whether an announced suspend or shutdown need not wait."""
        if self._watch is None or not self._watch.poll():
            self._waited = None
            return False
        if self._process is None:
            return True  # let go already, or never held: too late now
        if pending or self._waited is None:
            self._waited = self._clock()
        return self._clock() - self._waited >= SETTLE

    def update(self, active: bool, pending: bool = True) -> None:
        """Acquire while active work exists, otherwise release.

        Args:
            active: Something uses the daemon, so a save can come.
            pending: A sync is due or running. Once a suspend or
                shutdown has begun, the inhibitor is held only for this.

        Raises:
            InhibitError: If it cannot be acquired, or once when the
                held one exited by itself (no logind, say); a new one is
                tried after ``RETRY`` seconds.
        """
        if not active:
            self.close()
            return
        if self._may_go(pending):
            self.release()
            return
        process = self._process
        if process is not None and process.poll() is not None:
            self._process = None
            self._retry_at = self._clock() + RETRY
            detail = ""
            if process.stderr is not None:
                with process.stderr:
                    detail = process.stderr.read().decode("utf-8", "replace")
            if self._refused_for_now(detail):
                return
            raise InhibitError(
                "shutdown and sleep are not delayed for a sync: "
                "systemd-inhibit exited: "
                f"{detail.strip() or process.returncode}"
            )
        if self.acquired and self._clock() > self._retry_at + BUSY_RETRY:
            self._busy = False  # held, not about to be refused again
        if self._clock() >= self._retry_at:
            self.acquire()

    def close(self) -> None:
        """Release the inhibitor and stop watching logind."""
        self._waited = None
        if self._watch is not None:
            self._watch.close()
        self.release()

    def __enter__(self) -> LogindInhibitor:
        self.acquire()
        return self

    def __exit__(self, *_: object) -> None:
        self.release()
