# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Validate, merge, serialize, and persist version-history state."""

import json
import os
import stat
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from kp_sync.history import (
    CopyRecord,
    HistoryError,
    Version,
    _is_sha256,
    _timestamp_key,
    copy_record_order,
    prune_history,
    raise_generations,
    settle_superseded,
    validate_graph,
)
from kp_sync.paths import atomic_write

SCHEMA_VERSION = 2
# Written only while the state holds drive markers, so clients that
# predate them keep reading ordinary history; they reject schema 3.
DRIVE_MARKER_SCHEMA_VERSION = 3
# Written only while the state holds copy markers (PLAN 32; drive
# markers may be there too); clients that predate them reject schema 4.
COPY_MARKER_SCHEMA_VERSION = 4
DRIVE_DECOMMISSIONED = "decommissioned"
DRIVE_ENROLLED = "enrolled"


class StateError(ValueError):
    """Raised when persisted synchronization history is invalid."""

    pass


class NewerHistoryError(StateError):
    """The history was written by a newer kp-sync (a state schema this
    release does not know): upgrading this machine is the fix, not a
    repair (PLAN 41)."""

    def __init__(self, schema_version: int):
        self.schema_version = schema_version
        super().__init__(
            "the history was written by a newer kp-sync (state schema "
            f"{schema_version}; this release reads up to "
            f"{COPY_MARKER_SCHEMA_VERSION}): upgrade kp-sync on this machine"
        )


#: Runtime marker of the last run stopped by a newer history (PLAN 41):
#: the shared stores are read only by syncs, so ``status`` and the
#: rescue check learn of a newer cloud or drive history from it.
NEWER_HISTORY = "newer-history.json"


def record_newer_history(run_directory, error: NewerHistoryError) -> None:
    """Remember that a run met a history from a newer kp-sync."""
    atomic_write(
        Path(run_directory) / NEWER_HISTORY,
        json.dumps(
            {
                "schema_version": error.schema_version,
                "at": datetime.now(timezone.utc).isoformat(),
                "message": str(error),
            },
            sort_keys=True,
        )
        + "\n",
    )


def clear_newer_history(run_directory) -> None:
    """Forget it after a run that read every history it met."""
    try:
        (Path(run_directory) / NEWER_HISTORY).unlink()
    except FileNotFoundError:
        pass


def read_newer_history(run_directory) -> dict | None:
    """The last such run's ``schema_version``, ``at`` and ``message``,
    or ``None`` (also for a marker that is not this program's)."""
    path = Path(run_directory) / NEWER_HISTORY
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "r", encoding="utf-8") as source:
            metadata = os.fstat(source.fileno())
            if (
                not stat.S_ISREG(metadata.st_mode)
                or metadata.st_uid != os.getuid()
                or stat.S_IMODE(metadata.st_mode) & 0o077
            ):
                return None
            data = json.load(source)
    except (OSError, UnicodeError, ValueError):
        return None
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("schema_version"), int)
        or not isinstance(data.get("at"), str)
        or not isinstance(data.get("message"), str)
    ):
        return None
    return {key: data[key] for key in ("schema_version", "at", "message")}


@dataclass(frozen=True)
class RetirementRecord:
    """Terminal retirement metadata for a disposable session."""

    generation: int
    retired_at: str
    host: str

    def __post_init__(self) -> None:
        if (
            isinstance(self.generation, bool)
            or not isinstance(self.generation, int)
            or self.generation < 0
        ):
            raise StateError("retirement generation must not be negative")
        if not isinstance(self.host, str) or not self.host:
            raise StateError("retirement host must be a non-empty string")
        try:
            datetime.fromisoformat(self.retired_at.replace("Z", "+00:00"))
        except (AttributeError, ValueError) as exc:
            raise StateError("invalid retirement timestamp") from exc


@dataclass(frozen=True)
class DatabaseIdentity:
    """The database a history belongs to: its root group UUID.

    Random when an application creates a database and kept by every
    save, so kp-sync writes nothing into the database ("Database
    identity" in the history chapter).
    """

    root_uuid: str
    recorded_at: str
    host: str

    def __post_init__(self) -> None:
        if normalize_root_uuid(self.root_uuid) != self.root_uuid:
            raise StateError("database root UUID must be a canonical UUID")
        if not isinstance(self.host, str) or not self.host:
            raise StateError("database host must be a non-empty string")
        try:
            datetime.fromisoformat(self.recorded_at.replace("Z", "+00:00"))
        except (AttributeError, ValueError) as exc:
            raise StateError("invalid database record timestamp") from exc

    def order(self) -> tuple[str, str]:
        """The earliest record of one identity wins a merge."""
        return self.recorded_at, self.host


def normalize_root_uuid(value: object) -> str | None:
    """Return a UUID's canonical lowercase form, or ``None``."""
    if isinstance(value, uuid.UUID):
        return str(value)
    if not isinstance(value, str):
        return None
    try:
        return str(uuid.UUID(value))
    except ValueError:
        return None


def database_record(
    root_uuid: str, host: str, *, at: str | None = None
) -> DatabaseIdentity:
    """Build the record of a database identity learned now."""
    canonical = normalize_root_uuid(root_uuid)
    if canonical is None:
        raise StateError(f"invalid database root UUID: {root_uuid!r}")
    return DatabaseIdentity(
        canonical, at or datetime.now(timezone.utc).isoformat(), host
    )


def valid_drive_copy_identity(identity: object) -> bool:
    """Return whether ``identity`` is a ``drive:SERIAL:FS_UUID`` key."""
    if not isinstance(identity, str) or not identity.startswith("drive:"):
        return False
    serial, separator, fs_uuid = identity[len("drive:") :].partition(":")
    return bool(
        serial
        and separator
        and fs_uuid
        and not any(char in "/\\\x00" for char in serial)
        and all(char.isalnum() or char == "-" for char in fs_uuid)
        and not any(ord(char) < 32 for char in identity)
    )


@dataclass(frozen=True)
class DriveMarker:
    """Reversible decommissioning metadata for one key drive identity.

    ``decommissioned`` suppresses every copy record for the identity.
    ``enrolled`` (written by ``drive-setup``) lifts it; copy records
    from before the enrolment stay suppressed, so a stale store cannot
    bring back the pre-decommissioning record.
    """

    state: str
    generation: int
    at: str
    host: str
    name: str | None = None

    def __post_init__(self) -> None:
        if self.state not in {DRIVE_DECOMMISSIONED, DRIVE_ENROLLED}:
            raise StateError(f"invalid drive marker state: {self.state!r}")
        if (
            isinstance(self.generation, bool)
            or not isinstance(self.generation, int)
            or self.generation < 0
        ):
            raise StateError("drive marker generation must not be negative")
        if not isinstance(self.host, str) or not self.host:
            raise StateError("drive marker host must be a non-empty string")
        if self.name is not None and (
            not isinstance(self.name, str)
            or not self.name
            or any(ord(char) < 32 or ord(char) == 127 for char in self.name)
        ):
            raise StateError("invalid drive marker name")
        try:
            datetime.fromisoformat(self.at.replace("Z", "+00:00"))
        except (AttributeError, ValueError) as exc:
            raise StateError("invalid drive marker timestamp") from exc

    def order(self) -> tuple[int, str, str]:
        """Return the ordering that reconciles markers across stores."""
        return self.generation, self.at, self.host

    def suppresses(self, record: CopyRecord) -> bool:
        """Return whether this marker hides ``record``."""
        if self.state == DRIVE_DECOMMISSIONED:
            return True
        return record.generation <= self.generation


def valid_retirable_identity(identity: object) -> bool:
    """Return whether ``identity`` is a ``hub:`` or ``cloud:`` copy key,
    the kinds ``retire-copy`` removes (PLAN 32)."""
    return (
        isinstance(identity, str)
        and any(
            identity.startswith(prefix) and len(identity) > len(prefix)
            for prefix in ("hub:", "cloud:")
        )
        and not any(ord(char) < 32 or ord(char) == 127 for char in identity)
    )


@dataclass(frozen=True)
class CopyMarker:
    """A retired machine's hub or cloud copy (PLAN 32).

    Suppresses every record of the identity written up to its
    ``generation``; a later record (the machine or remote is still in
    use) is not suppressed, so it comes back by itself. Dropped
    ``keep_days`` after ``at``, when such records have expired anyway.
    """

    generation: int
    at: str
    host: str
    name: str | None = None

    def __post_init__(self) -> None:
        if (
            isinstance(self.generation, bool)
            or not isinstance(self.generation, int)
            or self.generation < 0
        ):
            raise StateError("copy marker generation must not be negative")
        if not isinstance(self.host, str) or not self.host:
            raise StateError("copy marker host must be a non-empty string")
        if self.name is not None and (
            not isinstance(self.name, str)
            or not self.name
            or any(ord(char) < 32 or ord(char) == 127 for char in self.name)
        ):
            raise StateError("invalid copy marker name")
        try:
            datetime.fromisoformat(self.at.replace("Z", "+00:00"))
        except (AttributeError, ValueError) as exc:
            raise StateError("invalid copy marker timestamp") from exc

    def order(self) -> tuple[int, str, str]:
        """Return the ordering that reconciles markers across stores."""
        return self.generation, self.at, self.host

    def suppresses(self, record: CopyRecord) -> bool:
        """Return whether this marker hides ``record``."""
        return record.generation <= self.generation


def _apply_copy_markers(
    copies: dict[str, CopyRecord], markers: dict[str, CopyMarker]
) -> dict[str, CopyRecord]:
    return {
        identity: record
        for identity, record in copies.items()
        if identity not in markers or not markers[identity].suppresses(record)
    }


def _apply_drive_markers(
    copies: dict[str, CopyRecord], markers: dict[str, DriveMarker]
) -> dict[str, CopyRecord]:
    return {
        identity: record
        for identity, record in copies.items()
        if identity not in markers or not markers[identity].suppresses(record)
    }


@dataclass
class HistoryState:
    """Version DAG, copy records, retirement markers, and generation."""

    generation: int = 0
    versions: dict[str, Version] = field(default_factory=dict)
    copies: dict[str, CopyRecord] = field(default_factory=dict)
    retirements: dict[str, RetirementRecord] = field(default_factory=dict)
    drive_markers: dict[str, DriveMarker] = field(default_factory=dict)
    database: DatabaseIdentity | None = None
    copy_markers: dict[str, CopyMarker] = field(default_factory=dict)
    #: Hashes of pruned ancestors, by the version that replaced them.
    superseded: dict[str, dict[str, int]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.superseded, dict) or any(
            not _is_sha256(target)
            or not isinstance(group, dict)
            or any(
                not _is_sha256(sha)
                or isinstance(generation, bool)
                or not isinstance(generation, int)
                or generation < 0
                for sha, generation in group.items()
            )
            for target, group in self.superseded.items()
        ):
            raise StateError("superseded versions must be hashes")
        if self.database is not None and not isinstance(
            self.database, DatabaseIdentity
        ):
            raise StateError("state database must be a database record")
        if isinstance(self.generation, bool) or not isinstance(
            self.generation, int
        ):
            raise StateError("state generation must be an integer")
        if self.generation < 0:
            raise StateError("state generation must not be negative")
        if any(
            not isinstance(identity, str)
            or not identity.startswith("session:")
            or len(identity) <= len("session:")
            or any(ord(char) < 32 for char in identity)
            or not isinstance(record, RetirementRecord)
            for identity, record in self.retirements.items()
        ):
            raise StateError("retirement identities must be session copies")
        if any(
            not valid_drive_copy_identity(identity)
            or not isinstance(marker, DriveMarker)
            for identity, marker in self.drive_markers.items()
        ):
            raise StateError("drive markers must name drive copies")
        if any(
            not valid_retirable_identity(identity)
            or not isinstance(marker, CopyMarker)
            for identity, marker in self.copy_markers.items()
        ):
            raise StateError("copy markers must name hub or cloud copies")
        self.copies = _apply_copy_markers(
            _apply_drive_markers(
                {
                    identity: record
                    for identity, record in self.copies.items()
                    if identity not in self.retirements
                },
                self.drive_markers,
            ),
            self.copy_markers,
        )
        try:
            validate_graph(self.versions)
            if any(
                record.version not in self.versions
                for record in self.copies.values()
            ):
                raise HistoryError("copy record references an unknown version")
        except HistoryError as exc:
            raise StateError(str(exc)) from exc

    @classmethod
    def from_dict(cls, payload: Any) -> "HistoryState":
        """Parse and validate a JSON-compatible state object.

        Raises:
            StateError: If the schema, records, or graph are invalid.
        """
        if not isinstance(payload, dict):
            raise StateError("state must be a JSON object")
        schema_version = payload.get("schema_version")
        if (
            isinstance(schema_version, bool)
            or not isinstance(schema_version, int)
            or schema_version
            not in {
                1,
                SCHEMA_VERSION,
                DRIVE_MARKER_SCHEMA_VERSION,
                COPY_MARKER_SCHEMA_VERSION,
            }
        ):
            # (bool is an int, but True is never above it.)
            if (
                isinstance(schema_version, int)
                and schema_version > COPY_MARKER_SCHEMA_VERSION
            ):
                raise NewerHistoryError(schema_version)
            raise StateError(
                f"unsupported state schema version: {schema_version!r}"
            )
        generation = payload.get("generation")
        raw_versions = payload.get("versions")
        raw_copies = payload.get("copies")
        raw_retirements = payload.get("retirements", {})
        raw_markers = payload.get("drive_markers", {})
        if not isinstance(raw_markers, dict):
            raise StateError("state drive markers must be an object")
        raw_copy_markers = payload.get("copy_markers", {})
        if not isinstance(raw_copy_markers, dict):
            raise StateError("state copy markers must be an object")
        raw_database = payload.get("database")
        database = None
        if raw_database is not None:
            if not isinstance(raw_database, dict):
                raise StateError("state database must be an object")
            try:
                database = DatabaseIdentity(
                    root_uuid=raw_database["root_uuid"],
                    recorded_at=raw_database["recorded_at"],
                    host=raw_database["host"],
                )
            except (KeyError, TypeError) as exc:
                raise StateError(f"invalid database record: {exc}") from exc
        if isinstance(generation, bool) or not isinstance(generation, int):
            raise StateError("state generation must be an integer")
        if (
            not isinstance(raw_versions, dict)
            or not isinstance(raw_copies, dict)
            or not isinstance(raw_retirements, dict)
        ):
            raise StateError(
                "state versions, copies, and retirements must be objects"
            )

        versions: dict[str, Version] = {}
        for sha, raw in raw_versions.items():
            if not isinstance(sha, str) or not isinstance(raw, dict):
                raise StateError(f"version {sha!r} must be an object")
            parents = raw.get("parents")
            if (
                not isinstance(parents, list)
                or any(not isinstance(parent, str) for parent in parents)
                or isinstance(raw.get("generation"), bool)
                or not isinstance(raw.get("generation"), int)
                or not isinstance(raw.get("host"), str)
                or not isinstance(raw.get("time"), str)
                or (
                    raw.get("content_hash") is not None
                    and not isinstance(raw.get("content_hash"), str)
                )
                or isinstance(raw.get("size", 0), bool)
                or not isinstance(raw.get("size", 0), int)
            ):
                raise StateError(f"invalid version {sha!r}: malformed fields")
            try:
                versions[sha] = Version(
                    sha=sha,
                    parents=tuple(parents),
                    generation=raw["generation"],
                    host=raw["host"],
                    time=raw["time"],
                    content_hash=raw.get("content_hash"),
                    size=raw.get("size", 0),
                )
            except (KeyError, TypeError, HistoryError) as exc:
                raise StateError(f"invalid version {sha!r}: {exc}") from exc

        copies: dict[str, CopyRecord] = {}
        for key, raw in raw_copies.items():
            if not isinstance(raw, dict):
                raise StateError(f"copy record {key!r} must be an object")
            if (
                isinstance(raw.get("generation"), bool)
                or not isinstance(raw.get("generation"), int)
                or not isinstance(raw.get("host"), str)
                or not isinstance(raw.get("synced_at"), str)
                or not isinstance(raw.get("version"), str)
                or (
                    raw.get("sha256") is not None
                    and not isinstance(raw.get("sha256"), str)
                )
                or not isinstance(raw.get("remote_hashes", {}), dict)
            ):
                raise StateError(
                    f"invalid copy record {key!r}: malformed fields"
                )
            try:
                record = CopyRecord(
                    version=raw["version"],
                    generation=raw["generation"],
                    synced_at=raw["synced_at"],
                    host=raw["host"],
                    sha256=raw.get("sha256"),
                    remote_hashes=raw.get("remote_hashes", {}),
                )
            except (KeyError, TypeError, HistoryError) as exc:
                raise StateError(
                    f"invalid copy record {key!r}: {exc}"
                ) from exc
            copies[key] = record
        retirements: dict[str, RetirementRecord] = {}
        for identity, raw in raw_retirements.items():
            if not isinstance(identity, str) or not isinstance(raw, dict):
                raise StateError(f"retirement {identity!r} must be an object")
            try:
                retirements[identity] = RetirementRecord(
                    generation=raw["generation"],
                    retired_at=raw["retired_at"],
                    host=raw["host"],
                )
            except (KeyError, TypeError, StateError) as exc:
                raise StateError(
                    f"invalid retirement {identity!r}: {exc}"
                ) from exc
        drive_markers: dict[str, DriveMarker] = {}
        for identity, raw in raw_markers.items():
            if not isinstance(identity, str) or not isinstance(raw, dict):
                raise StateError(
                    f"drive marker {identity!r} must be an object"
                )
            try:
                drive_markers[identity] = DriveMarker(
                    state=raw["state"],
                    generation=raw["generation"],
                    at=raw["at"],
                    host=raw["host"],
                    name=raw.get("name"),
                )
            except (KeyError, TypeError, StateError) as exc:
                raise StateError(
                    f"invalid drive marker {identity!r}: {exc}"
                ) from exc
        copy_markers: dict[str, CopyMarker] = {}
        for identity, raw in raw_copy_markers.items():
            if not isinstance(identity, str) or not isinstance(raw, dict):
                raise StateError(f"copy marker {identity!r} must be an object")
            try:
                copy_markers[identity] = CopyMarker(
                    generation=raw["generation"],
                    at=raw["at"],
                    host=raw["host"],
                    name=raw.get("name"),
                )
            except (KeyError, TypeError, StateError) as exc:
                raise StateError(
                    f"invalid copy marker {identity!r}: {exc}"
                ) from exc
        try:
            return cls(
                generation,
                versions,
                copies,
                retirements,
                drive_markers,
                database,
                copy_markers,
                payload.get("superseded", {}),
            )
        except (HistoryError, StateError) as exc:
            raise StateError(f"invalid state: {exc}") from exc

    @classmethod
    def load(cls, path: str | Path) -> "HistoryState":
        """Load a private state file or return an empty state."""
        state_path = Path(path)
        if not os.path.lexists(state_path):
            return cls()
        try:
            fd = os.open(
                state_path,
                os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            )
            with os.fdopen(fd, "r", encoding="utf-8") as state_file:
                metadata = os.fstat(state_file.fileno())
                if (
                    not stat.S_ISREG(metadata.st_mode)
                    or metadata.st_uid != os.getuid()
                ):
                    raise StateError(
                        f"state path is not a regular file: {state_path}"
                    )
                if stat.S_IMODE(metadata.st_mode) & 0o077:
                    raise StateError(
                        f"state file permissions are not private: {state_path}"
                    )
                payload = json.load(state_file)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise StateError(
                f"cannot read state file {state_path}: {exc}"
            ) from exc
        return cls.from_dict(payload)

    def to_dict(self) -> dict[str, Any]:
        """Return this state as deterministic JSON data."""
        payload = {
            "schema_version": (
                COPY_MARKER_SCHEMA_VERSION
                if self.copy_markers
                else (
                    DRIVE_MARKER_SCHEMA_VERSION
                    if self.drive_markers
                    else SCHEMA_VERSION
                )
            ),
            "generation": self.generation,
            "versions": {
                sha: {
                    "parents": list(version.parents),
                    "generation": version.generation,
                    "host": version.host,
                    "time": version.time,
                    "content_hash": version.content_hash,
                    "size": version.size,
                }
                for sha, version in sorted(self.versions.items())
            },
            "copies": {
                key: {
                    "version": record.version,
                    "generation": record.generation,
                    "synced_at": record.synced_at,
                    "host": record.host,
                    "sha256": record.sha256,
                    "remote_hashes": dict(record.remote_hashes),
                }
                for key, record in sorted(self.copies.items())
            },
            "retirements": {
                identity: {
                    "generation": record.generation,
                    "retired_at": record.retired_at,
                    "host": record.host,
                }
                for identity, record in sorted(self.retirements.items())
            },
        }
        if self.database is not None:
            # Releases before PLAN 17 ignore this key and drop it when
            # they publish; it is learned again (no schema change).
            payload["database"] = {
                "root_uuid": self.database.root_uuid,
                "recorded_at": self.database.recorded_at,
                "host": self.database.host,
            }
        if self.superseded:
            # Ignored and dropped by releases that do not know it, like
            # the database; an old file then needs the password check.
            payload["superseded"] = {
                target: dict(sorted(group.items()))
                for target, group in sorted(self.superseded.items())
            }
        if self.drive_markers:
            payload["drive_markers"] = {
                identity: {
                    "state": marker.state,
                    "generation": marker.generation,
                    "at": marker.at,
                    "host": marker.host,
                    **({"name": marker.name} if marker.name else {}),
                }
                for identity, marker in sorted(self.drive_markers.items())
            }
        if self.copy_markers:
            payload["copy_markers"] = {
                identity: {
                    "generation": marker.generation,
                    "at": marker.at,
                    "host": marker.host,
                    **({"name": marker.name} if marker.name else {}),
                }
                for identity, marker in sorted(self.copy_markers.items())
            }
        return payload

    def decommissioned(self) -> set[str]:
        """Return the drive copy identities currently decommissioned."""
        return {
            identity
            for identity, marker in self.drive_markers.items()
            if marker.state == DRIVE_DECOMMISSIONED
        }

    def save(self, path: str | Path) -> None:
        """Persist state atomically with private file permissions."""
        payload = json.dumps(self.to_dict(), sort_keys=True, indent=2) + "\n"
        atomic_write(path, payload)

    def commit(
        self,
        sha: str,
        parents: Iterable[str],
        host: str,
        copy_keys: Iterable[str],
        *,
        size: int,
        content_hash: str | None = None,
        synced_at: str | None = None,
    ) -> Version:
        """Record a committed version and update synchronized copies.

        Existing identifiers must have the same parents. The generation
        counter advances once for the grouped copy update.
        """
        timestamp = synced_at or datetime.now(timezone.utc).isoformat()
        keys = tuple(copy_keys)
        self._refuse_retired(keys)
        version = self.versions.get(sha)
        parent_tuple = tuple(sorted(set(parents)))
        if version is None:
            version = Version.create(
                sha,
                parent_tuple,
                host,
                time=timestamp,
                content_hash=content_hash,
                size=size,
                versions=self.versions,
            )
            self.versions[sha] = version
        elif set(version.parents) != set(parent_tuple):
            raise StateError(
                f"version {sha} already exists with different parents"
            )

        self.generation += 1
        for key in keys:
            self.copies[key] = CopyRecord(
                version=sha,
                generation=self.generation,
                synced_at=timestamp,
                host=host,
                sha256=sha,
            )
        return version

    def record_copies(
        self,
        sha: str,
        copy_keys: Iterable[str],
        host: str,
        *,
        synced_at: str | None = None,
    ) -> None:
        """Refresh copy records without creating a version."""
        if sha not in self.versions:
            raise StateError(f"cannot record copies for unknown version {sha}")
        keys = tuple(copy_keys)
        self._refuse_retired(keys)
        timestamp = synced_at or datetime.now(timezone.utc).isoformat()
        self.generation += 1
        for key in keys:
            self.copies[key] = CopyRecord(
                version=sha,
                generation=self.generation,
                synced_at=timestamp,
                host=host,
                sha256=sha,
            )

    def _refuse_retired(self, keys: tuple[str, ...]) -> None:
        retired = set(keys) & self.retirements.keys()
        if retired:
            raise StateError(
                "cannot record retired session identity: "
                + ", ".join(sorted(retired))
            )
        decommissioned = set(keys) & self.decommissioned()
        if decommissioned:
            raise StateError(
                "cannot record decommissioned drive identity: "
                + ", ".join(sorted(decommissioned))
            )

    def mark_drive(
        self,
        identity: str,
        state: str,
        host: str,
        *,
        name: str | None = None,
        at: str | None = None,
    ) -> bool:
        """Decommission or re-enrol a drive; return whether it changed.

        Decommissioning drops the drive's copy record at once. An
        enrolment is recorded only over a decommissioning marker.
        """
        if not valid_drive_copy_identity(identity):
            raise StateError(f"invalid drive copy identity: {identity!r}")
        current = self.drive_markers.get(identity)
        if state == DRIVE_ENROLLED and (
            current is None or current.state != DRIVE_DECOMMISSIONED
        ):
            return False
        if state == DRIVE_DECOMMISSIONED and (
            current is not None and current.state == DRIVE_DECOMMISSIONED
        ):
            self.copies.pop(identity, None)
            return False
        marker = DriveMarker(
            state=state,
            generation=self.generation + 1,
            at=at or datetime.now(timezone.utc).isoformat(),
            host=host,
            name=name,
        )
        self.generation += 1
        self.drive_markers[identity] = marker
        self.copies = _apply_drive_markers(self.copies, self.drive_markers)
        return True

    def retire_copy(
        self,
        identity: str,
        host: str,
        *,
        name: str | None = None,
        at: str | None = None,
    ) -> bool:
        """Retire a machine's hub or a cloud copy (PLAN 32): its record
        leaves the history now; return whether one was removed."""
        if not valid_retirable_identity(identity):
            raise StateError(
                f"only a hub or cloud copy can be retired: {identity!r}"
            )
        if identity not in self.copies:
            return False
        self.generation += 1
        self.copy_markers[identity] = CopyMarker(
            generation=self.generation,
            at=at or datetime.now(timezone.utc).isoformat(),
            host=host,
            name=name,
        )
        self.copies = _apply_copy_markers(self.copies, self.copy_markers)
        return True

    def retire(
        self,
        identity: str,
        host: str,
        *,
        retired_at: str | None = None,
    ) -> bool:
        """Retire a disposable session; return whether it was new."""
        if (
            not isinstance(identity, str)
            or not identity.startswith("session:")
            or len(identity) <= len("session:")
            or any(ord(char) < 32 for char in identity)
        ):
            raise StateError("only a session copy identity can be retired")
        if identity in self.retirements:
            self.copies.pop(identity, None)
            return False
        record = RetirementRecord(
            generation=self.generation + 1,
            retired_at=retired_at or datetime.now(timezone.utc).isoformat(),
            host=host,
        )
        self.generation += 1
        self.copies.pop(identity, None)
        self.retirements[identity] = record
        return True

    def prune(
        self, *, now: datetime | None = None, keep_days: int = 180
    ) -> None:
        """Prune expired copy records and contract unused history.

        Copy markers older than ``keep_days`` go too: every record they
        could hide is at least as old, so it has expired by itself.
        """
        before = self.versions
        self.versions, self.copies = prune_history(
            self.versions,
            self.copies,
            now=now,
            keep_days=keep_days,
        )
        self.superseded = settle_superseded(
            self.superseded, self.versions, before
        )
        moment = now or datetime.now(timezone.utc)
        cutoff = moment.timestamp() - keep_days * 86400
        self.copy_markers = {
            identity: marker
            for identity, marker in self.copy_markers.items()
            if _timestamp_key(marker.at) >= cutoff
        }


def load_and_merge(paths: Iterable[str | Path]) -> HistoryState:
    """Load state files and merge their records deterministically."""
    states = [HistoryState.load(path) for path in paths]
    return merge_states(states)


def merge_states(states: Iterable[HistoryState]) -> HistoryState:
    """Merge version DAGs and choose the newest record for each copy.

    Versions and compatible metadata are merged. Conflicts or invalid
    history raise ``StateError``.
    """
    generation = 0
    versions: dict[str, Version] = {}
    copies: dict[str, CopyRecord] = {}
    retirements: dict[str, RetirementRecord] = {}
    drive_markers: dict[str, DriveMarker] = {}
    copy_markers: dict[str, CopyMarker] = {}
    superseded: dict[str, dict[str, int]] = {}
    database: DatabaseIdentity | None = None
    for state in states:
        for target, group in state.superseded.items():
            merged = superseded.setdefault(target, {})
            for sha, number in group.items():
                merged[sha] = max(number, merged.get(sha, 0))
        generation = max(generation, state.generation)
        if state.database is not None:
            if database is None or (
                database.root_uuid == state.database.root_uuid
                and state.database.order() < database.order()
            ):
                database = state.database
            elif database.root_uuid != state.database.root_uuid:
                # Callers keep another database's history out first.
                raise StateError(
                    "histories of different databases cannot be merged "
                    f"({database.root_uuid}, {state.database.root_uuid})"
                )
        for sha, version in state.versions.items():
            current = versions.get(sha)
            if current is None:
                versions[sha] = version
                continue
            # The ID is the file SHA-256. Keep the earliest metadata and
            # union parents when hosts commit identical bytes; the
            # generations are raised above the union's parents below.
            if (
                current.size and version.size and current.size != version.size
            ) or (
                current.content_hash
                and version.content_hash
                and current.content_hash != version.content_hash
            ):
                raise StateError(
                    f"conflicting immutable metadata for version {sha}"
                )
            first = min(
                current,
                version,
                key=lambda item: (item.generation, item.time, item.host),
            )
            versions[sha] = Version(
                sha=sha,
                parents=tuple(
                    sorted(set(current.parents) | set(version.parents))
                ),
                generation=first.generation,
                host=first.host,
                time=first.time,
                content_hash=current.content_hash or version.content_hash,
                size=current.size or version.size,
            )
        for key, record in state.copies.items():
            current = copies.get(key)
            if current is None or copy_record_order(
                record
            ) > copy_record_order(current):
                copies[key] = record
            elif (
                copy_record_order(record) == copy_record_order(current)
                and record != current
            ):
                raise StateError(
                    "conflicting copy records with identical tie-break "
                    f"for {key}"
                )
        for identity, record in state.retirements.items():
            current = retirements.get(identity)
            if current is None or (
                record.generation,
                record.retired_at,
                record.host,
            ) > (
                current.generation,
                current.retired_at,
                current.host,
            ):
                retirements[identity] = record
        for identity, marker in state.drive_markers.items():
            current_marker = drive_markers.get(identity)
            if (
                current_marker is None
                or marker.order() > current_marker.order()
            ):
                drive_markers[identity] = marker
        for identity, marker in state.copy_markers.items():
            current_copy_marker = copy_markers.get(identity)
            if (
                current_copy_marker is None
                or marker.order() > current_copy_marker.order()
            ):
                copy_markers[identity] = marker

    for identity in retirements:
        copies.pop(identity, None)
    copies = _apply_copy_markers(
        _apply_drive_markers(copies, drive_markers), copy_markers
    )

    try:
        versions = raise_generations(versions)
        validate_graph(versions)
        if any(record.version not in versions for record in copies.values()):
            raise HistoryError("copy record references an unknown version")
    except HistoryError as exc:
        raise StateError(f"merged state is invalid: {exc}") from exc
    return HistoryState(
        generation,
        versions,
        copies,
        retirements,
        drive_markers,
        database,
        copy_markers,
        settle_superseded(superseded, versions),
    )
