# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Keep a profile's key file encrypted, opened by a key drive.

boundvault holds the file encrypted on this computer and publishes it
only while a drive that brings its unlocking key is plugged in. This
module puts a key file there: a new one, for a new database, or the one
that a profile uses. It never deletes a key file that was there, and
nothing is used before boundvault has opened it with the drive and the
contents were compared. See "An encrypted key file" in the endpoints
design chapter.
"""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from kp_sync import boundvault, drive_key
from kp_sync.boundvault import BoundvaultError
from kp_sync.keyfile import KeyFileError, key_file_text, save_key_file
from kp_sync.log import logged

FEATURES = ("locked-files", "locked-write", "locked-check", "start-json")
#: boundvault's own limit is higher; a relay's is this.
MAX_KEY_FILE = 512 * 1024
#: What key files are called; other locked files are not offered.
SUFFIXES = (".key", ".keyx")

Runner = Callable[..., subprocess.CompletedProcess]
Out = Callable[[str], None]


class LockedKeyError(RuntimeError):
    """The key file was not put there; the message says what is left."""


def keepassxc_note(path: Path) -> str:
    """What the user must do once in KeePassXC.

    kp-sync cannot do it: KeePassXC's ``--keyfile`` tries to unlock at
    once without a password, and a running KeePassXC ignores it.
    """
    return (
        f"In KeePassXC, enter {path} once in the key file field when you "
        "next unlock the database, with the drive plugged in; it remembers "
        "the place."
    )


def session_note(config, path: Path) -> str | None:
    """What SSH sessions notice, if the file's name changes there."""
    old = config.key_file
    if old is None or old.name == path.name or not config.sessions["enabled"]:
        return None
    return (
        f"In SSH sessions the key file is then called {path.name}, no longer "
        f"{old.name}: choose it once more in KeePassXC on the other host. To "
        "keep the old name, register the file with boundvault under it."
    )


def available(tool: boundvault.Boundvault) -> bool:
    """Whether this boundvault can keep a key file encrypted."""
    try:
        return set(FEATURES) <= tool.features()
    except BoundvaultError:
        return False


@dataclass
class Place:
    """Where one key file is kept, and what is still to be done."""

    name: str
    #: The unlocking key's name, its public half, the encrypted file.
    key: str
    recipient: str
    file: Path
    #: Where it appears while a drive is plugged in.
    path: Path
    #: The registration to add; empty if it is there.
    table: dict = field(default_factory=dict)
    #: Whether the encrypted file exists already.
    exists: bool = False

    def describe(self) -> list[str]:
        """The place, as shown before anything is done."""
        return [
            f"Encrypted file on this computer: {self.file}",
            f"Readable only while a key drive is plugged in, as: {self.path}",
            f"Opened by the unlocking key {self.key}, which the drive brings.",
        ]


def registered(tool: boundvault.Boundvault) -> list[dict]:
    """This computer's locked files, as boundvault lists them."""
    data = tool.json("locked", "list", "--json")
    entries = data.get("locked") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        raise BoundvaultError("boundvault locked list: unusable answer")
    return [
        entry
        for entry in entries
        if isinstance(entry, dict)
        and isinstance(entry.get("name"), str)
        and isinstance(entry.get("path"), str)
    ]


def entry_at(entries: list[dict], path: str | os.PathLike[str] | None):
    """The locked file that appears at ``path``, if one does."""
    if path is None:
        return None
    wanted = os.path.normpath(path)
    return next(
        (e for e in entries if os.path.normpath(e["path"]) == wanted), None
    )


def unlocking_keys(shown: dict) -> list[dict]:
    """The unlocking keys of ``source show`` that open files here.

    Each with ``name``, ``recipient`` and ``bundle``; only bundles that
    this computer may read.
    """
    this = {h["name"] for h in shown.get("hosts") or () if h.get("self")}
    return [
        {
            "name": item["name"],
            "recipient": item["recipient"],
            "bundle": bundle["name"],
        }
        for bundle in shown.get("bundles") or ()
        if this & set(bundle.get("hosts") or ())
        for item in bundle.get("items") or ()
        if item.get("type") == "unlock-key"
        and item.get("name")
        and item.get("recipient")
    ]


def bundles_for(shown: dict, entry: dict) -> list[str]:
    """The bundles that bring what opens a locked file here."""
    return [
        key["bundle"]
        for key in unlocking_keys(shown)
        if key["name"] == entry.get("key")
        and key["recipient"] == entry.get("recipient")
    ]


def registration_name(profile: str | None) -> str:
    """The locked file's name for a profile, by boundvault's rule."""
    if not profile:
        return boundvault.ACTION
    plain = re.sub(r"[^a-z0-9]+", "-", profile.lower()).strip("-")
    name = f"{boundvault.ACTION}-{plain}"
    if not plain or not boundvault.NAME.match(name):
        raise LockedKeyError(
            f"boundvault cannot use the name {name!r}: {boundvault.NAME_RULE}"
        )
    return name


def _usable(entry: dict) -> Place:
    if entry.get("problem"):
        raise LockedKeyError(
            f"boundvault's locked file {entry['name']}: {entry['problem']}"
        )
    return Place(
        entry["name"],
        entry["key"],
        entry["recipient"],
        Path(entry["file"]).expanduser(),
        Path(entry["path"]),
        exists=bool(entry.get("exists")),
    )


def find_place(
    tool: boundvault.Boundvault,
    profile: str | None,
    file: Path,
    *,
    unlocking_key: str | None = None,
    published_name: str = "pass.keyx",
) -> Place:
    """The profile's place: the registered one, or one to register.

    A new one needs the unlocking key's public half, which only the
    computer that seals knows; elsewhere the user registers it.

    Args:
        tool: The installed boundvault.
        profile: The profile's name.
        file: Where the encrypted file of a new place goes.
        unlocking_key: Which key opens it, if there are several.
        published_name: What the readable file is called.

    Raises:
        LockedKeyError: Without a place; nothing was changed.
    """
    folder = drive_key.folder()
    if folder is None:
        raise LockedKeyError("XDG_RUNTIME_DIR is not set")
    try:
        tool.require(*FEATURES)
        name = registration_name(profile)
        for entry in registered(tool):
            if entry["name"] == name:
                return _usable(entry)
        keys = unlocking_keys(tool.source_show())
    except (BoundvaultError, KeyError, TypeError) as exc:
        raise LockedKeyError(f"{exc}; nothing was changed") from exc
    if unlocking_key is not None:
        keys = [key for key in keys if key["name"] == unlocking_key]
    found = {(key["name"], key["recipient"]) for key in keys}
    if not found:
        raise LockedKeyError(
            "boundvault's source folder has no unlocking key"
            + (f" {unlocking_key}" if unlocking_key else "")
            + " that this computer may read. On the computer that seals, "
            "make one with boundvault source new-key NAME BUNDLE and seal "
            "the drives; on one that does not seal, also register the file "
            f"with boundvault locked add {name}"
        )
    if len(found) > 1:
        names = ", ".join(sorted(key for key, _ in found))
        raise LockedKeyError(
            f"there are several unlocking keys ({names}); choose with "
            "--unlocking-key NAME"
        )
    [(key, recipient)] = found
    dest = f"{name}/{published_name}"
    place = Place(name, key, recipient, file, folder / dest)
    place.table = {
        "key": key,
        "recipient": recipient,
        "file": str(file),
        "dest": dest,
    }
    place.exists = os.path.lexists(file)
    return place


def _check(tool, place: Place, content: bytes, mount: Path) -> str | None:
    """Why the drive does not open ``content``; None if it does."""
    data = tool.json(
        "locked",
        "check",
        "--against",
        "-",
        "--json",
        place.name,
        str(mount),
        secret=content,
        accept=(
            "different",
            "key-not-on-drive",
            "not-registered",
            "not-written",
            "unusable",
            "incomplete",
            "key-not-available",
        ),
    )
    if data.get("result") == "ok":
        return None
    if data.get("result") == "key-not-on-drive":
        return (
            f"the drive at {mount} does not bring the unlocking key "
            f"{place.key}; add its bundle to the drive (kp-sync drive-setup "
            "--key-file) and repeat this"
        )
    if data.get("result") == "different":
        return f"{place.file} holds another key file"
    return str(data.get("error") or data.get("result") or "no answer")


def _forget(tool, name: str) -> None:
    done = tool.run("locked", "remove", name)
    if done.returncode:
        raise BoundvaultError(
            f"boundvault locked remove {name}: "
            + ((done.stderr or "").strip() or f"status {done.returncode}")
        )


def _hold(folder: Path, held: contextlib.ExitStack) -> int:
    """Open a folder until ``held`` ends.

    What is done through it cannot reach another disk that is mounted
    there meanwhile, and its own cannot be unmounted.
    """
    try:
        opened = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    except FileNotFoundError as exc:
        raise LockedKeyError(f"the folder {folder} does not exist") from exc
    except OSError as exc:
        raise LockedKeyError(f"cannot open {folder}: {exc}") from exc
    held.callback(os.close, opened)
    return opened


def _read_in(folder: int, name: str) -> bytes:
    opened = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=folder)
    with os.fdopen(opened, "rb") as file:
        return file.read()


def _fill(
    tool,
    place: Place,
    content: bytes,
    mount: Path,
    undo: list,
    held: contextlib.ExitStack,
) -> None:
    """Register, write, have the drive open it, publish and compare.

    ``undo`` gets what takes back each step that was done here, before
    ``held`` ends.
    """
    if place.table:
        added = tool.json(
            "locked",
            "add",
            "--json",
            place.name,
            input=boundvault.table(place.table),
        )
        if added.get("changed") is not False:
            undo.append(lambda: _forget(tool, place.name))
        place.table = {}
    if not place.exists:
        # Refused if the file appeared meanwhile: never --replace. After
        # any other failure it is not known whose file is there, if one
        # is: it is named then, never deleted.
        place.file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder = _hold(place.file.parent, held)
        try:
            tool.json("locked", "write", "--json", place.name, secret=content)
        except BaseException as exc:
            if os.path.lexists(place.file):
                raise LockedKeyError(
                    f"{exc or type(exc).__name__}; {place.file} is there now: "
                    "look whose it is before you remove it"
                ) from exc
            raise
        written = b""  # until it is read, it is left and that is said
        undo.append(lambda: _remove_own(folder, place.file, written))
        written = _read_in(folder, place.file.name)
        place.exists = True
    problem = _check(tool, place, content, mount)
    if problem is not None:
        raise LockedKeyError(problem)
    tool.start(mount)
    try:
        published = place.path.read_bytes()
    except OSError as exc:
        raise LockedKeyError(
            f"boundvault did not publish {place.path} ({exc.strerror}); "
            "see boundvault status"
        ) from exc
    if published != content:
        raise LockedKeyError(f"{place.path} is not the key file")


def _taken_back(undo: list) -> str:
    """Undo in reverse order; what to say about it."""
    failed = []
    for step in reversed(undo):
        try:
            step()
        except (OSError, RuntimeError) as exc:
            failed.append(str(exc))
    if failed:
        return "not everything was taken back: " + "; ".join(failed)
    return "nothing was left behind"


def _remove_own(folder: int, path: Path, content: bytes) -> None:
    """Remove a file made here, and only that.

    ``folder`` is where it was made: its drive may have gone, and
    another file be found at its path.
    """
    try:
        ours = _read_in(folder, path.name) == content
    except OSError as exc:
        raise LockedKeyError(
            f"{path} cannot be removed ({exc.strerror}); do so yourself"
        ) from exc
    if not ours:
        raise LockedKeyError(f"{path} is another file now; it was left")
    os.unlink(path.name, dir_fd=folder)


def _filesystem(path: Path) -> tuple[str, str]:
    """The type and the source of the filesystem a folder is on.

    Its device number does not lead there: btrfs has one for each
    subvolume, which the list of mounts does not know.
    """
    try:
        opened = os.open(path, os.O_PATH)
        try:
            info = Path(f"/proc/self/fdinfo/{opened}").read_text()
        finally:
            os.close(opened)
        number = re.search(r"^mnt_id:\s*(\d+)", info, re.MULTILINE)
        for line in Path("/proc/self/mountinfo").read_text().splitlines():
            fields, _, rest = line.partition(" - ")
            if number and fields.split()[0] == number[1]:
                kind, source, *_ = rest.split()
                return kind, source
    except (OSError, ValueError):
        pass
    return "", ""


def _in_memory(path: Path) -> bool:
    """Whether a folder is on a filesystem that a restart empties."""
    return _filesystem(path)[0] in {"tmpfs", "ramfs", "devtmpfs"}


def _members(kind: str, source: str, runner: Runner) -> list[Path]:
    """The block devices of a filesystem with several, in ``/sys``."""
    blocks = Path("/sys/class/block")
    if kind == "zfs":
        pool = source.partition("/")[0].partition("@")[0]
        try:
            done = logged(runner)(
                ["zpool", "list", "-vHPL", pool],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return []
        if done.returncode:
            return []
        words = [line.split() for line in done.stdout.splitlines()]
        return [
            blocks / Path(line[0]).name
            for line in words
            if line and line[0].startswith("/dev/")
        ]
    if kind == "btrfs":
        own = Path(source).resolve().name
        # It may be unmounted meanwhile; there may be more than ``own``.
        with contextlib.suppress(OSError):
            for folder in Path("/sys/fs/btrfs").glob("*/devices"):
                names = [device.name for device in folder.iterdir()]
                if own in names:
                    return [blocks / name for name in names]
    return []


def _disks(path: Path, runner: Runner = subprocess.run) -> set[str] | None:
    """The disks a folder's filesystem is on; ``None`` if not known."""
    try:
        device = path.stat().st_dev
    except OSError as exc:
        raise LockedKeyError(f"cannot look at {path}: {exc}") from exc
    number = f"{os.major(device)}:{os.minor(device)}"
    block = Path("/sys/dev/block") / number
    pending = (
        [block]
        if block.exists()
        else _members(*_filesystem(path), runner=runner)
    )
    found = set()
    while pending:
        block = pending.pop()
        if not block.exists():
            return None  # one that cannot be told may be any
        block = block.resolve()
        below = block / "slaves"
        members = list(below.iterdir()) if below.is_dir() else []
        if members:  # encrypted, or a volume of several
            pending += members
        elif (block / "partition").exists():
            found.add(block.parent.name)
        else:
            found.add(block.name)
    return found or None


def _same_device(path: Path, other: Path) -> bool:
    with contextlib.suppress(OSError):
        return path.stat().st_dev == other.stat().st_dev
    return False


def _same_folder(opened: int, folder: Path) -> None:
    """Refuse to go on if another folder is there than ``opened``."""
    if not os.path.samestat(os.fstat(opened), folder.stat()):
        raise LockedKeyError(f"another disk or drive is at {folder} now")


def check_backup_place(backup: Path, mount: Path, file: Path) -> str | None:
    """Refuse a place that would undo what the encryption is for.

    Returns:
        What the user must see to, if the disks cannot be told.

    Raises:
        LockedKeyError: On this computer's disk, in memory, on the key
            drive, or where a file exists.
    """
    folder = backup.parent
    if not folder.is_dir():
        raise LockedKeyError(f"the folder {folder} does not exist")
    if os.path.lexists(backup):
        raise LockedKeyError(f"{backup} exists already; choose a new name")
    disks, stick = _disks(folder), _disks(mount)
    if _same_device(folder, mount) or (disks or set()) & (stick or set()):
        raise LockedKeyError(
            f"{folder} is on the key drive: whoever finds the drive would "
            "have the key file. Choose another disk or drive"
        )
    if _in_memory(folder):
        raise LockedKeyError(
            f"{folder} is in memory: a restart empties it. Choose another "
            "disk or drive that you keep safe"
        )
    here = [Path.home(), Path("/")]
    here += [p for p in (file.parent, drive_key.folder()) if p is not None]
    here += [Path(os.environ.get("XDG_RUNTIME_DIR") or "/")]
    here += [Path(place) for place in ("/tmp", "/var/tmp", "/dev/shm")]
    if any(_same_device(folder, place) for place in here):
        raise LockedKeyError(
            f"{folder} is on this computer, where the readable key file is "
            "not to stay. Choose another disk or drive that you keep safe"
        )
    kept = [Path.home(), Path("/"), file.parent]
    own = [_disks(place) for place in kept if place.is_dir()]
    if any((disks or set()) & (found or set()) for found in own):
        raise LockedKeyError(
            f"{folder} is on the same disk as this computer's own files, "
            "and would be lost with them. Choose another disk or drive "
            "that you keep safe"
        )
    if disks is None or stick is None or None in own:
        return (
            f"Whether {folder} is on another disk than this computer's "
            "files and the key drive cannot be told here: make sure of it."
        )
    return None


def create(
    tool: boundvault.Boundvault,
    place: Place,
    mount: Path,
    backup: Path,
    *,
    out: Out = print,
) -> Path:
    """Make a new key file, encrypted here, with a readable backup.

    The key is made in memory. Before anything here uses it, the backup
    is written, read back from the disk and compared.

    Returns:
        Where the key file is while the drive is plugged in.

    Raises:
        LockedKeyError: Everything that was done is taken back: no
            database uses the key yet.
    """
    if place.exists:
        raise LockedKeyError(
            f"{place.file} exists already. If no database uses it, remove "
            "it yourself and repeat this; it may be the only way into one"
        )
    content = key_file_text(secrets.token_bytes(32))
    undo: list = []
    with contextlib.ExitStack() as held:
        folder = _hold(backup.parent, held)
        note = check_backup_place(backup, mount, place.file)
        if note:
            out(note)
        try:
            _same_folder(folder, backup.parent)
            save_key_file(backup, content, folder=folder)
            undo.append(lambda: _remove_own(folder, backup, content))
            _same_folder(folder, backup.parent)
            out(f"Backup saved and read back: {backup}")
            _fill(tool, place, content, mount, undo, held)
        except BaseException as exc:
            left = _taken_back(undo)
            if isinstance(exc, (OSError, RuntimeError, KeyFileError)):
                raise LockedKeyError(
                    f"{exc}; no key file was made, {left}"
                ) from exc
            raise
    out(f"The key file is at {place.path} while the drive is plugged in.")
    out(
        "Keep the backup apart from this computer and from the drives: "
        "without it, losing them loses the database."
    )
    return place.path


def read_current(config) -> bytes:
    """The profile's present key file.

    Raises:
        LockedKeyError: Without one that could be moved.
    """
    path = config.key_file
    if path is None:
        raise LockedKeyError("this profile's database has no key file")
    if drive_key.comes_with_drive(path):
        raise LockedKeyError(
            f"the key file {path} comes with a key drive already"
        )
    try:
        if path.stat().st_size > MAX_KEY_FILE:
            raise LockedKeyError(f"the key file {path} is too large")
        content = path.read_bytes()
    except OSError as exc:
        raise LockedKeyError(f"cannot read the key file: {exc}") from exc
    if not content:
        raise LockedKeyError(f"the key file {path} is empty")
    return content


def move(
    tool: boundvault.Boundvault,
    config,
    place: Place,
    mount: Path,
    *,
    out: Out = print,
    runner: Runner = subprocess.run,
    restart=None,
) -> Path:
    """Keep the profile's key file encrypted and use it from there.

    The profile is changed last, once the drive has opened the encrypted
    file and it is the same. The original is left where it is. Repeating
    it after a failure completes it.

    Raises:
        LockedKeyError: The profile still uses the original.
    """
    original = config.key_file
    content = read_current(config)
    undo: list = []
    with contextlib.ExitStack() as held:
        try:
            _fill(tool, place, content, mount, undo, held)
            use(config, place.path, out=out, runner=runner, restart=restart)
        except BaseException as exc:
            if undo and _named_by_profile(config, place.path):
                # Only what came after failed: the profile needs it all.
                raise LockedKeyError(
                    f"{exc or type(exc).__name__}; the encrypted key file is "
                    f"in place, and the profile may name {place.path} "
                    "already: look at its key_file line"
                ) from exc
            left = _taken_back(undo)
            if isinstance(exc, (OSError, RuntimeError, ValueError)):
                raise LockedKeyError(
                    f"{exc}; the profile still uses {original}, and {left}"
                ) from exc
            raise
    out(keepassxc_note(place.path))
    out(
        f"The readable key file is still at {original}. kp-sync does not "
        "delete it. Do so yourself only after some days of use, and once "
        "you have tried a copy of it that needs neither this computer nor "
        "a key drive; backups and snapshots may still have it."
    )
    return place.path


def default_file(profile: str | None, home: Path | None = None) -> Path:
    """Where a profile's encrypted key file goes unless told."""
    folder = (home or Path.home()) / ".config" / "kp-sync"
    return folder / f"{profile or 'default'}.key.age"


def encrypt(
    config,
    mountpoint: str | os.PathLike[str],
    *,
    file: str | None = None,
    unlocking_key: str | None = None,
    dry_run: bool = False,
    yes: bool = False,
    ask=None,
    out: Out = print,
    runner: Runner = subprocess.run,
    restart=None,
) -> int:
    """``kp-sync key-file encrypt``: move the profile's key file there.

    Raises:
        LockedKeyError: Refused or failed; the original is used.
    """
    mount = Path(os.path.abspath(mountpoint))
    tool = boundvault.Boundvault(runner)
    original = config.key_file
    read_current(config)  # refuse before anything is planned
    place = find_place(
        tool,
        config.profile,
        (
            Path(os.path.abspath(Path(file).expanduser()))
            if file
            else default_file(config.profile)
        ),
        unlocking_key=unlocking_key,
        published_name=original.name,
    )
    out(f"Key file now: {original} (it stays; kp-sync never deletes it)")
    for line in place.describe():
        out(line)
    note = session_note(config, place.path)
    if note:
        out(note)
    if place.exists:
        out("The encrypted file exists already; it is only compared.")
    out(
        "Then, once the drive has opened it and it is the same, the profile "
        f"gets the line: key_file = {boundvault.quoted(str(place.path))}"
    )
    out(
        "From then on kp-sync and KeePassXC can open the database here only "
        "while such a drive is plugged in."
    )
    if dry_run:
        out("Dry run: nothing was changed.")
        return 0
    if not yes:
        if ask is None:
            raise LockedKeyError("without a terminal, give --yes")
        if ask("Proceed?", 1) is None:
            out("Nothing was changed.")
            return 1
    move(tool, config, place, mount, out=out, runner=runner, restart=restart)
    return 0


def _source(config) -> Path | None:
    from kp_sync.config_edit import profile_path

    if config.source is None and not config.profile:
        return None
    return Path(config.source or profile_path(config.profile))


def _named_by_profile(config, path: Path) -> bool:
    """Whether the profile's file names ``path``, or may do so."""
    source = _source(config)
    if source is None:
        return False
    try:
        with source.open("rb") as text:
            return tomllib.load(text).get("key_file") == str(path)
    except (OSError, ValueError):
        return True  # not known: take nothing away


def use(
    config,
    path: Path,
    *,
    out: Out,
    runner: Runner = subprocess.run,
    restart=None,
) -> None:
    """Name the key file in the profile, and change nothing else.

    Raises:
        ConfigError: If the file cannot be changed; it is as it was.
    """
    from kp_sync.config import load_config
    from kp_sync.config_edit import ConfigEditError, edit_config
    from kp_sync.rclone_choice import take_effect

    source = _source(config)
    if source is None:
        raise ConfigEditError("this configuration has no file to change")

    def change(document) -> None:
        # The very text that is edited: a later change of the file is
        # refused by the edit itself.
        now = load_config(
            None if config.profile else source,
            profile=config.profile,
            contents=document.as_string().encode("utf-8"),
        )
        if (now.key_file, now.hub) != (config.key_file, config.hub):
            raise ConfigEditError(f"{source} was changed meanwhile")
        document["key_file"] = str(path)

    edit_config(source, change, profile=config.profile)
    out(f"Written to {source}: key_file = {path}")
    out(take_effect(config, runner, restart))


def _is_key_file(entry: dict, config) -> bool:
    current = config.key_file
    name = Path(entry["path"]).name
    return name.endswith(SUFFIXES) or (
        current is not None and name == current.name
    )


def offer(
    tool: boundvault.Boundvault,
    config,
    mount: Path,
    *,
    out: Out,
    ask=None,
    runner: Runner = subprocess.run,
    restart=None,
) -> bool:
    """Offer the key file this drive opens if the profile uses another.

    Only one with the contents of the present key file, or when that is
    missing and cannot be compared, which is said. Written after a yes.
    """
    from kp_sync.config import ConfigError

    if (
        config.key_file is None
        or drive_key.comes_with_drive(config.key_file)
        or not available(tool)
    ):
        return False
    try:
        inspected = tool.inspect(mount)
        brought = {
            item.get("name")
            for item in inspected.get("locked") or ()
            if item.get("state") == "ok"
        }
        wanted = [e for e in registered(tool) if _is_key_file(e, config)]
        entries = [entry for entry in wanted if entry["name"] in brought]
        compared = config.key_file.is_file()
        if compared:
            content = read_current(config)
            entries = [
                entry
                for entry in entries
                if _check(tool, _usable(entry), content, mount) is None
            ]
        unknown = boundvault.unopened(inspected)
        if wanted and not entries and unknown:
            raise BoundvaultError(unknown)
    except (BoundvaultError, LockedKeyError, KeyError, TypeError) as exc:
        out(f"Whether the drive opens a key file was not checked: {exc}.")
        return False
    if not entries:
        return False
    out(
        "This drive opens a key file that is kept encrypted here"
        + (
            ", the same as the profile's. "
            if compared
            else f"; the profile's own, {config.key_file}, is missing, so "
            "they could not be compared. "
        )
        + "To use it, the profile needs "
        + ("this line:" if len(entries) == 1 else "one of these lines:")
    )
    for number, entry in enumerate(entries, 1):
        mark = f" [{number}]" if len(entries) > 1 else ""
        out(f"  key_file = {boundvault.quoted(entry['path'])}{mark}")
        note = session_note(config, Path(entry["path"]))
        if note:
            out(note)
    if ask is None:
        out("Nobody to ask: the profile stays as it is.")
        return False
    answer = ask(
        (
            "Write it to the profile?"
            if len(entries) == 1
            else "Which one shall be written to the profile?"
        ),
        len(entries),
    )
    if answer is None:
        out("The profile stays as it is.")
        return False
    path = Path(entries[answer]["path"])
    try:
        use(config, path, out=out, runner=runner, restart=restart)
    except (ConfigError, OSError) as exc:
        out(f"The profile was not changed ({exc}); add the line by hand.")
        return False
    out(keepassxc_note(path))
    return True


def profile_entry(tool: boundvault.Boundvault, config) -> dict | None:
    """The locked file that is this profile's key file, or is to be."""
    if config.key_file is None:
        return None
    entries = registered(tool)
    found = entry_at(entries, config.key_file)
    if found is not None or drive_key.comes_with_drive(config.key_file):
        return found
    try:
        name = registration_name(config.profile)
    except LockedKeyError:
        return None
    return next((e for e in entries if e["name"] == name), None)


def key_bundles(
    tool: boundvault.Boundvault, config, shown: dict, *, others: bool
) -> list[str]:
    """The bundles that ``drive-setup --key-file`` can mean.

    ``others``: the drive is for other computers, whose key files are
    not known here, so any bundle with an unlocking key.
    """
    if others:
        return [
            bundle["name"]
            for bundle in shown.get("bundles") or ()
            if any(
                item.get("type") == "unlock-key"
                for item in bundle.get("items") or ()
            )
        ]
    entry = profile_entry(tool, config) if available(tool) else None
    if entry is not None:
        found = bundles_for(shown, entry)
    else:
        found = [key["bundle"] for key in unlocking_keys(shown)]
    return list(dict.fromkeys(found))


def missing_bundles(tool, config, shown: dict, carried) -> list[str]:
    """Bundles of which a drive needs one to open the key file.

    Empty if it carries one, none exists, or the profile has no key
    file that is kept encrypted here.
    """
    if config.key_file is None or not available(tool):
        return []
    entry = profile_entry(tool, config)
    if entry is None:
        return []
    found = list(dict.fromkeys(bundles_for(shown, entry)))
    return [] if set(found) & set(carried) else found


def not_opened(tool, config, inspected: dict) -> str | None:
    """Why a sealed drive does not open the profile's key file.

    ``None`` if it does, if the profile has none that is kept encrypted
    here, or if a bundle could not be opened, which proves nothing.
    """
    if config.key_file is None or not available(tool):
        return None
    entry = profile_entry(tool, config)
    if entry is None:
        return None
    for item in inspected.get("locked") or ():
        if item.get("name") == entry["name"]:
            return item.get("problem") or None
    if boundvault.unopened(inspected):
        return None
    return f"it does not bring the unlocking key {entry['key']}"
