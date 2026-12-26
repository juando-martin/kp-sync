# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Daemon request handling, synchronization scheduling, and sockets."""

import concurrent.futures
import contextlib
import fcntl
import hashlib
import itertools
import os
import select
import shutil
import signal
import secrets
import socket
import stat
import threading
import time
import uuid
from pathlib import Path

from kp_sync import drive_key
from kp_sync.access_names import (
    ACCESS_IDENTITY,
    ACCESS_LEASE,
    ACCESS_LEASE_KIND,
    ACCESS_LOCK_FILE,
    ACCESS_OWNER_ID,
    ACCESS_REQUEST,
    LIFECYCLE_FILE,
    access_result,
)
from kp_sync.access_ops import (
    ACCESS_DISPLAY_NAME,
    ACCESS_TTL_SECONDS,
    CLEANUP_PENDING,
    COPIES_NOT_REACHED,
    AccessOperationError,
    access_paths,
    access_identity,
    apply_file_operation,
    atomic_copy,
    clear_transit,
    database_hash,
    in_transit,
    mark_transit,
    validate_operation,
)
from kp_sync.config import ConfigError
from kp_sync.credentials import CredentialProvider
from kp_sync.daemon.leases import LeaseStore
from kp_sync.daemon.protocol import (
    STAYING,
    Connection,
    ProtocolError,
    peer_uid,
    validate_request,
)
from kp_sync.daemon.systemd import take_display
from kp_sync.daemon.triggers import HubWatch, Triggers
from kp_sync.rclone_credentials import credentials_for
from kp_sync.drives import (
    detach_drive,
    identify_drive,
    list_drives,
    pending_attach_path,
    register_drive,
    still_mounted,
)
from kp_sync.engine import (
    HUB_VERSION_FILE,
    REVIEW_NOW,
    SyncEngine,
    endpoints_from_config,
)
from kp_sync.endpoints.base import EndpointChanged
from kp_sync.endpoints.file import (
    _fsync_directory,
    _rename_noreplace,
    _sha256_regular_file,
)
from kp_sync import log
from kp_sync.log import debug, detail, error, info, logged, set_log_file
from kp_sync.lock import file_lock
from kp_sync.paths import (
    DAEMON_STOPPING,
    atomic_write,
    ensure_private_directory,
    ensure_run_dir,
)
from kp_sync.pending import PendingError, PendingStore, _read_private_json
from kp_sync.sessions.session import SessionManager, unfinished_reason
from kp_sync.ui.base import UI, UIUnavailable
from kp_sync.ui.factory import create_ui, progress_backend
from kp_sync.ui.none import NoneUI
from kp_sync.ui.progress import SyncProgress

#: Seconds the final sync of an ending session waits for applications
#: that systemd does not stop before the daemon.
APPLICATION_WAIT = 5.0


def _access_staging_directory(config, run_directory):
    configured = config.access.get("staging_dir")
    staging = Path(configured).expanduser() if configured else Path("staging")
    return staging if staging.is_absolute() else Path(run_directory) / staging


def file_hash(path):
    """Return a file's SHA-256 digest, or ``None`` if it is absent."""
    try:
        with Path(path).open("rb") as source:
            return hashlib.file_digest(source, "sha256").hexdigest()
    except FileNotFoundError:
        return None


def adopt_display(environment):
    """Take a client's display variables into the daemon's environment.

    A display forwarded by ssh (``HOST:N``) goes with its login: it
    never replaces the desktop's, only another forwarded one.
    """

    def forwarded(variables):
        host = variables.get("DISPLAY", "").rpartition(":")[0]
        return host not in {"", "unix"} and not variables.get(
            "WAYLAND_DISPLAY"
        )

    present = os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    if forwarded(environment) and present and not forwarded(os.environ):
        return
    take_display(os.environ, environment)


class RemoteUI(UI):
    """Forward UI questions to a waiting client over the socket.

    The sync gate is released while waiting for answers, and protected
    conflict values are masked before they cross the socket.
    """

    def __init__(self, connection, config, sync_gate):
        """Bind the remote UI to a client connection and sync gate."""
        self.connection = connection
        self.config = config
        self.sync_gate = sync_gate
        self.ids = itertools.count()

    def _ask(self, method, *args):
        identifier = next(self.ids)
        if method == "review":
            args = (
                [
                    {
                        **conflict,
                        **(
                            {
                                side: "[hidden]"
                                for side in ("base", "hub", "other")
                            }
                            if conflict.get("secret")
                            else {}
                        ),
                    }
                    for conflict in args[0]
                ],
            )
        self.sync_gate.release()
        try:
            self.connection.socket.settimeout(self.config.ui["dialog_timeout"])
            self.connection.send(
                {
                    "type": "question",
                    "id": identifier,
                    "method": method,
                    "args": args,
                }
            )
            response = self.connection.receive()
            if (
                set(response) != {"version", "type", "id", "answer"}
                or response.get("type") != "ui-reply"
                or response.get("id") != identifier
            ):
                raise ProtocolError("invalid UI reply")
            answer = response.get("answer")
            if method == "password":
                if answer is None:
                    return None
                if answer != {"cached": True}:
                    raise ProtocolError(
                        "passwords must be supplied through the keyring"
                    )
                provider = CredentialProvider(self.config)
                if len(args) > 1:
                    return provider.cached_copy_password(args[1])
                return provider.cached_password()
            if (
                method == "confirm"
                and answer is not None
                and type(answer) is not bool
            ):
                raise ProtocolError("invalid confirmation reply")
            if (
                method == "choose"
                and answer is not None
                and answer not in args[1]
            ):
                raise ProtocolError("invalid choice reply")
            if method == "file_path" and answer is not None:
                if not isinstance(answer, str):
                    raise ProtocolError("invalid key file path reply")
                return Path(answer)
            if method == "review" and answer is not None:
                ids = {item["id"] for item in args[0]}
                if not isinstance(answer, dict) or any(
                    key not in ids or value not in {"hub", "other", "base"}
                    for key, value in answer.items()
                ):
                    raise ProtocolError("invalid conflict review reply")
            return answer
        except (EOFError, OSError) as exc:
            info(f"terminal decision deferred: {type(exc).__name__}")
            return None
        finally:
            self.connection.socket.settimeout(None)
            self.sync_gate.acquire()

    def confirm(self, prompt, *, default=False):
        """Ask the connected client to confirm an operation."""
        return self._ask("confirm", prompt)

    def credential_lookup(self, lookup):
        """Retrieve locally with the gate released, never over IPC."""
        self.sync_gate.release()
        try:
            return lookup()
        finally:
            self.sync_gate.acquire()

    def choose(self, prompt, options):
        """Ask the client to choose one of the supplied options."""
        return self._ask("choose", prompt, list(options))

    def password(self, prompt, *, slot=None):
        """Ask the client to cache a password, then read it locally."""
        if slot is None:
            return self._ask("password", prompt)
        return self._ask("password", prompt, slot)

    def file_path(self, prompt):
        """Ask the waiting client to choose a file path."""
        return self._ask("file_path", prompt)

    def review(self, conflicts):
        """Request conflict choices after masking protected values."""
        return self._ask("review", conflicts)


def _not_reached(outcome) -> str:
    """What to add to a refused BEGIN if only copies were missing."""
    if not isinstance(outcome, dict) or outcome.get("pending"):
        return ""
    if outcome.get("missing") or outcome.get("action") == "unavailable":
        return f": {COPIES_NOT_REACHED}"
    return ""


class QuestionTurn:
    """One desktop question at a time for all of a daemon's runs.

    A question releases the sync gate, so another run can reach a
    question meanwhile (the daemon's own trigger and a client's sync,
    say). That run waits for the open window instead of showing a
    second one. Only a question asked with a ``key`` (``UnlockedUI``
    gives one to questions whose answer holds for every run: the
    "review now?" opener and the password, which each run still checks
    against its own copies) takes the answer just given to the same key,
    and only while runs wait for it. Safety confirmations (entry or
    size drops, foreign copies, a copy's key file) name no copy, so
    each run asks its own.

    :meth:`end` defers every question once the daemon stops, open ones
    included: Python waits for its worker threads before it exits, and
    systemd's signal ends an open window without an answer, after which
    the next run or question would open another. So each question runs
    in a thread of its own that nothing waits for.
    """

    def __init__(self):
        self._turn = threading.Condition()
        self._asking = False
        self._ended = False
        self._waiting = {}  # key -> runs waiting that may share it
        # Every run waiting for the window.
        self._queued = 0
        self._done = {}  # key -> answer, while runs wait for it

    def ask(self, key, call):
        """Return ``call()``, or the answer just given to ``key``.

        Raises:
            UIUnavailable: The daemon is stopping; also when it begins
                to while the question is open.
        """
        with self._turn:
            self._check()
            share = key is not None and self._asking
            if share:
                self._waiting[key] = self._waiting.get(key, 0) + 1
            self._queued += 1
            try:
                while self._asking:
                    self._turn.wait()
                    self._check()
                    # Kept per key: another question starting first
                    # does not take this one's answer away.
                    if share and key in self._done:
                        debug("question answered in another run's window")
                        return self._done[key]
            finally:
                self._queued -= 1
                if share:
                    self._waiting[key] -= 1
                    if not self._waiting[key]:
                        del self._waiting[key]
                        self._done.pop(key, None)
            self._asking = True
        answered = False
        try:
            answer = self._run(call)
            answered = True
            return answer
        finally:
            with self._turn:
                self._asking = False
                if answered and key is not None and key in self._waiting:
                    self._done[key] = answer
                self._turn.notify_all()

    def end(self):
        """Defer the open question, the waiting ones and all later."""
        with self._turn:
            self._ended = True
            self._turn.notify_all()

    def _check(self):
        if self._ended:
            raise UIUnavailable("the daemon is stopping")

    def _run(self, call):
        future = concurrent.futures.Future()

        def answer():
            try:
                future.set_result(call())
            except BaseException as exc:
                future.set_exception(exc)
            with self._turn:
                self._turn.notify_all()

        threading.Thread(target=log.carried(answer), daemon=True).start()
        with self._turn:
            while not future.done():
                self._check()
                self._turn.wait()
        return future.result()


class _TakingTurns(UI):
    """A desktop backend whose questions wait for the open window."""

    def __init__(self, backend, turn):
        self.backend = backend
        self.turn = turn

    def confirm(self, prompt, *, default=False):
        return self.turn.ask(
            None, lambda: self.backend.confirm(prompt, default=default)
        )

    def choose(self, prompt, options):
        options = list(options)
        return self.turn.ask(
            None, lambda: self.backend.choose(prompt, options)
        )

    def password(self, prompt, *, slot=None):
        return self.turn.ask(
            None, lambda: self.backend.password(prompt, slot=slot)
        )

    def file_path(self, prompt):
        return self.turn.ask(None, lambda: self.backend.file_path(prompt))

    def review(self, conflicts):
        return self.turn.ask(None, lambda: self.backend.review(conflicts))

    def warn(self, message):
        return self.turn.ask(None, lambda: self.backend.warn(message))

    def notify(self, message):
        return self.backend.notify(message)


class UnlockedUI(UI):
    """Call a local UI backend without holding the sync gate."""

    def __init__(
        self,
        backend,
        gate,
        progress=None,
        notifier=None,
        turn=None,
        waiting=None,
    ):
        """Wrap a backend and pause progress while asking.

        ``notifier`` (the daemon's log-and-desktop notification) takes
        the engine's ``notify`` messages: no local backend shows them,
        and nobody watches the daemon's log. ``turn`` (the daemon's
        ``QuestionTurn``) keeps its runs to one window at a time; only
        the "review now?" opener and the password are answered once
        for runs waiting at the same question. ``waiting`` (the
        daemon's ``_answer_wait``) wraps each question, so one left
        unanswered is notified and shown (PLAN 37).
        """
        self.backend = backend
        self.gate = gate
        self.progress = progress
        self.notifier = notifier
        self.turn = turn
        self.waiting = waiting

    def _call(self, method, *args, **kwargs):
        if self.progress is not None:
            with self.progress.paused():
                return self._unlocked_call(method, *args, **kwargs)
        return self._unlocked_call(method, *args, **kwargs)

    def _unlocked_call(self, method, *args, **kwargs):
        if self.waiting is not None and method != "notify":
            with self.waiting(method):
                return self._unlocked_question(method, *args, **kwargs)
        return self._unlocked_question(method, *args, **kwargs)

    def _unlocked_question(self, method, *args, **kwargs):
        self.gate.release()
        try:

            def call():
                return getattr(self.backend, method)(*args, **kwargs)

            if self.turn is None:
                return call()
            key = None
            if method == "password" or (
                method == "confirm" and args[:1] == (REVIEW_NOW,)
            ):
                # The same for every run (see QuestionTurn).
                key = (method, repr(args), repr(sorted(kwargs.items())))
            return self.turn.ask(key, call)
        finally:
            self.gate.acquire()

    def confirm(self, prompt, *, default=False):
        """Ask for confirmation without blocking other sync work."""
        return self._call("confirm", prompt, default=default)

    def credential_lookup(self, lookup):
        """Pause progress and release the gate for external approval."""
        return self._call("credential_lookup", lookup)

    def choose(self, prompt, options):
        return self._call("choose", prompt, options)

    def password(self, prompt, *, slot=None):
        if slot is None:
            return self._call("password", prompt)
        return self._call("password", prompt, slot=slot)

    def file_path(self, prompt):
        return self._call("file_path", prompt)

    def review(self, conflicts):
        return self._call("review", conflicts)

    def notify(self, message):
        if self.notifier is not None:
            # Bounded and asks nothing, so the gate stays held.
            return self.notifier(message)
        return self._call("notify", message)


class Controller:
    """Coordinate daemon requests, sync execution, leases, and triggers.

    The controller serializes lifecycle and sync operations.
    ``SyncEngine`` decides copy outcomes; the socket server calls it.
    """

    def __init__(
        self,
        config,
        *,
        engine_factory=None,
        apps=None,
        inhibitor=None,
        clock=time.monotonic,
        wall_clock=time.time,
        drive_resolver=identify_drive,
        rescue=None,
        sessions=None,
    ):
        """Initialize runtime state and injectable daemon adapters.

        Args:
            config: Loaded profile configuration.
            engine_factory: Optional synchronization engine factory.
            apps: Optional application lifecycle adapter.
            inhibitor: Optional shutdown/sleep inhibitor adapter.
            clock: Monotonic time source for scheduling.
            wall_clock: Wall-clock source for persisted lease expiry.
            drive_resolver: Function resolving mount identity.
            rescue: Optional runtime-hub rescue coordinator.
            sessions: Optional session manager.

        Notes:
            Creates runtime state, loads leases, and reconciles drives.
        """
        self.config = config
        self.directory = ensure_run_dir(config.profile)
        self.engine_factory = engine_factory or self._engine
        self.clock = clock
        self.drive_resolver = drive_resolver
        self.apps = apps
        self.inhibitor = inhibitor
        self.rescue = rescue
        self.sessions = sessions or SessionManager(config, self.directory)
        self.session_signatures = {}
        self.closing_sessions = {}
        self.reported_bad_sessions = set()
        self.next_session_scan = 0
        self.next_line_sweep = 0
        # One retirement worker at a time; it can wait for locks and
        # the cloud, which the tick must not.
        self.retiring = False
        self.next_retirement = 0
        self.leases = LeaseStore(
            self.directory,
            access_ttl=config.daemon["access_lease_ttl"],
            clock=wall_clock,
        )
        self.guard = threading.RLock()
        self.sync_gate = threading.Lock()
        self.question_turn = QuestionTurn()
        # Runs that wait for an answer; a launch may also ask.
        self.asking_runs = 0
        # Leases of drives reported by a logout and still attached.
        self.leaving = set()
        # Questions open longer than WAIT_NOTICE (PLAN 37); the timer
        # is replaced in tests.
        self.unanswered = 0
        self.timer = threading.Timer
        self.lifecycle_gate = threading.RLock()
        self.app_gate = threading.RLock()
        # Discoveries are numbered: an older one never replaces the
        # leases of a newer one (status refreshes run on request
        # threads).
        self.app_discovery = 0
        self.app_discovery_applied = 0
        self.pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=8, thread_name_prefix="kp-sync"
        )
        self.requests = concurrent.futures.ThreadPoolExecutor(
            max_workers=4, thread_name_prefix="kp-request"
        )
        self.queued_sync = None
        self.queued_request: dict = {}
        self.queued_debug: list = []
        self.inflight = 0
        # For subscribers: runs started, and how the last one ended.
        self.sync_runs = 0
        self.last_sync = None
        self.last_written = file_hash(config.hub)
        # Hub hash a failed run left; not re-triggered until it changes.
        self.failed_hub = None
        self.triggers = Triggers(
            debounce=config.daemon["debounce"],
            poll_interval=config.daemon["poll_interval"],
            idle_exit=config.daemon["idle_exit"],
            clock=clock,
        )
        self.watch = HubWatch(config.hub)
        self.credentials = credentials_for(config, self.directory)
        self.credential_state = {}
        # Accepted departures whose own sync has not ended yet.
        self.departures = 0
        # A logout was handled while the user's systemd was stopping.
        self.session_ending = False
        # Drives the periodic check found gone, and what was done.
        self.found_gone = {}
        for handle in self.credentials:
            handle.held = self._credentials_held
        # Owned ``rclone rcd`` transports, by endpoint name.
        self.rclone_daemons = {}
        self.stopping = False
        self.last_notification = -float("inf")
        self.pending_error = None
        self.key_wait_told: set[str] = set()
        # Whether the return of the key file has been acted on, and the
        # drive's arrival that could start nothing without it.
        self.key_return_seen = False
        self.unlaunched = None
        self.tick_failures = {}
        self.tick_retry_at = {}
        self.tick_last_error = {}
        self.tick_last_log = {}
        self.notified_missing = ()
        self.has_reachable_copy = self.last_written is not None
        self.rescue_needed = False
        self.next_app_scan = 0
        self.next_drive_scan = self.clock()
        self._tick_step("credentials", self._watch_credentials)
        # A drive gone meanwhile is left for the first tick's scan.
        succeeded, scan = self._tick_step("drives", self._reconcile_drives)
        if succeeded and not scan[0]:
            self.next_drive_scan = self.clock() + (
                config.daemon["poll_interval"] or 60
            )

    def _watch_credentials(self):
        """React to provider rclone configs appearing or going.

        A changed file triggers a sync while leases are held; the
        run imports it. A vanished file triggers one draining sync or
        drops the private copy at once when nothing needs it. Another
        process may still run rclone with the copy, so the drain only
        tries the credentials lock and retries on a later tick. While a
        departure still has its own sync to run, a vanished file is
        left for the tick after it.
        """
        for handle in self.credentials:
            digest = handle._external_digest()
            if digest is None and self._credentials_held():
                continue
            previous = self.credential_state.get(handle.name, digest)
            self.credential_state[handle.name] = digest
            busy = self.sync_gate.locked() or self.inflight
            if digest is not None and digest != previous:
                if self.leases.leases:
                    self.triggers.trigger(immediate=True)
            elif digest is None and handle.copy_exists():
                if previous is not None and self.leases.leases:
                    self.triggers.trigger(immediate=True)
                elif not self.leases.leases and not busy:
                    # An rcd holds the copy's lock; it must go first.
                    self._stop_rclone_daemon(handle.name)
                    handle.finish(wait=False)

    def _credentials_held(self):
        """Whether a later sync still needs the rclone copies.

        Also in an ending session: its final sync, in ``close``, has
        what applications saved while closing, and discards them.
        """
        with self.guard:
            return self.departures > 0 or self.stopping or self.session_ending

    def _note_session_end(self):
        """Learn, before a logout's hold ends, if this daemon stops."""
        if self.apps is None:
            return
        try:
            if self.apps.systemd.is_stopping():
                self.session_ending = True
        except Exception as exc:  # never at the cost of the logout
            error(f"cannot ask whether the session is ending: {exc}")

    def hold_credentials(self, request):
        """Keep the rclone copies until a departure's own sync ends.

        The provider withdraws its file as soon as the request is
        accepted, so a client that does not wait takes the hold before
        that. Any other run ending meanwhile must not drop the copy.

        Returns:
            A function that ends the hold; later calls do nothing.
        """
        if request["command"] not in {"detach", "down", "eject"}:
            return lambda: None
        with self.guard:
            self.departures += 1
        held = [True]

        def release():
            with self.guard:
                if held:
                    held.clear()
                    self.departures -= 1

        return release

    def _stop_rclone_daemon(self, name=None):
        """Stop owned rcd transports (all, or one endpoint's)."""
        for key, transport in list(self.rclone_daemons.items()):
            if name is None or key == name:
                try:
                    transport.stop()
                except Exception as exc:
                    error(
                        f"stopping rclone rcd for {key} failed: "
                        f"{type(exc).__name__}: {exc}"
                    )

    def _tick_step(self, name, operation, *, circuit_breaker=True):
        now = self.clock()
        if now < self.tick_retry_at.get(name, 0):
            return False, None
        try:
            result = operation()
        except Exception as exc:
            failures = self.tick_failures.get(name, 0) + 1
            self.tick_failures[name] = failures
            delay = min(
                max(1, self.config.daemon["poll_interval"] or 60),
                2 ** min(failures - 1, 10),
            )
            self.tick_retry_at[name] = now + delay
            signature = f"{type(exc).__name__}: {exc}"
            if (
                self.tick_last_error.get(name) != signature
                or now - self.tick_last_log.get(name, -float("inf")) >= 60
            ):
                error(
                    f"daemon tick {name} failed; retrying in {delay}s: "
                    f"{signature}"
                )
                self.tick_last_error[name] = signature
                self.tick_last_log[name] = now
            if circuit_breaker and failures >= 5:
                error(
                    f"daemon tick {name} failed {failures} consecutive times; "
                    "stopping"
                )
                raise RuntimeError(
                    f"daemon tick {name} failed {failures} consecutive times"
                ) from exc
            return False, None
        self.tick_failures.pop(name, None)
        self.tick_retry_at.pop(name, None)
        self.tick_last_error.pop(name, None)
        self.tick_last_log.pop(name, None)
        return True, result

    @classmethod
    def production(cls, config):
        """Create a controller with the production system adapters."""
        from kp_sync.daemon.apps import AppManager
        from kp_sync.daemon.inhibit import LogindInhibitor, LogindWatch
        from kp_sync.daemon.rescue import RescueCoordinator

        directory = ensure_run_dir(config.profile)
        return cls(
            config,
            apps=AppManager(config),
            inhibitor=LogindInhibitor(watch=LogindWatch()),
            rescue=RescueCoordinator(config, directory),
        )

    def _reconcile_drives(self):
        """Take the leases of mounted drives; find those that are gone.

        Returns:
            The identities of attached drives no longer mounted, and
            whether a mounted one had no lease.
        """
        recorded = list_drives(
            self.directory, remove_stale=False, include_stale=True
        )
        mounted = {
            drive.identity
            for drive in list_drives(
                self.directory,
                remove_stale=False,
                identity_resolver=self.drive_resolver,
            )
        }
        leased = {
            name.removeprefix("drive:")
            for name, lease in self.leases.leases.items()
            if lease.kind == "drive"
        }
        for identity in mounted:
            self.leases.take(f"drive:{identity}", "drive")
        gone = (leased | {drive.identity for drive in recorded}) - mounted
        gone -= {
            drive.identity
            for drive in recorded
            if drive.identity in gone and self._maybe_mounted(drive)
        }
        return gone, bool(mounted - leased)

    def _recorded_drive(self, identity):
        """Return an attached drive, mounted or not, or ``None``."""
        for drive in list_drives(
            self.directory, remove_stale=False, include_stale=True
        ):
            if drive.identity == identity:
                return drive
        return None

    def _retired_drives(self):
        """Copy identities (``drive:ID``) of retired key drives."""
        from kp_sync.state import HistoryState

        try:
            state = HistoryState.load(self.directory / "state.json")
        except (OSError, ValueError) as exc:
            detail(f"retired drives are not known: {exc}")
            return set()
        return state.decommissioned()

    def _maybe_mounted(self, drive):
        return still_mounted(drive, self.drive_resolver, unidentified=True)

    def _depart(self, identity):
        """Handle a drive found gone as the event that never came.

        It undoes what the drive's arrival did, through the same steps
        as ``drive-sync down``.
        """
        with self.guard:
            if identity in self.found_gone:
                return  # accepted already
            command = "detach"
            for drive in list_drives(
                self.directory, remove_stale=False, include_stale=True
            ):
                if drive.identity == identity and drive.mode == "main":
                    command = "down"
            self.found_gone[identity] = command
        info(f"drive {identity} is gone without an event; {command}")

        self.accept(
            {
                "command": command,
                "drive_id": identity,
                "drive_event": True,
                "found_gone": True,
            }
        )

    def accept(self, request, owner=None):
        """Handle a request in the background, for nobody waiting."""
        release = self.hold_credentials(request)
        try:
            future = self.requests.submit(
                log.carried(self.handle), request, None, owner
            )
        except BaseException:
            release()
            raise
        future.add_done_callback(lambda _done: release())
        future.add_done_callback(_report_background_error)
        return future

    def _outdated_event(self, request):
        """Why a drive event must be ignored, or ``None``."""
        identity = request["drive_id"]
        if self._drive_present(request):
            # Accepted before the drive came back but handled after it.
            self.found_gone.pop(identity, None)
            return "is mounted again"
        with self.guard:
            if not request.get("found_gone"):
                if self.found_gone.get(identity) == request["command"]:
                    return "was found gone already"
                return None
            records = [
                drive
                for drive in list_drives(
                    self.directory, remove_stale=False, include_stale=True
                )
                if drive.identity == identity
            ]
            if any(map(self._maybe_mounted, records)):
                self.found_gone.pop(identity, None)
                return "may be mounted again"
            known = records or f"drive:{identity}" in self.leases.leases
        return None if known else "has been released meanwhile"

    def _engine(self, ui):
        endpoints = list(
            endpoints_from_config(
                self.config,
                self.directory,
                rclone_daemons=self.rclone_daemons,
                # Only the drive check may drop a record: it says how
                # the drive arrived. Have it look soon.
                remove_stale_drives=False,
            )
        )
        self.next_drive_scan = min(self.next_drive_scan, self.clock())
        for endpoint in endpoints:
            credentials = getattr(endpoint, "credentials", None)
            if credentials is not None:
                credentials.held = self._credentials_held
        with self.guard:
            access_active = ACCESS_LEASE in self.leases.leases
        if access_active:
            from kp_sync.endpoints.access import AccessEndpoint

            _, database, _ = access_paths(self.config, self.directory)
            if database.is_file() and not database.is_symlink():
                identity = access_identity(self.directory, create=False)
                endpoints.append(
                    AccessEndpoint(database, identity or ACCESS_IDENTITY)
                )
        engine = SyncEngine(
            self.config,
            endpoints,
            run_directory=self.directory,
            ui=ui,
        )
        if self.apps is not None:
            with self.app_gate:
                engine.hub.foreign_writers = self.apps.foreign_writers
        return engine

    def _ui(self, request, connection, progress=None):
        mode = request.get("ui", self.config.ui["mode"])
        if (
            mode == "tty"
            and request.get("wait", True)
            and connection is not None
        ):
            return RemoteUI(connection, self.config, self.sync_gate)
        if mode == "tty":
            mode = "none"
        if mode == "auto":
            mode = (
                "gui"
                if os.environ.get("DISPLAY")
                or os.environ.get("WAYLAND_DISPLAY")
                else "none"
            )
        return UnlockedUI(
            create_ui(
                mode,
                timeout=self.config.ui["dialog_timeout"],
                gui=self.config.ui["gui"],
            ),
            self.sync_gate,
            progress,
            notifier=self._notify,
            turn=self.question_turn,
            waiting=self._answer_wait,
        )

    def sync(self, request=None, connection=None, *, queued=None):
        """Run sync or restore under the serialized sync gate.

        Args:
            request: Validated daemon request, or an empty sync request.
            connection: Waiting client for remote UI questions.
            queued: Future identifying the coalesced run, if any.

        Returns:
            JSON-compatible engine outcome.

        Raises:
            RuntimeError: If pending state is invalid or sync fails.

        Notes:
            Updates hub tracking, session ancestry, and triggers after a
            non-dry-run operation.
        """
        request = request or {}
        try:
            PendingStore(self.directory).load()
        except PendingError as exc:
            with self.guard:
                self.pending_error = str(exc)
                self.leases.take("pending", "pending")
            raise RuntimeError(
                "sync is disabled because pending decisions are invalid: "
                f"{exc}"
            ) from exc
        self.pending_error = None
        with self.sync_gate:
            with self.guard:
                if queued is not None and self.queued_sync is queued:
                    self.queued_sync = None
                self.inflight += 1
                self.sync_runs += 1
                if not request.get("dry_run", False):
                    # A dry run does not do what a trigger asked for.
                    self.triggers.due = None
            ended = "failed"
            try:
                mode = request.get("ui", self.config.ui["mode"])
                window = progress_backend(self.config.ui["gui"])
                progress = SyncProgress(
                    backend=window or "zenity",
                    enabled=bool(
                        self.config.ui["progress"]
                        and window is not None
                        and mode in {"auto", "gui"}
                        and (
                            os.environ.get("DISPLAY")
                            or os.environ.get("WAYLAND_DISPLAY")
                        )
                    ),
                    database_info=(
                        f"Profile: {self.config.profile or 'default'} | "
                        f"Database: {self.config.hub}"
                    ),
                )
                ui = self._ui(request, connection, progress)
                before = file_hash(self.config.hub)
                try:
                    engine = self.engine_factory(ui)
                    with progress:
                        if request.get("command") == "restore":
                            outcome = engine.restore(
                                request["source_kind"],
                                request["source_value"],
                                mode=request.get("restore_mode", "merge"),
                                dry_run=request.get("dry_run", False),
                            )
                        else:
                            outcome = engine.sync(
                                dry_run=request.get("dry_run", False)
                            )
                except Exception:
                    if not request.get("dry_run", False):
                        with self.guard:
                            # Drop this run's own hub events; a new save
                            # or hash still triggers, polls still retry.
                            self.watch.read()
                            self.failed_hub = file_hash(self.config.hub)
                            self._update_rescue()
                    raise
                after = file_hash(self.config.hub)
                if not request.get("dry_run", False):
                    with self.guard:
                        self.failed_hub = None
                        self.last_written = (
                            outcome.current
                            if outcome.action in {"committed", "unchanged"}
                            else before
                        )
                        self.watch.read()
                        self._snapshot_sessions(outcome)
                        if after != self.last_written:
                            self.triggers.trigger()
                        if before != after and self.apps is not None:
                            with self.app_gate:
                                self.apps.hub_updated()
                        if (
                            self.apps is not None
                            and after is not None
                            and after == self.last_written
                            and outcome.action in {"committed", "unchanged"}
                        ):
                            with self.app_gate:
                                self.apps.hub_synced()
                        self._update_rescue()
                        self.watch.read()
                        self.has_reachable_copy = after is not None or any(
                            state != "missing"
                            for state in outcome.classifications.values()
                        )
                    missing = (
                        tuple(sorted(outcome.missing))
                        if self.has_reachable_copy
                        else ()
                    )
                    if missing and missing != self.notified_missing:
                        self._notify(
                            "KeePass endpoints unavailable: "
                            + ", ".join(missing)
                        )
                    self.notified_missing = missing
                    try:
                        self._warn_stale_cloud(outcome)
                    except Exception as exc:
                        error(f"cloud staleness check failed: {exc}")
                ended = outcome.action
                return outcome.to_dict()
            finally:
                with self.guard:
                    self.last_sync = {
                        "run": self.sync_runs,
                        "action": ended,
                        "dry_run": bool(request.get("dry_run", False)),
                    }
                    self.inflight -= 1
                    self.triggers.idle_since = self.clock()

    def _update_rescue(self):
        """Check the hub after a run; a problem never fails the run."""
        if self.rescue is None:
            return
        try:
            self.rescue_needed = self.rescue.update()
        except Exception as exc:
            error(f"rescue check failed: {exc}")

    def queue_sync(self, request=None, connection=None):
        """Queue sync and coalesce ordinary requests into one follow-up.

        Args:
            request: Optional sync, restore, or dry-run request.
            connection: Waiting client for terminal UI questions.

        Returns:
            Future resolving to the engine outcome.
        """
        if request and (
            request.get("dry_run")
            or request.get("ui") == "tty"
            or request.get("command") == "restore"
        ):
            return self.pool.submit(
                log.carried(self.sync), request, connection
            )
        request = dict(request or {})
        with self.guard:
            if self.queued_sync is not None:
                queued = self.queued_request
                # A waiting desktop client must not inherit a background
                # request's "none" UI, or questions would be deferred.
                if queued.get("ui") == "none" and request.get("ui") != "none":
                    queued.pop("ui", None)
                    if "ui" in request:
                        queued["ui"] = request["ui"]
                joined = self.queued_sync
                # A debugged request joining the run is debugged in it.
                self.queued_debug.extend(
                    request
                    for request in log.current_requests()
                    if request not in self.queued_debug
                )
            else:
                joined = None
                future = concurrent.futures.Future()
                self.queued_sync = future
                self.queued_request = request
                listeners = list(log.current_requests())
                self.queued_debug = listeners
        if joined is not None:
            debug("sync request joined the already queued run")
            return joined

        def execute():
            try:
                future.set_result(
                    self.sync(request, connection, queued=future)
                )
            except Exception as exc:
                error(f"daemon sync failed: {exc}")
                future.set_exception(exc)
            finally:
                # A run that failed before taking the slot (an invalid
                # pending file) is no longer queued: later requests
                # must start a new run, not join this finished one.
                with self.guard:
                    if self.queued_sync is future:
                        self.queued_sync = None

        try:
            task = self.pool.submit(log.run_for, listeners, execute)
        except RuntimeError:
            # The daemon has stopped: nobody may wait for this run.
            with self.guard:
                if self.queued_sync is future:
                    self.queued_sync = None
            future.cancel()
            raise
        debug(
            "sync queued"
            + (f" for {request['command']}" if "command" in request else "")
        )

        def cancelled(done):
            if done.cancelled():
                with self.guard:
                    if self.queued_sync is future:
                        self.queued_sync = None
                future.cancel()

        task.add_done_callback(cancelled)
        return future

    def disconnect(self, owner):
        """Release connection-owned leases and schedule cleanup."""
        with self.guard:
            needs_sync = any(
                lease.owner == owner and lease.kind != "session"
                for lease in self.leases.leases.values()
            )
            self.leases.disconnect(owner)
        if needs_sync and not self.stopping:
            self.queue_sync({"ui": "none"})

    def status(self):
        """Return cached status, leases, sessions, rescue flag, syncing.

        ``syncing`` is true while a synchronization is queued, holds or
        waits for the sync slot (a GUI does not restart a daemon then,
        nor does ``upgrade`` stop it): a refresh that drops an exited
        application's lease queues its post-sync before answering.
        """
        result = (
            SyncEngine(
                self.config, (), run_directory=self.directory, ui=NoneUI()
            )
            .status()
            .to_dict()
        )
        with self.guard:
            result["leases"] = self.leases.to_dict()
            access_active = ACCESS_LEASE in self.leases.leases
        if access_active:
            identity = (
                access_identity(self.directory, create=False)
                or ACCESS_IDENTITY
            )
            result["sessions"].setdefault(
                identity,
                {
                    "identity": identity,
                    "name": ACCESS_DISPLAY_NAME,
                    "state": "not yet synchronized",
                },
            )["lifecycle"] = "live"
        result["rescue_needed"] = self.rescue_needed
        with self.guard:
            result["syncing"] = self._syncing()
            result["waiting"] = self.unanswered > 0
        return result

    def _syncing(self):
        """Whether a sync is queued, waits for or holds the slot.

        Called with ``guard`` held.
        """
        return bool(
            self.sync_gate.locked()
            or self.inflight
            or self.queued_sync is not None
        )

    def event_state(self):
        """The state a subscriber is told about, without content.

        Returns:
            ``sync`` (running, runs started, how the last one ended),
            ``leases`` (names and kinds) and ``decisions`` (how many
            are pending; ``None`` when the file is invalid).
        """
        with self.guard:
            sync = {
                "syncing": self._syncing(),
                "waiting": self.unanswered > 0,
                "runs": self.sync_runs,
                "last": dict(self.last_sync) if self.last_sync else None,
            }
            leases = sorted(
                (
                    {"name": name, "kind": lease.kind}
                    for name, lease in self.leases.leases.items()
                ),
                key=lambda lease: lease["name"],
            )
        try:
            count = len(PendingStore(self.directory).load()["decisions"])
        except (OSError, PendingError, ValueError):
            count = None
        return {
            "sync": sync,
            "leases": {"leases": leases},
            "decisions": {"count": count},
        }

    def _desktop_ui(self):
        # Waits for an open sync question: one window at a time.
        return _TakingTurns(
            create_ui(
                (
                    "gui"
                    if os.environ.get("DISPLAY")
                    or os.environ.get("WAYLAND_DISPLAY")
                    else "none"
                ),
                timeout=self.config.ui["dialog_timeout"],
                gui=self.config.ui["gui"],
            ),
            self.question_turn,
        )

    @staticmethod
    def _cloud_launch_message(offline, *, late=False):
        """The launch warning; ``late`` once the application is open."""
        clouds = "; ".join(f"{identity}: {text}" for identity, text in offline)
        if late:
            opening = (
                f"The cloud could not be reached ({clouds}). KeePassXC is "
                "open on this machine's copy"
            )
        else:
            opening = (
                f"The cloud cannot be reached ({clouds}). KeePassXC opens "
                "this machine's copy"
            )
        return (
            opening + ", which may be missing changes made elsewhere; your "
            "changes stay here until the cloud is reached again."
        )

    def _late_cloud_warning(self, future):
        """After a launch that outran its pre-sync: warn if offline.

        Runs in the thread that completed the sync, so the dialog gets
        its own thread and never holds the sync slot.
        """
        try:
            if future.cancelled() or future.exception() is not None:
                return  # failures are notified as usual
            offline = self._offline_clouds(future.result())
        except Exception as exc:
            error(f"late cloud warning failed: {exc}")
            return
        if offline:
            threading.Thread(
                target=self._warn_quietly,
                args=(self._cloud_launch_message(offline, late=True),),
                daemon=True,
            ).start()

    def _warn_quietly(self, message):
        try:
            self._desktop_ui().warn(message)
        except Exception as exc:  # a dialog must never break a launch
            error(f"cloud warning dialog failed: {exc}")
            self._notify(message)

    def _offline_clouds(self, outcome):
        """Unreachable clouds in an outcome, with contact phrases."""
        from kp_sync import cloud_contact
        from kp_sync.state import HistoryState

        missing = set(outcome.get("missing") or ())
        identities = [
            identity
            for identity in cloud_contact.cloud_identities(self.config)
            if identity in missing
        ]
        if not identities:
            return []
        try:
            copies = HistoryState.load(self.directory / "state.json").copies
        except Exception:
            copies = {}
        contacts = cloud_contact.last_contact(
            self.directory, identities, copies
        )
        return [
            (identity, cloud_contact.describe(contacts[identity]))
            for identity in identities
        ]

    def _warn_stale_cloud(self, outcome):
        """Notify when hub changes waited too long for the cloud."""
        from kp_sync import cloud_contact

        hours = self.config.daemon["cloud_warning_hours"]
        offline = self._offline_clouds(outcome.to_dict())
        if not hours or not offline:
            return
        limit = hours * 3600
        status = SyncEngine(
            self.config, (), run_directory=self.directory, ui=NoneUI()
        ).status()
        if not status.summary.get("hub_unsynced"):
            return
        waited = [
            cloud_contact.seconds_since(
                contact.get("reached_at") or contact.get("synced_at")
            )
            for contact in status.cloud.values()
        ]
        if not waited or any(
            seconds is not None and seconds < limit for seconds in waited
        ):
            return
        if not cloud_contact.warning_due(self.directory, limit):
            return
        self._notify(
            "KeePass changes on this machine have not reached the cloud ("
            + "; ".join(f"{identity}: {text}" for identity, text in offline)
            + "). Connect to the network, or plug a key drive to keep a "
            "copy."
        )
        cloud_contact.record_warning(self.directory)

    #: Seconds a sync's question may stay open before it is notified:
    #: long enough not to notify someone answering at the laptop.
    WAIT_NOTICE = 60

    @contextlib.contextmanager
    def _answer_wait(self, method):
        """Around one sync question: if it is still open after
        ``WAIT_NOTICE`` seconds, notify once and report ``waiting``
        (status, events, the tray) until it is answered. A run nobody
        started at the laptop (a relay upload, a session's save) would
        otherwise wait unseen behind its window."""
        fired = threading.Event()
        lock = threading.Lock()
        done = [False]

        def still_open():
            with lock:
                if done[0]:
                    return
                fired.set()
                with self.guard:
                    self.unanswered += 1
            what = (
                "the database password"
                if method == "password"
                else "your answer"
            )
            profile = (
                f" ({self.config.profile})" if self.config.profile else ""
            )
            self._notify(
                f"KeePass sync{profile}: a synchronization waits for {what} "
                "in a window on this desktop; changes, such as a save from "
                "another machine, stay unsynchronized until it is answered"
            )

        timer = self.timer(self.WAIT_NOTICE, still_open)
        timer.daemon = True
        timer.start()
        with self.guard:
            self.asking_runs += 1
        try:
            yield
        finally:
            timer.cancel()
            with self.guard:
                self.asking_runs -= 1
            with lock:
                done[0] = True
                if fired.is_set():
                    with self.guard:
                        self.unanswered -= 1

    def _notify(self, message):
        info(message)
        if self.config.ui["notify"]:
            from kp_sync.daemon.apps import NotificationError, notify_user

            try:
                notify_user(message)
            except NotificationError as exc:
                error(f"desktop notification failed: {exc}")

    def handle(self, request, connection=None, owner=None):
        """Route one validated request to lifecycle or sync handling.

        Args:
            request: Validated protocol request.
            connection: Optional waiting client connection.
            owner: Identifier used for connection-bound leases.

        Returns:
            Operation result or sync outcome.

        Raises:
            ProtocolError: If a request cannot be serviced as specified.
        """
        # Field names only: values may name paths or hold user input.
        debug(
            f"request {request['command']} "
            f"({', '.join(sorted(set(request) - {'command'})) or 'no fields'})"
        )
        if request["command"] in {
            "attach",
            "detach",
            "up",
            "down",
            "eject",
            "run",
            ACCESS_REQUEST,
            "restore",
        }:
            release = self.hold_credentials(request)
            try:
                with self.lifecycle_gate:
                    try:
                        return self._handle(request, connection, owner)
                    except BaseException:
                        if request.get("found_gone"):
                            # The real event, if it comes, must be
                            # handled: it waits for this gate.
                            self.found_gone.pop(request["drive_id"], None)
                        raise
                    finally:
                        if request.get("reason") == "logout":
                            self._note_session_end()
            finally:
                release()
        return self._handle(request, connection, owner)

    def _handle(self, request, connection=None, owner=None):
        command = request["command"]
        if command == "status":
            if request.get("refresh") and not self.stopping:
                # Look for applications now, not at the next poll, so
                # the leases reported are current (upgrade relies on
                # them, with the rules this daemon runs with).
                try:
                    self._refresh_apps(force=True)
                except Exception as exc:  # still answer, as the poll would
                    error(
                        "application discovery failed; leases are from "
                        f"the last poll: {exc}"
                    )
            return self.status()
        if command == ACCESS_REQUEST:
            return self._access_operation(request, connection)
        if command in {"sync", "resolve", "restore"}:
            return self.queue_sync(request, connection).result()
        if command in {"lease", "release"}:
            kind = request.get("kind", "client")
            if kind not in {"client", "session", ACCESS_LEASE_KIND}:
                raise ProtocolError("invalid client lease kind")
            name = request.get("name")
            if not name:
                raise ProtocolError("lease name is required")
            if not name.startswith(f"{kind}:"):
                raise ProtocolError("lease name must use its kind prefix")
            if kind != ACCESS_LEASE_KIND and not request.get("wait", True):
                raise ProtocolError(
                    "connection-bound leases require a persistent connection"
                )
            with self.guard:
                if command == "lease":
                    self.leases.take(
                        name,
                        kind,
                        owner=None if kind == ACCESS_LEASE_KIND else owner,
                    )
                else:
                    self.leases.release(
                        name,
                        owner=None if kind == ACCESS_LEASE_KIND else owner,
                    )
            if command == "lease" and kind == "session":
                return {"action": "lease"}
            return self.queue_sync(request, connection).result()
        if command in {"up", "down"} and self.config.hub_persistent:
            # Main-mode drive events start and quit applications, which
            # a machine with a persistent hub normally does not want.
            info(
                f"WARNING: {command} on a profile with a persistent hub "
                f"{'starts' if command == 'up' else 'may quit'} "
                "KeePassXC; drive hooks for this machine should use "
                "drive-sync --mode secondary (attach/detach)"
            )
        if self._repeats_nothing(request):
            return {"action": "drive event ignored"}
        if command in {"attach", "up"} and request.get("mountpoint"):
            mount = Path(request["mountpoint"]).expanduser().resolve()
            actual = self.drive_resolver(mount)
            identity = request.get("drive_id", actual)
            if identity != actual:
                raise ValueError(
                    "drive identity does not match the mounted filesystem"
                )
            with self.guard:
                # The look at the drive takes time.
                if self._repeats_nothing(request):
                    return {"action": "drive event ignored"}
                drive = register_drive(
                    self.directory,
                    mount,
                    identity,
                    mode="main" if command == "up" else "secondary",
                )
                self.found_gone.pop(drive.identity, None)
                self.leases.take(f"drive:{drive.identity}", "drive")
                self.leaving.discard(f"drive:{drive.identity}")
            request = {**request, "drive_id": drive.identity}
            with file_lock(
                ensure_run_dir() / "keydisk.lock",
                self.config.sync["lock_timeout"],
            ):
                marker = pending_attach_path(self.config.profile, identity)
                marker.unlink(missing_ok=True)
                _fsync_directory(marker.parent)
        elif command == "attach":
            raise ProtocolError("attach requires a mountpoint")
        reason = request.get("reason")
        if command == "up" and reason in STAYING:
            # Published again: the application's state is the user's.
            return self.queue_sync(request, connection).result()
        if command in {"detach", "down"} and reason is not None:
            drive = self._recorded_drive(request.get("drive_id"))
            here = drive is not None and self._maybe_mounted(drive)
            if reason == "logout":
                # Nobody is left to answer a question.
                request = {**request, "ui": "none"}
                if here:
                    return self._log_out(request, connection, drive.identity)
            elif here or drive is None:
                return self.queue_sync(request, connection).result()
        if request.get("drive_event") and request.get("drive_id"):
            outdated = self._outdated_event(request)
            if outdated is not None:
                info(
                    f"{command} ignored: drive {request['drive_id']} "
                    f"{outdated}"
                )
                return {"action": "drive event ignored"}
        if command in {"detach", "down", "eject"}:
            self._detach(request, eject=command == "eject")
            if command in {"down", "eject"}:
                return self._down(request, connection)
            return self.queue_sync(request, connection).result()
        if command in {"run", "up"}:
            return self._run(request, connection)
        return self.queue_sync(request, connection).result()

    def _access_operation(self, request, connection):
        operation = request["operation"]
        if request.get("db_path") != self.config.access.get("db_path"):
            raise ProtocolError(
                "DB_PATH does not match the configured access database path"
            )
        if operation in {"PUT", "DELETE", "MOVE"} and not request.get(
            "identified_user"
        ):
            raise ProtocolError(
                "file operation requires an authenticated user"
            )
        file_path = request.get("file_path", "")
        destination = request.get("destination", "")
        validate_operation(
            self.config,
            self.directory,
            operation,
            file_path,
            destination,
        )
        if operation == "BEGIN":
            return self._begin_access(request, connection)
        if operation == "END":
            return self._end_access(request, connection)

        _, database, _ = access_paths(self.config, self.directory)
        if operation == "GET":
            with file_lock(
                self.directory / ACCESS_LOCK_FILE,
                self.config.sync["lock_timeout"],
            ):
                if in_transit(self.directory, now=self.leases.clock()):
                    raise AccessOperationError(
                        "staged database upload is still in transit"
                    )
                if not database.is_file() or database.is_symlink():
                    raise AccessOperationError("staged database is missing")
                self._activate_access(request, connection)
                self._refresh_stale_access_copy(request, connection, database)
            return {"action": access_result("GET")}

        with file_lock(
            self.directory / ACCESS_LOCK_FILE,
            self.config.sync["lock_timeout"],
        ):
            # A write never waits for the other copies: KeePass has
            # already deleted the old file when it asks for the MOVE.
            self._take_access_lease(request, connection)
            access_sync, _ = apply_file_operation(
                self.config,
                self.directory,
                operation=operation,
                file_path=file_path,
                destination=destination,
                upload_id=request.get("upload_id"),
            )
            if (
                operation == "DELETE"
                and file_path == self.config.access["db_path"]
            ):
                mark_transit(self.directory, now=self.leases.clock())
            elif (
                operation == "PUT"
                and file_path == self.config.access["db_path"]
            ):
                clear_transit(self.directory)
            elif operation == "MOVE":
                if destination == self.config.access["db_path"]:
                    clear_transit(self.directory)
                elif file_path == self.config.access["db_path"]:
                    mark_transit(self.directory, now=self.leases.clock())
        if access_sync:
            self.queue_sync(request, connection)
        return {"action": access_result(operation)}

    def _begin_access(self, request, connection):
        with file_lock(
            self.directory / ACCESS_LOCK_FILE,
            self.config.sync["lock_timeout"],
        ):
            return self._begin_access_locked(request, connection)

    def _begin_access_locked(self, request, connection):
        self._prepare_access_lifecycle()
        _, database, _ = access_paths(self.config, self.directory)
        if database.is_symlink():
            raise AccessOperationError(
                "staged database must not be a symbolic link"
            )
        created = not database.exists()
        if created:
            outcome = self.queue_sync(request, connection).result()
            if not self.config.hub.is_file() or self.config.hub.is_symlink():
                raise AccessOperationError(
                    "no database copy is available for access staging"
                    + _not_reached(outcome)
                )
            atomic_copy(self.config.hub, database)
        with self.guard:
            new_lease = ACCESS_LEASE not in self.leases.leases
            self.leases.take(ACCESS_LEASE, ACCESS_LEASE_KIND)
            self.triggers.leases_changed(True)
        if created or new_lease:
            clean = False
            try:
                outcome = self.queue_sync(request, connection).result()
                clean = not (
                    outcome.get("pending")
                    or outcome.get("missing")
                    or outcome.get("action") == "unavailable"
                )
            finally:
                if not clean:
                    # With the lease, a retry would skip the pre-sync.
                    self._release_access_lease()
            if not clean:
                raise AccessOperationError(
                    "the relay's access could not start because its "
                    "pre-sync is pending or incomplete" + _not_reached(outcome)
                )
        return {"action": access_result("BEGIN")}

    def _release_access_lease(self):
        with self.guard:
            self.leases.release(ACCESS_LEASE)
            self.triggers.leases_changed(bool(self.leases.leases))

    def _take_access_lease(self, request, connection):
        """Take or renew the lease; a new one syncs later."""
        self._prepare_access_lifecycle()
        with self.guard:
            new_lease = ACCESS_LEASE not in self.leases.leases
            self.leases.take(ACCESS_LEASE, ACCESS_LEASE_KIND)
            self.triggers.leases_changed(True)
        if new_lease:
            self.queue_sync(request, connection)

    def _activate_access(self, request, connection):
        """Take or renew the lease for a GET; a new one pre-syncs."""
        self._prepare_access_lifecycle()
        with self.guard:
            new_lease = ACCESS_LEASE not in self.leases.leases
            self.leases.take(ACCESS_LEASE, ACCESS_LEASE_KIND)
            self.triggers.leases_changed(True)
        if new_lease:
            outcome = self.queue_sync(request, connection).result()
            if (
                outcome.get("pending")
                or outcome.get("missing")
                or outcome.get("action") == "unavailable"
            ):
                raise AccessOperationError(
                    "the relay's pre-sync is pending or incomplete; "
                    "staged data was retained"
                )

    def _prepare_access_lifecycle(self):
        identity = access_identity(self.directory, create=False)
        staging = _access_staging_directory(self.config, self.directory)
        for (
            pending_identity,
            owner_id,
            _,
        ) in self.sessions.store.pending_retirements():
            if owner_id != ACCESS_OWNER_ID:
                continue
            if pending_identity == identity or (
                identity is None and staging.exists()
            ):
                raise AccessOperationError(
                    f"{CLEANUP_PENDING}; retry after daemon recovery"
                )
        return access_identity(self.directory)

    def _end_access(self, request, connection):
        with file_lock(
            self.directory / ACCESS_LOCK_FILE,
            self.config.sync["lock_timeout"],
        ):
            return self._finish_access(request, connection)

    def _finish_access(self, request, connection):
        staging_path = _access_staging_directory(self.config, self.directory)
        identity = (
            access_identity(self.directory, create=False) or ACCESS_IDENTITY
        )
        with self.guard:
            access_active = ACCESS_LEASE in self.leases.leases
        if not access_active and not staging_path.exists():
            return {"action": access_result("END")}
        pending = {
            entry_identity: owner_id
            for entry_identity, owner_id, _ in (
                self.sessions.store.pending_retirements()
            )
        }
        if pending.get(identity) == ACCESS_OWNER_ID:
            with file_lock(
                self.directory / "lock",
                self.config.sync["lock_timeout"],
            ):
                self._complete_access_cleanup(identity, staging_path)
            self._release_access_lease()
            return {"action": access_result("END")}
        staging, database, _ = access_paths(self.config, self.directory)
        if staging.is_symlink():
            raise AccessOperationError(
                "refusing to remove unsafe staging directory"
            )
        unfinished = sorted(
            path.name for path in staging.iterdir() if path != database
        )
        if unfinished:
            raise AccessOperationError(
                "the relay has unfinished uploads; staged files were "
                f"retained in {staging}: {', '.join(unfinished)}"
            )
        if in_transit(self.directory, now=self.leases.clock()):
            raise AccessOperationError(
                "the relay has an unfinished database save; staged files "
                "were retained"
            )
        with self.guard:
            self.leases.take(ACCESS_LEASE, ACCESS_LEASE_KIND)
            self.triggers.leases_changed(True)
        try:
            outcome = self.queue_sync(request, connection).result()
        except BaseException:
            self._release_access_lease()
            raise
        clean = (
            not outcome.get("pending")
            and not outcome.get("missing")
            and outcome.get("action") != "unavailable"
        )
        if clean:
            with file_lock(
                self.directory / "lock",
                self.config.sync["lock_timeout"],
            ):
                self.sessions.store.prepare_retirement(
                    identity, ACCESS_OWNER_ID
                )
                self._complete_access_cleanup(identity, staging)
        self._release_access_lease()
        if not clean:
            raise AccessOperationError(
                "the relay's post-sync is pending; staged files were retained"
            )
        return {"action": access_result("END")}

    def _complete_access_cleanup(self, identity, staging):
        current = access_identity(self.directory, create=False)
        if current not in {None, identity}:
            return
        if staging.is_symlink():
            raise AccessOperationError(
                "refusing to remove unsafe staging directory"
            )
        if staging.exists():
            shutil.rmtree(staging)
            _fsync_directory(staging.parent)
        lifecycle_path = self.directory / LIFECYCLE_FILE
        if current == identity:
            lifecycle_path.unlink(missing_ok=True)
            _fsync_directory(lifecycle_path.parent)
        if current in {None, identity}:
            clear_transit(self.directory)

    def _refresh_stale_access_copy(self, request, connection, database):
        from kp_sync.history import current_version, is_ancestor
        from kp_sync.state import HistoryState

        try:
            state = HistoryState.load(self.directory / "state.json")
        except (OSError, ValueError):
            return
        identity = (
            access_identity(self.directory, create=False) or ACCESS_IDENTITY
        )
        record = state.copies.get(identity)
        if record is None or database_hash(database) != record.sha256:
            return
        current = current_version(state.versions, state.copies)
        if (
            current is None
            or record.version == current
            or not is_ancestor(record.version, current, state.versions)
        ):
            return
        future = self.queue_sync(request, connection)
        try:
            future.result(timeout=3)
        except concurrent.futures.TimeoutError:
            info(
                "relay GET serving the current staged copy while refresh "
                "continues"
            )

    def _drive_present(self, request):
        """Whether the request's drive is attached and still mounted."""
        return any(
            drive.identity == request.get("drive_id")
            for drive in list_drives(
                self.directory,
                remove_stale=False,
                identity_resolver=self.drive_resolver,
            )
        )

    def _departing_drive(self, request, drives):
        """Return the identity of the drive a request releases.

        Without a drive or mountpoint it is the only one attached.

        Raises:
            RuntimeError: If that names no drive, saying what to type.
        """
        identity = request.get("drive_id")
        if identity is not None:
            return identity
        profile = self.config.profile
        where = f" to profile {profile}" if profile else ""
        if request.get("mountpoint"):
            mount = Path(request["mountpoint"]).expanduser().resolve()
            for drive in drives:
                if drive.mountpoint == mount:
                    return drive.identity
            raise RuntimeError(f"no key drive at {mount} is attached{where}")
        if not drives:
            raise RuntimeError(f"no key drive is attached{where}")
        if len(drives) > 1:
            option = f" --profile {profile}" if profile else ""
            places = ", ".join(str(drive.mountpoint) for drive in drives)
            raise RuntimeError(
                f"{len(drives)} key drives are attached{where}; name one: "
                f"kp-sync{option} {request['command']} MOUNTPOINT, where "
                f"MOUNTPOINT is one of: {places}"
            )
        return drives[0].identity

    def _detach(self, request, *, eject=False):
        drives = list_drives(
            self.directory,
            remove_stale=False,
            identity_resolver=self.drive_resolver,
        )
        identity = self._departing_drive(request, drives)
        if eject:
            # Before the final sync, whose own failure would hide it.
            drive = next(
                (item for item in drives if item.identity == identity), None
            )
            if drive is None:
                raise RuntimeError(
                    f"cannot eject drive {identity}: it is not attached"
                )
            outcome = self.queue_sync({"ui": "none"}).result()
            if (
                outcome.get("pending")
                or outcome.get("missing")
                or outcome.get("action") == "unavailable"
            ):
                raise RuntimeError(
                    "eject refused: final sync is pending or endpoints are "
                    "unreachable"
                )
            import subprocess

            try:
                logged(subprocess.run)(
                    ["umount", "--", str(drive.mountpoint)],
                    check=True,
                    timeout=30,
                    capture_output=True,
                    text=True,
                )
            except subprocess.SubprocessError as exc:
                detail = (getattr(exc, "stderr", None) or "").strip()
                raise RuntimeError(
                    f"cannot unmount {drive.mountpoint}: {detail or exc}"
                ) from exc
        with self.guard:
            detach_drive(self.directory, identity)
            self.leases.release(f"drive:{identity}")
            if (self.unlaunched or {}).get("drive_id") == identity:
                self.unlaunched = None

    def _waits_for_key_file(self):
        """Whether only the key file of a key drive is waited for."""
        if drive_key.is_away(self.config.key_file):
            return True
        # It may have come since the synchronization ended.
        decisions = PendingStore(self.directory).load()["decisions"]
        return set(decisions) == {drive_key.DECISION}

    def _repeats_nothing(self, request):
        """Whether a repeated arrival's drive left or was logged out."""
        if "repeated" not in request:
            return False
        name = f"drive:{request['drive_id']}"
        with self.guard:
            held = self.leases.leases.get(name)
            if (
                held is not None
                # Not an equal one, of a later arrival.
                and held is request["repeated"]
                and name not in self.leaving
            ):
                return False
        info("the arrival is not repeated: the drive was released")
        return True

    def _key_file_returned(self, awaits_key):
        """Go on when the key file is there again without an arrival.

        boundvault publishes a repaired one and runs no program then.
        Returns an arrival to repeat, if its application did not start.
        """
        if not drive_key.comes_with_drive(
            self.config.key_file
        ) or drive_key.is_away(self.config.key_file):
            self.key_return_seen = False
            return None
        if not awaits_key and self.unlaunched is None:
            self.key_return_seen = False
            return None
        if (
            self.key_return_seen
            or self.stopping
            or self.inflight
            or self.queued_sync is not None
            or self.triggers.running
        ):
            return None  # done, or an arrival, say, is seeing to it
        # Once for each return: the poll repeats a run that fails.
        self.key_return_seen = True
        request, self.unlaunched = self.unlaunched, None
        if request is None:
            self.triggers.trigger(immediate=True)
        return request

    def _run(self, request, connection):
        if self.apps is None:
            raise RuntimeError("application manager is unavailable")
        name = request.get("app", self.config.launch["default_app"])
        if request["command"] == "run":
            with self.app_gate:
                existing = self.apps.activate_existing(
                    name,
                    request.get("args", []),
                    interactive=request.get("interactive", False),
                    environment=request.get("environment", {}),
                )
            if existing is not None:
                self.unlaunched = None
                self._refresh_apps(force=True)
                return {"action": "activated existing application"}
        # A bounded prestart cannot leave a terminal question using the
        # reply stream.
        mode = request.get("ui", "auto")
        future = self.queue_sync(
            {**request, "ui": "auto" if mode == "tty" else mode}, None
        )
        try:
            outcome = future.result(
                timeout=self.config.daemon["prestart_timeout"]
            )
        except concurrent.futures.TimeoutError:
            if self.config.hub.is_file():
                outcome = {"action": "pre-sync still running"}
                info(
                    "pre-sync timed out; launching existing hub while "
                    "synchronization continues"
                )
                # Warn late if it ends without the cloud.
                future.add_done_callback(self._late_cloud_warning)
            else:
                info(
                    "pre-sync timed out with no hub; waiting for "
                    "synchronization before launching"
                )
                outcome = future.result()
        except concurrent.futures.CancelledError:
            raise  # the daemon is stopping
        except ConfigError:
            raise  # a refusal, such as a hub on unencrypted storage
        except Exception as exc:
            if not self.config.hub.is_file():
                raise
            # As with a cloud out of reach: the hub is usable.
            error(f"pre-sync failed; launching the existing hub: {exc}")
            self._notify(
                "KeePassXC opens this machine's copy, which may be missing "
                f"changes made elsewhere: the synchronization failed: {exc}"
            )
            outcome = {"action": "pre-sync failed"}
        if (
            request["command"] == "up"
            and f"drive:{request.get('drive_id')}" in self._retired_drives()
        ):
            info(
                f"drive {request['drive_id']} is retired; no application "
                "is started for it"
            )
            return {**outcome, "action": "drive is retired"}
        if not self.config.hub.is_file():
            if request["command"] == "up" and self._waits_for_key_file():
                with self.guard:
                    if f"drive:{request.get('drive_id')}" in (
                        self.leases.leases
                    ):
                        self.unlaunched = dict(request)
            if drive_key.is_away(self.config.key_file):
                raise RuntimeError(
                    "no database copy yet: "
                    + drive_key.explain(self.config.key_file, self.directory)
                )
            if outcome.get("pending"):
                raise RuntimeError(
                    "no database copy yet: the synchronization waits for an "
                    "answer; run kp-sync resolve"
                )
            raise RuntimeError(
                "no database copy available; insert a pendrive or check "
                "the cloud"
            )
        if outcome.get("missing"):
            info(
                "starting application without all endpoints; hub may be "
                "outdated"
            )
        offline = self._offline_clouds(outcome)
        if offline:
            message = self._cloud_launch_message(offline)
            if self.config.launch["confirm_without_cloud"]:
                if (
                    self._desktop_ui().confirm(
                        message + " Launch the existing database?"
                    )
                    is False
                ):
                    return {**outcome, "action": "launch cancelled"}
            else:
                # Shown beside the application, never delaying it.
                threading.Thread(
                    target=self._warn_quietly,
                    args=(message,),
                    daemon=True,
                ).start()
        with self.app_gate:
            if self.stopping:
                # Its unit is ordered after the daemon's, so systemd
                # would hold the start until this daemon has stopped.
                raise RuntimeError("the daemon is stopping")
            self.apps.start(
                name,
                request.get("args", []),
                interactive=request.get("interactive", False),
                environment=request.get("environment", {}),
            )
        self.unlaunched = None
        self._refresh_apps(force=True)
        return outcome

    def _log_out(self, request, connection, identity):
        """End a drive's stay while it is still mounted.

        It gets the last changes before it is detached: those until
        now, in case the application takes long to close, and then
        what it saves while closing.
        """
        with self.guard:
            self.leaving.add(f"drive:{identity}")
            if (self.unlaunched or {}).get("drive_id") == identity:
                # With the key file back it is only synchronized.
                self.unlaunched = None
        if request["command"] == "detach" or not self._ends_session(request):
            outcome = self.queue_sync(request, connection).result()
            self._release_saved(request, identity, outcome)
            return outcome
        try:
            self.queue_sync(request, connection).result()
        except Exception as exc:
            error(f"sync before closing applications failed: {exc}")
        self._stop_applications()
        outcome = self.queue_sync(request, connection).result()
        self._release_saved(request, identity, outcome)
        return self._remove_safe_hub(outcome)

    def _release_saved(self, request, identity, outcome):
        """Detach a drive at a logout, unless it lacks changes.

        A sync that fails, or leaves this drive or a decision behind,
        leaves it attached for the next one: a poll, or the daemon's
        last. It is released at the latest when it is found gone, or
        with the daemon.
        """
        missing = outcome.get("missing") or ()
        if outcome.get("pending") or f"drive:{identity}" in missing:
            info(
                f"drive {identity} stays attached after the logout: its "
                "last synchronization is not complete"
            )
            return
        self._detach(request)

    def _ends_session(self, request):
        """Whether this departure closes the applications."""
        retired = self._retired_drives()
        own = f"drive:{request.get('drive_id')}"
        with self.guard:
            others = any(
                lease.kind == "drive"
                and name != own
                and name not in retired
                and name not in self.leaving
                for name, lease in self.leases.leases.items()
            )
        return (
            own not in retired
            and not others
            and self.config.launch["quit_on_last_drive"]
        )

    def _stop_applications(self):
        if self.apps is not None:
            with self.app_gate:
                self.apps.stop_started()
            self._refresh_apps(force=True)

    def _down(self, request, connection):
        if not self._ends_session(request):
            return self.queue_sync(request, connection).result()
        self._stop_applications()
        return self._remove_safe_hub(
            self.queue_sync(request, connection).result()
        )

    def _remove_safe_hub(self, outcome):
        """Remove a runtime hub nobody needs, once it is saved."""
        if self.config.hub_persistent:
            return outcome
        from kp_sync.daemon.rescue import hub_is_safe_to_remove

        with (
            file_lock(
                ensure_run_dir() / "keydisk.lock",
                self.config.sync["lock_timeout"],
            ),
            self.sync_gate,
            file_lock(
                self.directory / "lock",
                self.config.sync["lock_timeout"],
            ),
            self.guard,
        ):
            if any(ensure_run_dir().glob("keydisk-up-*.pending")):
                info(
                    "runtime copies retained while a drive attachment is "
                    "pending"
                )
                return outcome
            if (
                PendingStore(self.directory).load()["decisions"]
                or (self.directory / "write-race.json").exists()
            ):
                info("pending decisions retained with their runtime copies")
                return outcome
            expected_hub = file_hash(self.config.hub)
            if not hub_is_safe_to_remove(self.config, self.directory):
                info("unsynced hub retained: insert a pendrive to save it")
                outcome["rescue_needed"] = True
                return outcome
            if (
                self.leases.leases
                or self.queued_sync is not None
                or self.inflight
            ):
                # A paused sync released its slot and engine flock.
                info(
                    "hub retained while applications, clients or a paused "
                    "sync still need it"
                )
                return outcome
            if not self._remove_hub(expected_hub):
                outcome["rescue_needed"] = True
                return outcome
            self.last_written = None
            self._cleanup_runtime()
        return outcome

    def _remove_hub(self, expected):
        if expected is None:
            return not self.config.hub.exists()
        directory = ensure_private_directory(self.directory / "backups")
        displaced = (
            directory / f"hub-down-{time.time_ns()}-{uuid.uuid4().hex}.kdbx"
        )
        _rename_noreplace(self.config.hub, displaced)
        _fsync_directory(self.config.hub.parent)
        _fsync_directory(directory)
        if displaced.is_symlink() or file_hash(displaced) != expected:
            try:
                _rename_noreplace(displaced, self.config.hub)
                _fsync_directory(self.config.hub.parent)
            except EndpointChanged:
                PendingStore(self.directory).save(
                    "down-race",
                    "hub changed during down; both saves were preserved",
                    {"backup": displaced.name},
                )
            info("hub changed during down; runtime copies retained")
            return False
        displaced.unlink()
        _fsync_directory(directory)
        if self.config.hub.exists():
            info(
                "hub was recreated during down; new save and runtime copies "
                "retained"
            )
            return False
        return True

    def _cleanup_runtime(self):
        for name in (
            "state.json",
            "last-sync.json",
            "pending.json",
            "choices.json",
            HUB_VERSION_FILE,
        ):
            path = self.directory / name
            if path.is_symlink():
                raise RuntimeError(
                    f"refusing to clean a symbolic link: {path}"
                )
            path.unlink(missing_ok=True)
        for name in ("bases", "backups", "tmp"):
            directory = self.directory / name
            if not directory.exists():
                continue
            if directory.is_symlink():
                raise RuntimeError(
                    f"refusing to clean a symbolic link: {directory}"
                )
            for path in directory.iterdir():
                if path.is_file() and not path.is_symlink():
                    path.unlink()
            if not any(directory.iterdir()):
                directory.rmdir()
        self._stop_rclone_daemon()
        for handle in self.credentials:
            handle.discard()

    def _refresh_apps(self, *, force=False):
        if self.apps is None:
            return
        now = self.clock()
        if not force and now < self.next_app_scan:
            return
        self.next_app_scan = now + 2
        with self.app_gate:
            active = set(self.apps.refresh(force=force))
            self.app_discovery += 1
            discovery = self.app_discovery
        with self.guard:
            if discovery < self.app_discovery_applied:
                return
            self.app_discovery_applied = discovery
            previous = {
                name
                for name, lease in self.leases.leases.items()
                if lease.kind == "app"
            }
            for name in previous - active:
                self.leases.release(name)
            for name in active:
                self.leases.take(name, "app")
        if previous - active:
            self.queue_sync({"ui": "none"})

    def _session_records(self):
        def report(session_id, exc):
            if session_id not in self.reported_bad_sessions:
                self.reported_bad_sessions.add(session_id)
                error(f"ignoring session {session_id}: {exc}")

        return list(self.sessions.store.records(on_error=report))

    def _session_signature(self, record):
        """Hash the staged file; ``None`` without a regular one.

        The remote decides what is there: a link is not followed.
        """
        try:
            return _sha256_regular_file(
                self.sessions.store.staging_path(record.id)
                / self.config.db_name
            )
        except OSError:
            return None

    def _snapshot_sessions(self, outcome):
        for record in self._session_records():
            if (
                outcome.action in {"committed", "unchanged"}
                and record.identity in outcome.classifications
                and record.identity not in outcome.missing
            ):
                self.session_signatures[record.id] = outcome.current

    def _refresh_sessions(self, *, force=False):
        now = self.clock()
        if not force and now < self.next_session_scan:
            return
        self.next_session_scan = now + 2
        records = self._session_records()
        enabled = self.config.sessions["enabled"] or bool(records)
        if enabled and (force or now >= self.next_line_sweep):
            self.next_line_sweep = now + 60
            try:
                dropped = self.sessions.drop_stale_lines()
            except (OSError, RuntimeError) as exc:
                error(f"cannot clean up session keys: {exc}")
            else:
                if dropped:
                    info(
                        "dropped stale session key lines: "
                        f"{', '.join(dropped)}"
                    )
        with self.guard:
            names = {f"session-proc:{record.id}" for record in records}
            for name, lease in list(self.leases.leases.items()):
                if name.startswith("session-proc:") and name not in names:
                    self.leases.release(name)
            for name in names:
                self.leases.take(name, "session")
            current = {record.id for record in records}
            for session_id in set(self.session_signatures) - current:
                del self.session_signatures[session_id]
            for record in records:
                if not record.owner_alive() or self.sync_gate.locked():
                    continue
                signature = self._session_signature(record)
                previous = self.session_signatures.setdefault(
                    record.id, signature
                )
                if signature != previous:
                    self.session_signatures[record.id] = signature
                    self.triggers.trigger()
        for record in records:
            if record.owner_alive() or self.stopping:
                continue
            retry = self.closing_sessions.get(record.id)
            if retry is not None and (retry is True or now < retry):
                continue
            self.closing_sessions[record.id] = True
            self.requests.submit(log.carried(self._close_dead_session), record)
        for session_id in set(self.closing_sessions) - {
            record.id for record in records
        }:
            # Its worker may have just removed it.
            self.closing_sessions.pop(session_id, None)
        self._start_retirements(now)

    def _start_retirements(self, now):
        """Hand pending cleanup to a worker, unless one runs."""
        directory = self.sessions.store.retirement_directory
        if (
            self.retiring
            or self.stopping
            or now < self.next_retirement
            or not any(directory.glob("*.json"))
        ):
            return
        self.retiring = True

        def work():
            finished = False
            try:
                finished = self._process_session_retirements()
            finally:
                with self.guard:
                    self.next_retirement = (
                        0 if finished else self.clock() + self.RETIRE_RETRY
                    )
                    self.retiring = False

        self.requests.submit(log.carried(work))

    #: Seconds before unfinished cleanup is tried again.
    RETIRE_RETRY = 10

    def _process_session_retirements(self):
        """Finish cleanup after staged data was safely removed.

        Returns:
            Whether nothing is left to retry.
        """
        from kp_sync.state import HistoryState

        finished = True
        store = self.sessions.store
        try:
            pending = store.pending_retirements()
        except Exception as exc:
            error(f"cannot read session retirement progress: {exc}")
            return False
        for identity, owner_id, progress_path in pending:
            if owner_id == ACCESS_OWNER_ID:
                try:
                    with file_lock(
                        self.directory / ACCESS_LOCK_FILE,
                        self.config.sync["lock_timeout"],
                    ):
                        with file_lock(
                            self.directory / "lock",
                            self.config.sync["lock_timeout"],
                        ):
                            self._complete_access_cleanup(
                                identity,
                                _access_staging_directory(
                                    self.config, self.directory
                                ),
                            )
                except Exception as exc:
                    error(
                        f"access cleanup for {identity} is pending: "
                        f"{type(exc).__name__}: {exc}"
                    )
                    finished = False
                    continue
            else:
                try:
                    session_id = owner_id
                    if store.record_path(session_id).exists():
                        record = store.load(session_id)
                        if record.identity != identity:
                            raise RuntimeError(
                                "cleanup progress no longer matches session"
                            )
                    store.remove_files(session_id)
                except Exception as exc:
                    error(f"cleanup of {identity} is pending: {exc}")
                    finished = False
                    continue
            try:
                result = self._engine(None).retire_session(identity)
                state = HistoryState.load(self.directory / "state.json")
                if identity not in state.retirements:
                    raise RuntimeError(
                        "runtime history did not retain the retirement"
                    )
                progress_path.unlink()
                _fsync_directory(progress_path.parent)
            except Exception as exc:
                error(
                    f"retirement of {identity} is pending: "
                    f"{type(exc).__name__}: {exc}"
                )
                finished = False
                continue
            stores = result["shared_stores"]
            if result["publication_error"]:
                error(
                    f"{identity} retired in runtime history; shared "
                    f"publication failed: {result['publication_error']}"
                )
            elif not stores or all(
                value == "unavailable" for value in stores.values()
            ):
                info(
                    f"{identity} retired in runtime history; shared "
                    "publication is awaiting an available store"
                )
            else:
                info(
                    f"{identity} retired in runtime history; shared "
                    f"outcomes: {stores}"
                )
        return finished

    def _close_dead_session(self, record):
        retry_at = self.clock() + 60
        try:
            info(f"closing session {record.id} whose client is gone")
            self.sessions.revoke(record)
            outcome = self.queue_sync({"ui": "none"}).result()
            reason = unfinished_reason(self.sessions, record, outcome)
            if reason is None:
                self.sessions.discard(record)
                retry_at = None
            else:
                error(f"session {record.id} kept: {reason}; will retry")
        except Exception as exc:
            error(
                f"closing session {record.id} failed: "
                f"{type(exc).__name__}: {exc}"
            )
        finally:
            with self.guard:
                if retry_at is None:
                    self.closing_sessions.pop(record.id, None)
                else:
                    self.closing_sessions[record.id] = retry_at

    def tick(self):
        """Refresh daemon state and due work; report whether to exit.

        Returns:
            ``True`` when no leases or work remain past idle timeout.

        Notes:
            Polls applications, sessions, drives, pending state, and hub
            events. Queues sync when a trigger becomes ready.
        """
        self._tick_step("apps", self._refresh_apps)
        self._tick_step("sessions", self._refresh_sessions)
        if self.clock() >= self.next_drive_scan:

            def reconcile():
                with self.guard:
                    gone, arrived = self._reconcile_drives()
                for identity in sorted(gone):
                    self._depart(identity)
                return arrived

            succeeded, arrived = self._tick_step("drives", reconcile)
            if succeeded:
                self.next_drive_scan = self.clock() + (
                    self.config.daemon["poll_interval"] or 60
                )
                if arrived:
                    self.triggers.trigger(immediate=True)

        def watch_hub():
            with self.guard:
                saved, opened = self.watch.read()
                current_hub = file_hash(self.config.hub)
                if (
                    not self.sync_gate.locked()
                    and current_hub != self.last_written
                    and (
                        saved
                        or (
                            self.triggers.due is None
                            and current_hub != self.failed_hub
                        )
                    )
                ):
                    self.triggers.trigger()
                self.watch.read()
                if opened and not self.inflight and self.apps is not None:
                    with self.app_gate:
                        self.apps.hub_opened()

        self._tick_step("hub-watch", watch_hub)
        if self.rescue is not None:

            def answer_rescue():
                with self.guard:
                    self.rescue.poll()

            # A click must not wait for the next synchronization.
            self._tick_step("rescue", answer_rescue, circuit_breaker=False)
        self._tick_step("credentials", self._watch_credentials)
        pending = None

        def load_pending():
            try:
                return PendingStore(self.directory).load()["decisions"]
            except PendingError as exc:
                self.pending_error = str(exc)
                raise

        pending_ok, pending = self._tick_step(
            "pending",
            load_pending,
            circuit_breaker=False,
        )
        if pending_ok:
            self.pending_error = None
        # A corrupt pending file is user state: serve clients, but
        # never proceed with synchronization or overwrite that file.
        with self.guard:
            expired = self.leases.expire()
            display = bool(
                os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
            )
            if self.pending_error:
                self.leases.take("pending", "pending")
            elif pending and display:
                self.leases.take("pending", "pending")
            elif "pending" in self.leases.leases:
                self.leases.release("pending")
            self.triggers.leases_changed(bool(self.leases.leases))
            if expired:
                self.triggers.trigger(immediate=True)
            awaits_key = bool(pending) and set(pending) == {drive_key.DECISION}
            if awaits_key and not self.pending_error:
                # Nothing to answer: the drive's arrival goes on. Once.
                # Again only for another reason, as with a drive that is
                # in but does not open the file.
                reason = pending[drive_key.DECISION]["reason"]
                if display and reason not in self.key_wait_told:
                    self._notify(
                        f"KeePass changes wait for the key file: {reason}"
                    )
                    self.key_wait_told.add(reason)
            elif pending_ok and not pending:
                self.key_wait_told.clear()
            if (
                self.has_reachable_copy
                and not awaits_key
                and (pending and display or self.pending_error)
            ) and self.clock() - self.last_notification >= 3600:
                message = (
                    "Invalid pending decisions file; run kp-sync doctor "
                    "to inspect it"
                    if self.pending_error
                    else "Pending KeePass decisions; use kp-sync resolve"
                )
                self._notify(message)
                self.last_notification = self.clock()
            arrival = (
                self._key_file_returned(awaits_key) if pending_ok else None
            )
            if arrival is not None:
                lease = self.leases.leases.get(f"drive:{arrival['drive_id']}")
                arrival = {**arrival, "repeated": lease}
            ready = self.triggers.ready() and self.pending_error is None
            silent = self.triggers.start() if ready else False
        if arrival is not None:
            info("the key file is there: repeating the drive's arrival")
            self.accept(arrival)
        if self.inhibitor is not None:
            self._tick_step(
                "inhibitor",
                lambda: self._update_inhibitor(ready),
            )
        if ready:
            future = self.queue_sync({"ui": "none"} if silent else None)

            def finished(done):
                with self.guard:
                    self.triggers.finish()

            future.add_done_callback(finished)
        with self.guard:
            return (
                self.triggers.should_exit()
                and not self.retiring
                and self.inflight == 0
                and self.queued_sync is None
            )

    def _update_inhibitor(self, ready):
        pending = ready or self._work_pending()
        # The last lease may go before the sync that it leaves to do.
        self.inhibitor.update(bool(self.leases.leases) or pending, pending)

    def _work_pending(self):
        """Whether a sync is due or running, for the inhibitor.

        One that waits for the user does not count: nobody answers
        while the system goes to sleep.
        """
        with self.guard:
            asking = self.asking_runs
            return (
                self.triggers.due is not None
                or self.queued_sync is not None
                or self.inflight > asking
            )

    def _await_applications(self):
        """Give applications a moment to save when the session ends.

        kp-sync's own are ordered before the daemon and have stopped
        already; one started otherwise stops at the same time. When only
        the daemon stops (an upgrade), applications stay open: no wait.
        """
        if self.apps is None:
            return
        end = time.monotonic() + APPLICATION_WAIT

        def running():
            # Another thread may hold the gate while it asks systemd.
            if not self.app_gate.acquire(
                timeout=max(0, end - time.monotonic())
            ):
                return False
            try:
                return bool(self.apps.running_pids())
            finally:
                self.app_gate.release()

        try:
            if not running() or not self.apps.systemd.is_stopping():
                return
            while running():
                if time.monotonic() >= end:
                    info("an application is still open at the final sync")
                    return
                time.sleep(0.1)
        except Exception as exc:  # never at the cost of the final sync
            error(f"cannot wait for applications to close: {exc}")

    def close(self):
        """Run final shutdown sync and release daemon-owned resources.

        Notes:
            Attempts a bounded final synchronization, offers rescue when
            configured, and closes adapters and worker pools.
        """
        self.stopping = True
        # Whatever run waits for an answer then ends, or lets the final
        # sync go first. The rescue question below does not pass here.
        self.question_turn.end()
        deadline = self.clock() + 85
        self._await_applications()
        reserve = (
            min(
                self.config.daemon["rescue_wait"],
                60,
            )
            if self.rescue is not None
            and not self.config.hub_persistent
            and (
                os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
            )
            else 0
        )
        final = self.queue_sync({"ui": "none"})
        try:
            final.result(timeout=max(0, deadline - self.clock() - reserve))
        except concurrent.futures.TimeoutError:
            error(
                "final synchronization exceeded shutdown timeout; runtime "
                "copies retained"
            )
        except concurrent.futures.CancelledError as exc:
            error(
                f"final synchronization failed; runtime copies retained: {exc}"
            )
        except Exception as exc:
            error(
                f"final synchronization failed; runtime copies retained: {exc}"
            )
        finally:
            if self.rescue is not None:
                try:
                    self.rescue.stop(
                        timeout=min(
                            self.config.daemon["rescue_wait"],
                            max(0, deadline - self.clock()),
                        )
                    )
                except Exception as exc:
                    error(
                        "shutdown rescue failed; runtime copies retained: "
                        f"{exc}"
                    )
            if self.inhibitor is not None:
                self.inhibitor.close()
            if self.apps is not None:
                with self.app_gate:
                    self.apps.close()
            self._stop_rclone_daemon()
            if final.done():
                for handle in self.credentials:
                    handle.discard()
            self.watch.close()
            self.pool.shutdown(wait=False, cancel_futures=True)
            self.requests.shutdown(wait=False, cancel_futures=True)


class Server:
    """Serve bounded client connections over the profile Unix socket.

    Check peer IDs; bound slots; release leases on disconnect.
    """

    def __init__(self, config, *, controller=None, listener=None):
        """Create the socket service around a controller.

        Args:
            config: Loaded profile configuration.
            controller: Optional injected request controller.
            listener: Optional pre-bound or systemd-activated socket.
        """
        self.config = config
        self.controller = controller or Controller(config)
        self.directory = self.controller.directory
        self.path = self.directory / "control.sock"
        self.listener = listener
        self.own_socket = False
        self.stop_event = threading.Event()
        self.clients = set()
        self.clients_lock = threading.Lock()
        self.request_numbers = itertools.count(1)
        self.slots = threading.BoundedSemaphore(32)
        self.subscribers = 0

    #: At most this many event subscribers, so requests keep slots.
    MAX_SUBSCRIBERS = 4
    #: Seconds between a subscriber's checks for changes.
    EVENT_POLL = 0.5

    def _subscribe(self, connection, sock):
        """Stream state changes to one subscriber until it or we stop.

        The first events give the current state; later ones are sent
        when it changes. A subscriber sends nothing more: its closing
        (or anything it sends) ends the stream. It holds no lease, so
        it never keeps the daemon from exiting when idle.
        """
        with self.clients_lock:
            if self.subscribers >= self.MAX_SUBSCRIBERS:
                raise ProtocolError("too many event subscribers")
            self.subscribers += 1
        try:
            connection.send(
                {"type": "accepted", "result": {"action": "subscribed"}}
            )
            sent = {}
            while not self.stop_event.is_set():
                for kind, state in self.controller.event_state().items():
                    if sent.get(kind) != state:
                        connection.send(
                            {"type": "event", "event": kind, **state}
                        )
                        sent[kind] = state
                readable, _, _ = select.select([sock], [], [], self.EVENT_POLL)
                if readable:
                    if sock.recv(1, socket.MSG_PEEK):
                        raise ProtocolError("event subscribers send nothing")
                    return
        finally:
            with self.clients_lock:
                self.subscribers -= 1

    def listen(self):
        """Acquire the daemon lock and prepare the profile socket.

        Raises:
            RuntimeError: If a daemon runs or the socket is unsafe.
        """
        lock_fd = os.open(
            self.directory / "daemon.lock",
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW,
            0o600,
        )
        self.lock_fd = lock_fd
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(lock_fd)
            raise RuntimeError("a daemon is already running for this profile")
        # The previous daemon's: clients may ask this one.
        (self.directory / DAEMON_STOPPING).unlink(missing_ok=True)
        if self.listener is None and os.environ.get("LISTEN_PID") == str(
            os.getpid()
        ):
            if os.environ.get("LISTEN_FDS") != "1":
                raise RuntimeError("expected exactly one activation socket")
            self.listener = socket.socket(fileno=os.dup(3))
            if (
                self.listener.family != socket.AF_UNIX
                or self.listener.type != socket.SOCK_STREAM
                or Path(self.listener.getsockname()) != self.path
            ):
                raise RuntimeError("invalid activation socket")
        if self.listener is None:
            if os.path.lexists(self.path):
                metadata = self.path.lstat()
                if (
                    not stat.S_ISSOCK(metadata.st_mode)
                    or metadata.st_uid != os.getuid()
                ):
                    raise RuntimeError(
                        "refusing to remove an unsafe socket path"
                    )
                self.path.unlink()
            # Ready before it has its name: a client finding the path
            # must never see it before its mode (and refuse it) or
            # before it listens.
            # Shorter than "control.sock": a path that fits for the
            # socket also fits while it is staged (108-byte limit).
            staged = self.path.with_name(f".c-{secrets.token_hex(4)}")
            self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                self.listener.bind(str(staged))
                os.chmod(staged, 0o600)
                self.listener.listen(16)
                os.rename(staged, self.path)
            except BaseException:
                self.listener.close()
                self.listener = None
                with contextlib.suppress(FileNotFoundError):
                    staged.unlink()
                raise
            self.own_socket = True
        self.listener.settimeout(0.2)

    def serve(self, *, startup_sync=True):
        """Accept and dispatch client connections until daemon shutdown.

        Args:
            startup_sync: Queue a sync after app and session discovery.

        Notes:
            Owns the listener, threads, controller, and socket cleanup.
        """
        self.listen()
        self.controller._tick_step(
            "apps",
            lambda: self.controller._refresh_apps(force=True),
        )
        self.controller._tick_step(
            "sessions",
            lambda: self.controller._refresh_sessions(force=True),
        )
        if startup_sync:
            self.controller.queue_sync()
        try:
            while not self.stop_event.is_set():
                if self.controller.tick():
                    break
                try:
                    connection, _ = self.listener.accept()
                except socket.timeout:
                    continue
                if peer_uid(
                    connection
                ) != os.getuid() or not self.slots.acquire(blocking=False):
                    connection.close()
                    continue
                connection.settimeout(10)
                thread = threading.Thread(
                    target=self._client, args=(connection,), daemon=True
                )
                thread.start()
        finally:
            # Before the final sync, while the lock is still held: from
            # now on clients do not connect (a connection would start a
            # new daemon once this one exits).
            try:
                atomic_write(self.directory / DAEMON_STOPPING, b"")
            except OSError as exc:
                error(f"stopping marker not written: {exc}")
            self.listener.close()
            with self.clients_lock:
                for connection in self.clients:
                    try:
                        connection.shutdown(socket.SHUT_RDWR)
                    except OSError as exc:
                        info(
                            "client already closed during stop: "
                            f"{type(exc).__name__}"
                        )
            try:
                self.controller.close()
            finally:
                if self.own_socket:
                    self.path.unlink(missing_ok=True)
                os.close(self.lock_fd)

    def _client(self, sock):
        connection = Connection(sock)
        owner = str(id(connection))
        with self.clients_lock:
            self.clients.add(sock)
        traced = None
        token = None
        try:
            while not self.stop_event.is_set():
                request = validate_request(connection.receive())
                adopt_display(request.get("environment", {}))
                sock.settimeout(None)
                waiting = request.get("wait", True)
                if request.get("debug"):
                    # Debug this request only: its lines go to the
                    # journal tagged, and to a waiting client.
                    traced = log.RequestDebug(
                        next(self.request_numbers),
                        (
                            (
                                lambda line: connection.send(
                                    {"type": "log", "message": line}
                                )
                            )
                            if waiting
                            else None
                        ),
                    )
                    token = log.set_requests([traced])
                    debug(f"request {request['command']} (debugged)")
                if request["command"] == "subscribe":
                    # validate_request allows no other fields.
                    self._subscribe(connection, sock)
                    break
                if not waiting:
                    if request.get("ui") == "tty":
                        raise ProtocolError(
                            "terminal UI requires a waiting client"
                        )
                    self.controller.accept(request, owner)
                    connection.send(
                        {"type": "accepted", "result": {"action": "accepted"}}
                    )
                    break
                result = self.controller.handle(request, connection, owner)
                if traced is not None:
                    traced.close()
                connection.send({"type": "result", "result": result})
                if token is not None:
                    log.reset_requests(token)
                    traced = token = None
        except EOFError:
            pass
        except (
            OSError,
            RuntimeError,
            ValueError,
            concurrent.futures.CancelledError,
        ) as exc:
            # A relay retries BEGIN while the old cleanup runs.
            # It also logs the last refusal itself.
            retried = (CLEANUP_PENDING, COPIES_NOT_REACHED)
            report = (
                info if any(text in str(exc) for text in retried) else error
            )
            report(f"daemon request failed: {exc}")
            if traced is not None:
                traced.close()
            try:
                connection.send({"type": "error", "message": str(exc)})
            except OSError:
                pass
        except Exception as exc:
            # Unexpected failures reach the log and waiting client.
            error(
                f"daemon request failed unexpectedly: {type(exc).__name__}: "
                f"{exc}"
            )
            if traced is not None:
                traced.close()
            try:
                connection.send(
                    {
                        "type": "error",
                        "message": (
                            f"internal daemon error: {type(exc).__name__}"
                        ),
                    }
                )
            except OSError:
                pass
        finally:
            if traced is not None:
                traced.close()
            if token is not None:
                log.reset_requests(token)
            try:
                self.controller.disconnect(owner)
            except Exception as exc:
                error(f"releasing a client's leases failed: {exc}")
            finally:
                with self.clients_lock:
                    self.clients.discard(sock)
                connection.close()
                self.slots.release()


def _report_background_error(future):
    try:
        future.result()
    except concurrent.futures.CancelledError:
        info("background request cancelled during daemon stop")
    except Exception as exc:
        error(f"background request failed: {type(exc).__name__}: {exc}")


def run(config):
    """Run the production daemon and restore signal handlers on exit."""
    server = Server(config, controller=Controller.production(config))
    set_log_file(server.directory / "log")
    old = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        old[sig] = signal.signal(sig, lambda *_: server.stop_event.set())
    try:
        server.serve()
    finally:
        for sig, handler in old.items():
            signal.signal(sig, handler)
        set_log_file(None)
