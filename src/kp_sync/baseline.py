# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Reconcile shared history and publish content-addressed bases."""

import hashlib
import os
import re
import stat
import tempfile
from pathlib import Path, PurePosixPath
from typing import Iterable

from kp_sync.drives import DriveEndpoint
from kp_sync.endpoints.base import EndpointUnavailable
from kp_sync.endpoints.file import FileEndpoint, sync_filesystem
from kp_sync.kdbx import KdbxError, inspect_kdbx
from kp_sync.log import detail, error, info
from kp_sync.paths import atomic_write, ensure_private_directory
from kp_sync.state import HistoryState, StateError, merge_states


class MissingBases(StateError):
    """Retained versions whose base exists nowhere reachable."""

    def __init__(self, missing) -> None:
        self.missing = tuple(sorted(missing))
        names = ", ".join(sha[:12] for sha in self.missing)
        super().__init__(
            "cannot publish history: no copy of the base of version(s) "
            f"{names} exists in the runtime cache, an available history "
            "store or a reachable database copy; run `kp-sync "
            "repair-history` to inspect"
        )


class BaselineChanged(RuntimeError):
    """Raised when shared history changes during synchronization."""

    pass


def _relative_path(value: str) -> str:
    path = PurePosixPath(value)
    if (
        not value
        or path.is_absolute()
        or ".." in path.parts
        or "\\" in value
        or ":" in value
        or "\x00" in value
        or str(path) == "."
    ):
        raise ValueError(f"unsafe baseline path: {value!r}")
    return str(path)


def _base_name(name: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{64}\.kdbx", name):
        raise StateError(f"invalid base file name: {name!r}")
    return name


class DriveStore:
    """Baseline store rooted under an attached drive directory."""

    def __init__(self, endpoint: DriveEndpoint, directory: str) -> None:
        self.endpoint = endpoint
        self.root = endpoint.mountpoint / _relative_path(directory)
        self.name = endpoint.identity
        self.cloud = False

    def _path(self, relative: str) -> Path:
        self.endpoint._check_mount()
        target = self.root / _relative_path(relative)
        # Reject symlinks, including links elsewhere on the drive.
        current = self.root
        if not self.root.resolve().is_relative_to(
            self.endpoint.mountpoint.resolve()
        ):
            raise StateError(f"baseline path escapes drive: {self.root}")
        ancestor = self.root
        while ancestor != self.endpoint.mountpoint:
            if ancestor.is_symlink():
                raise StateError(
                    f"baseline path is a symbolic link: {ancestor}"
                )
            ancestor = ancestor.parent
        for part in (".", *PurePosixPath(relative).parts):
            current = current if part == "." else current / part
            if current.is_symlink():
                raise StateError(
                    f"baseline path is a symbolic link: {current}"
                )
        return target

    def fetch(
        self, relative: str, destination: Path, *, max_age: float | None = None
    ) -> bool:
        """Copy an existing store file to ``destination`` if present."""
        path = self._path(relative)
        if not path.exists():
            return False
        FileEndpoint(self.name, path).fetch(destination)
        return True

    def put(self, relative: str, source: Path) -> None:
        """Store a file after rechecking the attached drive mount."""
        path = self._path(relative)
        # Do not write to a vanished mount or replacement drive.
        self.endpoint._check_mount()
        target = FileEndpoint(self.name, path)
        target.removable = True
        target._store(source, before_replace=self.endpoint._check_mount)

    def bases(self, *, cached: bool = False) -> list[str]:
        """List regular content-base filenames on this drive."""
        directory = self._path("bases")
        if not directory.exists():
            return []
        return [path.name for path in directory.iterdir() if path.is_file()]

    def delete_base(self, name: str) -> None:
        """Delete one named base from this store."""
        self.delete_bases((name,), Path())

    def put_bases(self, files: dict[str, Path], temporary: Path) -> None:
        """Store several bases one by one (local writes are cheap)."""
        for name, source in sorted(files.items()):
            self.put(f"bases/{name}", source)

    def fetch_bases(self, names, destination: Path) -> set[str]:
        """Copy the named bases that exist into ``destination``."""
        return {
            name
            for name in sorted(names)
            if self.fetch(f"bases/{name}", destination / name)
        }

    def delete_bases(self, names, temporary: Path) -> None:
        """Delete several named bases, durably when it returns."""
        for name in sorted(names):
            self._path(f"bases/{name}").unlink(missing_ok=True)
        if names:
            self._settle()

    def _settle(self) -> None:
        # FAT: see FileEndpoint.settle.
        sync_filesystem(self.endpoint.mountpoint)

    def base_sizes(self) -> dict[str, int]:
        """List regular, non-symlink bases and their sizes."""
        directory = self._path("bases")
        if not directory.exists():
            return {}
        return {
            path.name: path.stat().st_size
            for path in directory.iterdir()
            if not path.is_symlink() and path.is_file()
        }

    def remove(self) -> None:
        """Remove recognized bases and state from this store."""
        # Remove known files only; never recursively remove a mount.
        self.delete_bases(
            [
                name
                for name in self.bases()
                if re.fullmatch(r"[0-9a-f]{64}\.kdbx", name)
            ],
            Path(),
        )
        self._path("state.json").unlink(missing_ok=True)
        bases = self._path("bases")
        if bases.exists() and not any(bases.iterdir()):
            bases.rmdir()
        self.endpoint._check_mount()
        if self.root.exists() and not any(self.root.iterdir()):
            self.root.rmdir()
        self._settle()


class CloudStore:
    """Baseline store backed by one configured rclone endpoint."""

    def __init__(self, endpoint, directory: str) -> None:
        self.endpoint = endpoint
        self.directory = _relative_path(directory)
        self.name = endpoint.identity
        self.cloud = True
        self._state_cache: bytes | None = None
        # Cache state privately so future runs skip downloads after
        # checksum matches.
        self.cache_path: Path | None = None
        track = getattr(endpoint, "track_directory", None)
        if track is not None:
            track(self.directory)

    def _remote(self, relative: str) -> str:
        return self.endpoint.remote_path(
            f"{self.directory}/{_relative_path(relative)}"
        )

    def _cached_state(self) -> bytes | None:
        if self._state_cache is not None or self.cache_path is None:
            return self._state_cache
        try:
            descriptor = os.open(self.cache_path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return None
        with os.fdopen(descriptor, "rb") as source:
            metadata = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.getuid()
                or stat.S_IMODE(metadata.st_mode) & 0o077
            ):
                return None
            return source.read()

    def _remember_state(self, payload: bytes | None) -> None:
        self._state_cache = payload
        if self.cache_path is None:
            return
        if payload is None:
            self.cache_path.unlink(missing_ok=True)
        else:
            ensure_private_directory(self.cache_path.parent)
            atomic_write(self.cache_path, payload)

    def fetch(
        self, relative: str, destination: Path, *, max_age: float | None = None
    ) -> bool:
        """Download a file, reusing state only after checksum checks."""
        if relative != "state.json":
            # Bases are content-addressed and verified after download.
            return self.endpoint.download_file(
                self._remote(relative),
                destination,
                check_metadata=False,
            )
        found = self.endpoint.download_file(
            self._remote(relative),
            destination,
            cached=self._cached_state(),
            max_age=max_age,
        )
        if not found:
            self._check_root()
        self._remember_state(destination.read_bytes() if found else None)
        return found

    def _check_root(self) -> None:
        # An empty store must not be a missing remote root folder:
        # publishing there would create it (PLAN 16, "Save").
        check_root = getattr(self.endpoint, "check_root", None)
        if check_root is not None:
            check_root()

    def fetch_read_only(self, relative: str, destination: Path) -> bool:
        """Fetch state without changing the persistent history cache."""
        if relative != "state.json":
            return self.endpoint.download_file(
                self._remote(relative),
                destination,
                check_metadata=False,
            )
        found = self.endpoint.download_file(
            self._remote(relative),
            destination,
            cached=None,
            max_age=None,
        )
        if not found:
            self._check_root()
        return found

    def put(self, relative: str, source: Path) -> None:
        """Upload a file and refresh the private cache when needed."""
        self.endpoint.upload_file(source, self._remote(relative))
        if relative == "state.json":
            self._remember_state(Path(source).read_bytes())

    def bases(self, *, cached: bool = False) -> list[str]:
        """List remote base names, optionally using a recent listing."""
        return [
            item["Name"]
            for item in self.endpoint.list_files(
                self._remote("bases"), cached=cached
            )
            if not item.get("IsDir", False)
        ]

    def delete_base(self, name: str) -> None:
        """Delete one content-addressed base from the remote store."""
        self.endpoint.delete_file(self._remote(f"bases/{name}"))

    def put_bases(self, files: dict[str, Path], temporary: Path) -> None:
        """Upload several bases with one remote call when supported."""
        batch = getattr(self.endpoint, "upload_files", None)
        if batch is None:
            for name, source in sorted(files.items()):
                self.put(f"bases/{name}", source)
            return
        batch(
            {_base_name(name): source for name, source in files.items()},
            self._remote("bases"),
            temporary=temporary,
        )

    def fetch_bases(self, names, destination: Path) -> set[str]:
        """Download the named bases that exist with one remote call.

        The caller verifies every returned file before using it.
        """
        batch = getattr(self.endpoint, "download_files", None)
        names = [_base_name(name) for name in names]
        if batch is None:
            return {
                name
                for name in sorted(names)
                if self.fetch(f"bases/{name}", destination / name)
            }
        return batch(self._remote("bases"), names, destination)

    def delete_bases(self, names, temporary: Path) -> None:
        """Delete several bases with one remote call when supported."""
        batch = getattr(self.endpoint, "delete_files", None)
        names = [_base_name(name) for name in names]
        if batch is None:
            for name in sorted(names):
                self.delete_base(name)
            return
        batch(self._remote("bases"), names, temporary=temporary)

    def base_sizes(self) -> dict[str, int]:
        """List base sizes without downloading database contents."""
        result = {}
        for item in self.endpoint.list_files(
            self._remote("bases"), cached=True
        ):
            if item.get("IsDir", False):
                continue
            size = item.get("Size")
            if type(size) is not int or size < 0:
                raise StateError("baseline listing has no valid file size")
            result[item["Name"]] = size
        return result


Store = DriveStore | CloudStore


class BaselineManager:
    """Load, reconcile, verify, cache, and publish baseline history.

    Merge runtime state with available stores. Publish to the primary
    available cloud and attached writable drives for offline use.
    """

    # Stale cloud bases are deleted in batches. Each pass costs a state
    # re-check and one remote call; leftovers cost storage.
    PRUNE_BATCH = 8

    def __init__(
        self,
        runtime: Path,
        stores: Iterable[Store] = (),
        *,
        keep_days: int = 180,
    ) -> None:
        self.runtime = runtime
        self.prune_batch = self.PRUNE_BATCH
        self.stores = tuple(stores)
        for store in self.stores:
            if store.cloud and store.cache_path is None:
                key = hashlib.sha256(
                    f"{store.name}\0{store.directory}".encode()
                ).hexdigest()
                store.cache_path = (
                    runtime / "history-cache" / f"{key[:32]}.json"
                )
        self.snapshots: dict[str, dict | None] = {}
        self.states: dict[str, HistoryState] = {}
        self.available: list[Store] = []
        self.publication_outcomes: dict[str, str] = {}
        # Best-effort replicas the last save left with outdated history.
        self.replica_failures: dict[str, str] = {}
        # Retained versions whose base exists nowhere, found while their
        # store's history was already current (nothing to publish).
        self.lost_bases: set[str] = set()
        # The runtime history cache as it was before this load.
        self.cache = HistoryState()
        # Retention (``[baseline] keep_days``): two histories of one
        # database further apart than this may just have been pruned.
        self.keep_days = keep_days
        # Stores holding another database's history (PLAN 17), by name:
        # their root group UUID. Not read further, not published to.
        self.foreign: dict[str, str] = {}

    def _read(
        self,
        store: Store,
        temporary: Path,
        max_age: float | None = None,
        *,
        read_only: bool = False,
    ) -> HistoryState | None:
        with tempfile.TemporaryDirectory(
            prefix="baseline-", dir=temporary
        ) as name:
            path = Path(name) / "state.json"
            fetch_read_only = getattr(store, "fetch_read_only", None)
            found = (
                fetch_read_only("state.json", path)
                if read_only and fetch_read_only is not None
                else store.fetch("state.json", path, max_age=max_age)
            )
            if not found:
                return None
            return HistoryState.load(path)

    def withhold(self, store_name: str, reason: str) -> None:
        """Keep a loaded store out of this run's publication.

        Its state stays readable for this run; nothing is written to it.
        """
        self.available = [
            store for store in self.available if store.name != store_name
        ]
        self.publication_outcomes[store_name] = reason

    def load(
        self,
        temporary: Path,
        *,
        read_only: bool = False,
        report_foreign: bool = True,
    ) -> HistoryState:
        """Load and merge cached and available shared state.

        ``temporary`` is the private download directory. Unavailable
        stores are skipped; snapshots support checks. Without
        ``report_foreign``, another database's store is only recorded in
        ``foreign`` (``doctor`` reports it itself).
        """
        cache = HistoryState.load(self.runtime / "state.json")
        self.cache = cache
        self.available = []
        self.states = {}
        self.snapshots = {}
        self.publication_outcomes = {}
        self.replica_failures = {}
        self.lost_bases = set()
        self.foreign = {}
        loaded = []
        for store in self.stores:
            try:
                state = self._read(store, temporary, read_only=read_only)
            except EndpointUnavailable as exc:
                info(f"baseline {store.name} is unavailable: {exc}")
                self.publication_outcomes[store.name] = "unavailable"
                continue
            loaded.append((store, state))
        # This run's database: the cache's, else the first store's in
        # priority order (PLAN 17, "Database identity").
        identity = cache.database or next(
            (
                state.database
                for _, state in loaded
                if state is not None and state.database is not None
            ),
            None,
        )
        for store, state in loaded:
            if (
                identity is not None
                and state is not None
                and state.database is not None
                and state.database.root_uuid != identity.root_uuid
            ):
                if report_foreign:
                    error(
                        f"{store_location(store)} holds the history of "
                        "another database (root group "
                        f"{state.database.root_uuid}, not "
                        f"{identity.root_uuid}): wrong `remote` or "
                        "`[baseline] dir`? It is neither read nor "
                        "published to."
                    )
                self.foreign[store.name] = state.database.root_uuid
                self.publication_outcomes[store.name] = "another database"
                continue
            self.available.append(store)
            self.publication_outcomes[store.name] = "awaiting publication"
            self.snapshots[store.name] = (
                state.to_dict() if state is not None else None
            )
            self.states[store.name] = state or HistoryState()
        _refuse_split_histories(
            [("runtime cache", cache)]
            + [
                (store_location(store), self.states[store.name])
                for store in self.available
            ],
            keep_days=self.keep_days,
        )
        return merge_states([cache, *self.states.values()])

    def check(
        self,
        temporary: Path,
        *,
        max_age: float | None = None,
        read_only: bool = False,
        skip: frozenset[str] = frozenset(),
    ) -> None:
        """Fail if shared history changed.

        ``max_age`` permits reuse of a very recent listing. Stores named
        in ``skip`` (best-effort replicas that already failed) are not
        read.
        """
        for store in self.available:
            if store.name in skip:
                continue
            try:
                state = self._read(
                    store, temporary, max_age, read_only=read_only
                )
            except EndpointUnavailable as exc:
                raise BaselineChanged(
                    f"baseline {store.name} became unavailable"
                ) from exc
            if (
                state.to_dict() if state is not None else None
            ) != self.snapshots[store.name]:
                raise BaselineChanged(
                    f"baseline {store.name} changed during sync"
                )

    def ensure_base(
        self, sha: str, temporary: Path, sources=None
    ) -> Path | None:
        """Find a verified base in runtime cache, sources or stores.

        ``sources`` maps version hashes to local files believed to hold
        those bytes, such as database copies observed in this run;
        each is verified before use. Downloads are checked against the
        content-addressed SHA-256 and cached privately. Returns ``None``
        when no copy of the base is reachable.

        Raises:
            StateError: If the only copies found are damaged.
        """
        if not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise StateError("invalid baseline hash")
        cache = self.runtime / "bases" / f"{sha}.kdbx"
        if cache.is_symlink():
            raise StateError(f"cached base is a symbolic link: {cache}")
        if cache.exists():
            if inspect_kdbx(cache).sha256 != sha:
                raise StateError(f"cached base has the wrong hash: {cache}")
            return cache
        source = (sources or {}).get(sha)
        if source is not None:
            with tempfile.TemporaryDirectory(
                prefix="base-source-", dir=temporary
            ) as name:
                # Verify a private copy: the source may be a live file
                # that is saved again between a check and a copy.
                staged = Path(name) / f"{sha}.kdbx"
                try:
                    FileEndpoint("base-source", Path(source)).fetch(staged)
                    verified = inspect_kdbx(staged).sha256 == sha
                except (OSError, KdbxError, EndpointUnavailable):
                    verified = False
                if verified:
                    ensure_private_directory(cache.parent)
                    FileEndpoint("baseline-cache", cache).store(staged)
                    return cache
        damaged = None
        for store in self.available:
            with tempfile.TemporaryDirectory(
                prefix="base-", dir=temporary
            ) as name:
                downloaded = Path(name) / f"{sha}.kdbx"
                try:
                    found = store.fetch(f"bases/{sha}.kdbx", downloaded)
                except EndpointUnavailable as exc:
                    info(f"base {sha} unavailable from {store.name}: {exc}")
                    continue
                if not found:
                    continue
                problem = _damage(downloaded, sha, store)
                if problem is not None:
                    damaged = problem
                    # Another store may hold a good copy.
                    continue
                ensure_private_directory(cache.parent)
                FileEndpoint("baseline-cache", cache).store(downloaded)
                return cache
        if damaged is not None:
            raise StateError(damaged)
        return None

    def save(
        self, state: HistoryState, temporary: Path, *, sources=None
    ) -> None:
        """Publish required bases before state and prune stale data.

        Shared state is checked before publication. Without a reachable
        store, the runtime cache remains authoritative. The first store
        (the cloud, else the first drive) is required; later drive
        stores are best-effort replicas whose failures are logged and
        recorded as outcomes; those left with outdated history are
        listed in ``replica_failures``. ``BaselineChanged`` always
        propagates.

        Each store's missing retained bases are found from its actual
        listing and uploaded first, also to stores whose history is
        already current. ``sources`` are extra verified copies (see
        :meth:`ensure_base`). Publishing new history with a base that
        exists nowhere raises :class:`MissingBases`; for a current store
        the versions are reported in ``lost_bases`` instead.
        """
        cloud = [store for store in self.available if store.cloud]
        targets = cloud[:1] + [
            store for store in self.available if not store.cloud
        ]
        required = targets[0].name if targets else None
        self.replica_failures = {}
        self.lost_bases = set()
        if not targets:
            info(
                "no baseline store is available; history remains "
                "in runtime cache only"
            )
            return
        payload_dict = state.to_dict()
        for store in self.available:
            if self.snapshots[store.name] == payload_dict:
                self.publication_outcomes[store.name] = "already current"
        payload = temporary / "publish-state.json"
        state.save(payload)
        failed: set[str] = set()
        for store in targets:
            current = self.snapshots[store.name] == payload_dict
            published = False
            try:
                # Upload content-addressed bases before the check,
                # chosen from the store's files, not its recorded state.
                lost = self._restore_bases(store, state, temporary, sources)
                if lost:
                    if not current:
                        raise MissingBases(lost)
                    error(f"{store.name}: {MissingBases(lost)}")
                    self.lost_bases |= lost
                    self.publication_outcomes[store.name] = (
                        f"already current; {len(lost)} base(s) missing "
                        "everywhere"
                    )
                if current:
                    continue
                self.check(temporary, skip=frozenset(failed))
                # The check's listing identifies bases left to prune.
                stale = self._stale_bases(store, state, cached=True)
                store.put("state.json", payload)
                published = True
                self.snapshots[store.name] = state.to_dict()
                self.states[store.name] = state
                self.publication_outcomes[store.name] = "published"
                if stale and (
                    not store.cloud or len(stale) >= self.prune_batch
                ):
                    # Re-check deletion against a fresh listing.
                    self.check(temporary, skip=frozenset(failed))
                    _delete_bases(
                        store,
                        self._stale_bases(store, state, cached=True),
                        temporary,
                    )
            except BaselineChanged:
                self.publication_outcomes[store.name] = (
                    "published; pruning interrupted by a concurrent change"
                    if published
                    else "failed: shared history changed"
                )
                raise
            except Exception as exc:
                reason = f"{type(exc).__name__}: {exc}"
                self.publication_outcomes[store.name] = (
                    f"published; pruning failed: {reason}"
                    if published
                    else f"failed: {reason}"
                )
                if store.cloud or store.name == required:
                    raise
                # The required store already holds this state.
                failed.add(store.name)
                if not published:
                    self.replica_failures[store.name] = reason
                error(
                    f"history publication to {store.name} failed; "
                    f"continuing without it: {reason}"
                )

    def _restore_bases(
        self, store: Store, state: HistoryState, temporary: Path, sources
    ) -> set[str]:
        """Upload retained bases missing from ``store``.

        Returns the versions whose base exists nowhere reachable.

        A base counts as present only if the listing shows a file of the
        version's recorded size (when known).
        """
        present = store.base_sizes()
        lost = set()
        needed = [
            sha
            for sha, version in sorted(state.versions.items())
            if (size := present.get(f"{sha}.kdbx")) is None
            or (version.size and size != version.size)
        ]
        self.prefetch_bases(needed, temporary, sources, exclude=store)
        upload = {}
        for sha in needed:
            path = self.ensure_base(sha, temporary, sources)
            if path is None:
                lost.add(sha)
                continue
            upload[f"{sha}.kdbx"] = path
        if upload:
            # One call for all bases; they still precede the state.
            _put_bases(store, upload, temporary)
            detail(f"{store.name}: uploaded {len(upload)} missing base(s)")
        return lost

    def prefetch_bases(
        self, shas, temporary: Path, sources=None, *, exclude=None
    ) -> None:
        """Download missing bases into the runtime cache in batches.

        Only an optimization before :meth:`ensure_base`: versions in the
        runtime cache or ``sources`` are skipped, each store gets one
        call for the rest, every file is verified by SHA-256 before it
        is cached, and an unavailable store is skipped.
        """
        cache = self.runtime / "bases"
        remaining = [
            sha
            for sha in sorted(set(shas))
            if re.fullmatch(r"[0-9a-f]{64}", sha)
            and not (cache / f"{sha}.kdbx").exists()
            and not (cache / f"{sha}.kdbx").is_symlink()
            and sha not in (sources or {})
        ]
        for store in self.available:
            if len(remaining) < 2:
                # A single base gains nothing over ensure_base.
                return
            if store is exclude:
                continue
            with tempfile.TemporaryDirectory(
                prefix="bases-", dir=temporary
            ) as name:
                directory = Path(name) / "bases"
                directory.mkdir(mode=0o700)
                try:
                    found = _fetch_bases(
                        store, [f"{sha}.kdbx" for sha in remaining], directory
                    )
                except EndpointUnavailable as exc:
                    info(f"bases unavailable from {store.name}: {exc}")
                    continue
                for sha in list(remaining):
                    if f"{sha}.kdbx" not in found:
                        continue
                    downloaded = directory / f"{sha}.kdbx"
                    if _damage(downloaded, sha, store) is not None:
                        # Left to another store, or to ensure_base.
                        continue
                    ensure_private_directory(cache)
                    FileEndpoint(
                        "baseline-cache", cache / f"{sha}.kdbx"
                    ).store(downloaded)
                    remaining.remove(sha)

    @staticmethod
    def _stale_bases(
        store: Store, state: HistoryState, *, cached: bool
    ) -> list[str]:
        return [
            name
            for name in store.bases(cached=cached)
            if re.fullmatch(r"[0-9a-f]{64}\.kdbx", name)
            and name[:-5] not in state.versions
        ]


def _damage(downloaded: Path, sha: str, store) -> str | None:
    """Report a downloaded base that is not the version it names."""
    try:
        if inspect_kdbx(downloaded).sha256 == sha:
            return None
        problem = f"base {sha} failed hash verification from {store.name}"
    except (OSError, KdbxError):
        problem = f"invalid downloaded base {sha} from {store.name}"
    error(problem)
    return problem


def _put_bases(store: Store, files: dict[str, Path], temporary) -> None:
    batch = getattr(store, "put_bases", None)
    if batch is None:
        for name, source in sorted(files.items()):
            store.put(f"bases/{name}", source)
    else:
        batch(files, temporary)


def _fetch_bases(store: Store, names: list[str], destination) -> set[str]:
    batch = getattr(store, "fetch_bases", None)
    if batch is not None:
        return batch(names, destination)
    return {
        name
        for name in names
        if store.fetch(f"bases/{name}", destination / name)
    }


def _delete_bases(store: Store, names: list[str], temporary) -> None:
    if not names:
        return
    batch = getattr(store, "delete_bases", None)
    if batch is None:
        for name in names:
            store.delete_base(name)
    else:
        batch(names, temporary)


def store_location(store) -> str:
    """Where a history store keeps its history, for messages."""
    if getattr(store, "cloud", False):
        try:
            return str(store.endpoint.remote_path(store.directory))
        except (AttributeError, TypeError, ValueError):
            pass
    root = getattr(store, "root", None)
    return str(root) if root is not None else str(store.name)


def _refuse_split_histories(
    named: list[tuple[str, HistoryState]], *, keep_days: int
) -> None:
    """Stop when one database has two separate histories (PLAN 17).

    Two histories with the same root group UUID but no common version
    were started twice (for example a first version recorded in a
    mistyped folder). A copy record pins the version its copy held for
    ``keep_days`` after that copy's last sync, so a history whose newest
    version is less than ``keep_days`` older than the other history's
    newest one cannot have been pruned away from it. Only a history
    whose newest version is older than that (a pendrive left unused, for
    example) may just have been pruned; those are merged as before.
    """

    from kp_sync.history import _timestamp_key

    def newest(state: HistoryState) -> float:
        return max(
            _timestamp_key(version.time) for version in state.versions.values()
        )

    with_versions = [
        (name, state)
        for name, state in named
        if state.versions and state.database is not None
    ]
    for index, (left_name, left) in enumerate(with_versions):
        for right_name, right in with_versions[index + 1 :]:
            if left.database.root_uuid != right.database.root_uuid or (
                left.versions.keys() & right.versions.keys()
            ):
                continue
            left_last, right_last = newest(left), newest(right)
            gap = keep_days * 86400
            if left_last + gap < right_last or right_last + gap < left_last:
                continue
            raise StateError(
                f"{left_name} and {right_name} hold two separate histories "
                f"of one database (root group {left.database.root_uuid}): "
                "remove the wrong one (for example a folder named by "
                "mistake) before syncing again"
                + (
                    "; or another machine uses this machine's `host` "
                    "or /etc/machine-id (a cloned disk)"
                    if "runtime cache" in (left_name, right_name)
                    else ""
                )
            )


def check_drive_history(
    store: "DriveStore", *, quarantine: bool, stamp: str
) -> list[str]:
    """Find damaged bases on a drive store; optionally move them aside.

    A base is damaged when its SHA-256 differs from the name it is
    stored under. Publication heals only missing or wrongly sized bases,
    so a same-size damaged base would otherwise stay in place. With
    ``quarantine`` each damaged base is renamed (never deleted) into
    ``damaged/`` beside ``bases/`` as ``NAME.STAMP``; the next
    publication then replaces it from a verified copy. Returns the
    damaged base names.
    """
    directory = store._path("bases")
    if not directory.is_dir():
        return []
    damaged = []
    for path in sorted(directory.iterdir()):
        match = re.fullmatch(r"([0-9a-f]{64})\.kdbx", path.name)
        if match is None or path.is_symlink() or not path.is_file():
            continue
        digest = hashlib.sha256()
        with path.open("rb") as source:
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
        if digest.hexdigest() != match[1]:
            damaged.append(path.name)
    if damaged and quarantine:
        store.endpoint._check_mount()
        target = store._path("damaged")
        target.mkdir(exist_ok=True)
        for name in damaged:
            os.rename(directory / name, target / f"{name}.{stamp}")
        for folder in (directory, target):
            descriptor = os.open(folder, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
    return damaged


def stores_from_endpoints(
    endpoints, names: list[str], directory: str
) -> tuple[Store, ...]:
    """Build adapters for eligible configured baseline endpoints."""
    from kp_sync.endpoints.rclone import RcloneEndpoint

    _relative_path(directory)
    result = []
    for name in names:
        for endpoint in endpoints:
            if endpoint.name != name or endpoint.readonly:
                continue
            if isinstance(endpoint, RcloneEndpoint):
                result.append(CloudStore(endpoint, directory))
            elif isinstance(endpoint, DriveEndpoint):
                result.append(DriveStore(endpoint, directory))
    return tuple(result)
