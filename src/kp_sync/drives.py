# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Register, identify, and access attached runtime-discovered drives."""

import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from kp_sync.endpoints.base import (
    EndpointAbsent,
    EndpointChanged,
    EndpointFingerprint,
    EndpointUnavailable,
)
from kp_sync.endpoints.file import FileEndpoint
from kp_sync.paths import atomic_write, ensure_private_directory, run_dir
from kp_sync.log import logged


class DriveError(ValueError):
    """Raised when drive registration or identity validation fails."""

    pass


class DriveNotMounted(DriveError):
    """No mounted filesystem matches the requested mount point."""

    pass


class DriveUnidentified(DriveNotMounted):
    """Something is mounted there, without a serial number or UUID."""

    pass


class DriveInspectionError(DriveError):
    """Raised when the system cannot inspect block-device metadata."""

    pass


_IDENTITY = re.compile(r"[^:/\\\x00]+:[A-Za-z0-9-]+\Z")
_FS_UUID = re.compile(r"[A-Za-z0-9-]+\Z")
# udev's ID_SERIAL for a USB drive without a serial number:
# VENDOR_MODEL-HOST:LUN, the same for every stick of that model.
_NO_SERIAL = re.compile(r".+-[0-9]+:[0-9]+\Z")


def _encoded(character: str) -> bool:
    code = ord(character)
    return (
        character in ":/\\%"
        or code < 0x20
        or 0x7F <= code <= 0x9F
        or 0xDC80 <= code <= 0xDCFF  # a byte that is not UTF-8
    )


def drive_identity(serial: str, fs_uuid: str) -> str:
    """Return the ``SERIAL:FS_UUID`` identity of a raw serial and UUID.

    In the serial, ``:``, ``/``, ``\\``, ``%``, control characters and
    bytes that are not UTF-8 become ``%XX`` (each byte, uppercase hex),
    so the identity
    keeps its grammar; every other serial is unchanged. See "Serials
    kp-sync cannot write as they are" in the architecture chapter.

    Raises:
        DriveError: Without a serial, or with a filesystem UUID that is
            not letters, digits and ``-``.
    """
    serial = serial.strip() if isinstance(serial, str) else ""
    fs_uuid = fs_uuid.strip() if isinstance(fs_uuid, str) else ""
    if not serial:
        raise DriveError("the drive has no serial")
    if not _FS_UUID.fullmatch(fs_uuid):
        raise DriveError(
            f"filesystem UUID {fs_uuid!r} is not letters, digits and '-'"
        )
    encoded = "".join(
        (
            "".join(
                f"%{byte:02X}"
                for byte in character.encode("utf-8", "surrogateescape")
            )
            if _encoded(character)
            else character
        )
        for character in serial
    )
    return _validate_identity(f"{encoded}:{fs_uuid}")


def raw_drive_identity(raw: str) -> str:
    """Encode udevmon's ``{drive_serial}:{fs_uuid}``.

    It is split at its last ``:``, since a filesystem UUID never holds
    one. Only ``drive-sync`` receives raw identities.
    """
    serial, separator, fs_uuid = (raw or "").rpartition(":")
    if not separator:
        raise DriveError(f"not a SERIAL:FS_UUID drive identity: {raw!r}")
    return drive_identity(serial, fs_uuid)


def identity_hint(text: object) -> str:
    """Suggest the encoded form of a raw ``SERIAL:FS_UUID``, or ``""``.

    For messages that refuse an identity typed as udevmon shows it,
    such as ``_VENDOR_USB-0:0:UUID``.
    """
    if not isinstance(text, str):
        return ""
    raw = text.removeprefix("drive:")
    try:
        encoded = raw_drive_identity(raw)
    except DriveError:
        return ""
    if encoded == raw:
        return ""
    return f"; write ':', '/', '\\' and '%' in the serial as %XX: {encoded}"


def has_no_serial(serial: str) -> bool:
    """Whether a raw serial is udev's stand-in for a missing one."""
    return bool(_NO_SERIAL.fullmatch((serial or "").strip()))


def pending_attach_path(profile: str | None, identity: str) -> Path:
    """Return the shared runtime marker path for a pending attach."""
    token = hashlib.sha256(
        f"{profile or ''}\0{identity}".encode("utf-8")
    ).hexdigest()
    return run_dir() / f"keydisk-up-{token}.pending"


@dataclass(frozen=True)
class Drive:
    """Registered drive identity, mount point, and attach time.

    ``mode`` is what its arrival did, which its departure undoes:
    ``main`` (``up``) or ``secondary`` (``attach``).
    """

    identity: str
    mountpoint: Path
    attached_at: str
    mode: str = "secondary"


def identify_drive(
    mountpoint: str | os.PathLike[str],
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str:
    """Identify a mounted filesystem by serial and filesystem UUID.

    Args:
        mountpoint: Path of the mounted drive.
        runner: Injectable ``lsblk`` command runner.

    Raises:
        DriveInspectionError: If block-device metadata cannot be read.
        DriveNotMounted: If no matching mounted filesystem is found
            (``DriveUnidentified``: one is, but lsblk does not say
            which).
    """
    mount = Path(mountpoint).expanduser().resolve()
    try:
        result = logged(runner)(
            [
                "lsblk",
                "--json",
                "--tree",
                "--output",
                "SERIAL,UUID,MOUNTPOINTS",
            ],
            capture_output=True,
            # A byte that is not UTF-8, of any drive, is kept as it is.
            encoding="utf-8",
            errors="surrogateescape",
            check=True,
            timeout=10,
        )
        data = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        raise DriveInspectionError(
            f"cannot identify drive at {mount}: {exc}"
        ) from exc
    unidentified = False
    for device in _walk_devices(data):
        mountpoints = device.get("mountpoints") or []
        serial = device.get("serial")
        fs_uuid = device.get("uuid")
        if any(
            point and Path(point).resolve() == mount for point in mountpoints
        ):
            if not serial or not fs_uuid:
                unidentified = True
                continue
            try:
                return drive_identity(serial, fs_uuid)
            except DriveError as exc:
                raise DriveError(
                    f"cannot identify the drive at {mount}: {exc}"
                ) from exc
    raise (DriveUnidentified if unidentified else DriveNotMounted)(
        f"no filesystem identity found for mount point {mount}"
    )


def register_drive(
    run_directory: str | os.PathLike[str],
    mountpoint: str | os.PathLike[str],
    identity: str,
    *,
    attached_at: str | None = None,
    mode: str = "secondary",
) -> Drive:
    """Register a mounted drive in private profile runtime state."""
    mount = Path(mountpoint).expanduser().resolve()
    if not mount.is_dir():
        raise DriveError(
            f"drive mount point is not an accessible directory: {mount}"
        )
    identity = _validate_identity(identity)
    drive = Drive(
        identity=identity,
        mountpoint=mount,
        attached_at=attached_at or datetime.now(timezone.utc).isoformat(),
        mode=mode,
    )
    ensure_private_directory(run_directory)
    directory = ensure_private_directory(Path(run_directory) / "drives")
    atomic_write(directory / f"{identity}.json", _encode_drive(drive))
    return drive


def list_drives(
    run_directory: str | os.PathLike[str],
    *,
    remove_stale: bool = True,
    include_stale: bool = False,
    identity_resolver: Callable[
        [str | os.PathLike[str]], str
    ] = identify_drive,
) -> list[Drive]:
    """Read attached-drive records and optionally remove stale ones.

    ``include_stale`` returns every record without asking what is
    mounted. The resolver rejects a different drive at a recorded path.
    Drives
    attached or detached by another thread or process meanwhile are no
    error: a record that goes is left out, and only a record still as
    it was read is removed as stale.

    Raises:
        DriveError: If a record is invalid, or the system cannot say
            what is mounted (:class:`DriveInspectionError`).
    """
    directory = Path(run_directory) / "drives"
    if not os.path.lexists(directory):
        return []
    ensure_private_directory(directory)
    drives: list[Drive] = []
    removed = False
    for path in sorted(directory.glob("*.json")):
        try:
            text = path.read_text(encoding="utf-8")
            payload = json.loads(text)
            drive = Drive(
                identity=_validate_identity(payload["identity"]),
                mountpoint=Path(payload["mountpoint"]),
                attached_at=payload["attached_at"],
                # Records of earlier releases have none: only detach.
                mode="main" if payload.get("mode") == "main" else "secondary",
            )
        except FileNotFoundError:
            continue
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise DriveError(f"invalid drive record {path}: {exc}") from exc
        if include_stale or still_mounted(drive, identity_resolver):
            drives.append(drive)
        elif remove_stale:
            removed |= _remove_record(path, text)
    if removed:
        _fsync_directory(directory)
    return drives


def still_mounted(
    drive: Drive, identity_resolver=identify_drive, *, unidentified=False
) -> bool:
    """Whether ``drive`` is mounted where its record says.

    ``unidentified`` is the answer for a filesystem that lsblk lists
    there without its identity: it may be this drive, so a caller for
    which a wrong "gone" is costly passes ``True``.
    """
    if not os.path.isdir(drive.mountpoint):
        return False
    try:
        return identity_resolver(drive.mountpoint) == drive.identity
    except DriveInspectionError:
        raise
    except DriveUnidentified:
        return unidentified
    except DriveError:
        # Nothing mounted there, or a drive kp-sync cannot identify.
        return False


def _remove_record(path: Path, text: str) -> bool:
    """Remove a stale record unless it was written again meanwhile."""
    try:
        if path.read_text(encoding="utf-8") != text:
            return False
        path.unlink()
    except FileNotFoundError:
        return False
    return True


def detach_drive(
    run_directory: str | os.PathLike[str],
    identity: str,
) -> bool:
    """Remove a drive registration and report whether it existed."""
    identity = _validate_identity(identity)
    path = Path(run_directory) / "drives" / f"{identity}.json"
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    _fsync_directory(path.parent)
    return True


def _validate_identity(identity: str) -> str:
    if not isinstance(identity, str) or not _IDENTITY.fullmatch(identity):
        raise DriveError(
            f"invalid drive identity: {identity!r}{identity_hint(identity)}"
        )
    return identity


def _encode_drive(drive: Drive) -> str:
    return (
        json.dumps(
            {
                "identity": drive.identity,
                "mountpoint": str(drive.mountpoint),
                "attached_at": drive.attached_at,
                "mode": drive.mode,
            },
            sort_keys=True,
            indent=2,
        )
        + "\n"
    )


def _walk_devices(data, parent_serial=None):
    if not isinstance(data, dict):
        return
    for device in data.get("blockdevices", data.get("children", [])):
        if isinstance(device, dict):
            serial = device.get("serial") or parent_serial
            yield {**device, "serial": serial}
            yield from _walk_devices(device, serial)


class DriveEndpoint(FileEndpoint):
    """File endpoint that revalidates drive identity on each access."""

    removable = True

    def __init__(
        self,
        name: str,
        mountpoint: str | os.PathLike[str],
        database_name: str,
        drive_identity: str,
        *,
        identity_resolver: Callable[
            [str | os.PathLike[str]], str
        ] = identify_drive,
        **kwargs,
    ) -> None:
        self.mountpoint = Path(mountpoint)
        self.drive_identity = _validate_identity(drive_identity)
        self.identity_resolver = identity_resolver
        super().__init__(
            name,
            self.mountpoint / database_name,
            identity=f"drive:{self.drive_identity}",
            **kwargs,
        )
        self._validate_drive_path()

    def probe(self) -> EndpointFingerprint:
        """Fingerprint the database only while its drive is mounted.

        Raises:
            EndpointAbsent: If the verified drive has no database yet.
            EndpointUnavailable: If the drive is gone or unreadable.
        """
        self._check_mount()
        if not os.path.lexists(self.path):
            raise EndpointAbsent(
                f"{self.name}: no database on the drive yet: {self.path}"
            )
        return super().probe()

    def fetch(self, destination: str | os.PathLike[str]) -> None:
        """Fetch the database after confirming the drive identity."""
        self._check_mount()
        super().fetch(destination)

    def store(self, source: str | os.PathLike[str]) -> None:
        """Store the database after confirming the drive identity."""
        self._check_mount()
        super().store(source)

    def store_if_unchanged(
        self,
        source: str | os.PathLike[str],
        expected_sha256: str | None,
        *,
        before_replace: Callable[[], None] | None = None,
        atomic_exchange: bool = True,
    ) -> None:
        """Promote only if the expected database hash still matches.

        ``before_replace`` runs before replacement. The drive ID is also
        checked around the write.
        """
        self._check_mount()

        def check_live_mount() -> None:
            """Run the caller check and reject a changed mount."""
            if before_replace is not None:
                before_replace()
            try:
                self._check_mount()
            except EndpointUnavailable as exc:
                raise EndpointChanged(str(exc)) from exc

        super().store_if_unchanged(
            source,
            expected_sha256,
            before_replace=check_live_mount,
            atomic_exchange=atomic_exchange,
        )

    def _check_mount(self) -> None:
        try:
            identity = self.identity_resolver(self.mountpoint)
        except DriveError as exc:
            raise EndpointUnavailable(
                f"{self.name}: drive mount is no longer available: {exc}"
            ) from exc
        if identity != self.drive_identity:
            raise EndpointUnavailable(
                f"{self.name}: drive identity changed at {self.mountpoint}"
            )
        self._validate_drive_path()

    def _validate_drive_path(self) -> None:
        try:
            self.path.resolve().relative_to(self.mountpoint.resolve())
        except (OSError, ValueError) as exc:
            raise DriveError(
                f"database path escapes its drive mount: {self.path}"
            ) from exc


def _fsync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
