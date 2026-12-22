# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Inspect KDBX structure and cleartext integrity metadata."""

import hashlib
import os
import struct
from dataclasses import dataclass
from pathlib import Path

SIGNATURE_1 = bytes.fromhex("03d9a29a")
SIGNATURE_2 = bytes.fromhex("67fb4bb5")


class KdbxError(ValueError):
    """Raised for invalid or unsupported KDBX structure."""

    pass


@dataclass(frozen=True)
class KdbxInfo:
    """Structural metadata returned by :func:`inspect_kdbx`."""

    major: int
    minor: int
    size: int
    sha256: str
    header_sha256: str | None
    block_count: int | None


def inspect_kdbx(path: str | os.PathLike[str]) -> KdbxInfo:
    """Verify signatures, header hashes, and the KDBX 4 block chain.

    This does not decrypt the database or verify credentials. Raises
    ``KdbxError`` for malformed content.
    """
    file_path = Path(path)
    with file_path.open("rb") as source:
        size = os.fstat(source.fileno()).st_size
        signature = source.read(12)
        if (
            len(signature) < 12
            or signature[:4] != SIGNATURE_1
            or signature[4:8] != SIGNATURE_2
        ):
            raise KdbxError("invalid KDBX signature")
        minor, major = struct.unpack("<HH", signature[8:12])
        if major not in {3, 4}:
            raise KdbxError(f"unsupported KDBX major version: {major}")

        digest = hashlib.sha256()
        source.seek(0)
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)

        if major == 3:
            return KdbxInfo(major, minor, size, digest.hexdigest(), None, None)

        position = 12
        source.seek(position)
        while True:
            field_header = source.read(5)
            if len(field_header) != 5:
                raise KdbxError("truncated KDBX 4 header field")
            field_id = field_header[0]
            length = struct.unpack_from("<I", field_header, 1)[0]
            position += 5
            if length > size - position:
                raise KdbxError("truncated KDBX 4 header value")
            source.seek(length, os.SEEK_CUR)
            position += length
            if field_id == 0:
                break

        if position + 64 > size:
            raise KdbxError("truncated KDBX 4 header hashes")
        source.seek(0)
        header_digest = hashlib.sha256()
        remaining = position
        while remaining:
            chunk = source.read(min(1024 * 1024, remaining))
            if not chunk:
                raise KdbxError("truncated KDBX 4 header")
            header_digest.update(chunk)
            remaining -= len(chunk)
        calculated_header_hash = header_digest.digest()
        stored_header_hash = source.read(32)
        if calculated_header_hash != stored_header_hash:
            raise KdbxError("KDBX 4 header SHA-256 mismatch")
        source.seek(position + 64)
        position += 64

        blocks = 0
        while True:
            block_header = source.read(36)
            if len(block_header) != 36:
                raise KdbxError(
                    f"truncated KDBX 4 block header after {blocks} blocks"
                )
            block_size = struct.unpack_from("<I", block_header, 32)[0]
            position += 36
            if block_size > size - position:
                raise KdbxError(f"truncated KDBX 4 block {blocks}")
            source.seek(block_size, os.SEEK_CUR)
            position += block_size
            blocks += 1
            if block_size == 0:
                break
        if position != size:
            raise KdbxError("unexpected data after the final KDBX 4 block")

    return KdbxInfo(
        major,
        minor,
        size,
        digest.hexdigest(),
        calculated_header_hash.hex(),
        blocks,
    )


def encryption_settings(path: str | os.PathLike[str]) -> tuple:
    """Return the format, cipher and key derivation of a KDBX file.

    Read from the clear-text header, without the per-save seeds, so two
    saves of one database compare equal unless a setting changed.
    """
    with Path(path).open("rb") as source:
        signature = source.read(12)
        if signature[:8] != SIGNATURE_1 + SIGNATURE_2 or len(signature) < 12:
            raise KdbxError("invalid KDBX signature")
        major = struct.unpack_from("<H", signature, 10)[0]
        if major not in {3, 4}:
            raise KdbxError(f"unsupported KDBX major version: {major}")
        layout = "<BI" if major == 4 else "<BH"
        fields = {}
        while True:
            header = source.read(struct.calcsize(layout))
            if len(header) != struct.calcsize(layout):
                raise KdbxError("truncated KDBX header field")
            field_id, length = struct.unpack(layout, header)
            value = source.read(length)
            if len(value) != length:
                raise KdbxError("truncated KDBX header value")
            if field_id == 0:
                break
            fields[field_id] = value
    if major == 3:
        # Cipher and AES-KDF rounds.
        return major, fields.get(2), fields.get(6)
    return major, fields.get(2), _kdf_parameters(fields.get(11, b""))


def _kdf_parameters(data: bytes) -> tuple:
    """Parse a KDBX 4 variant dictionary, leaving out the salt."""
    items = []
    position = 2  # The dictionary's own version.
    try:
        while (kind := data[position]) != 0:
            position += 1
            pair = []
            for _ in range(2):
                length = struct.unpack_from("<I", data, position)[0]
                position += 4
                value = data[position : position + length]
                if len(value) != length:
                    raise KdbxError("truncated KDBX 4 key derivation")
                pair.append(value)
                position += length
            if pair[0] != b"S":
                items.append((pair[0], kind, pair[1]))
    except (IndexError, struct.error) as exc:
        raise KdbxError("malformed KDBX 4 key derivation") from exc
    return tuple(sorted(items))


def sha256_file(path: str | os.PathLike[str]) -> tuple[str, int]:
    """Return SHA-256 and size for a structurally valid KDBX file."""
    info = inspect_kdbx(path)
    return info.sha256, info.size
