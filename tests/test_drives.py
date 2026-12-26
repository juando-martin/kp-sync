# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
import errno
import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from kp_sync.config import load_config
from kp_sync.daemon.rescue import removable_mounts
from kp_sync.drives import (
    DriveEndpoint,
    DriveError,
    DriveInspectionError,
    DriveNotMounted,
    DriveUnidentified,
    detach_drive,
    identify_drive,
    list_drives,
    register_drive,
)
from kp_sync.endpoints import EndpointChanged, EndpointUnavailable
from kp_sync.endpoints import file as endpoint_file
from kp_sync.endpoints.file import FileEndpoint, _RenameUnsupported
from kp_sync.engine import endpoints_from_config
from kp_sync.baseline import DriveStore


class DriveTest(unittest.TestCase):
    def test_runtime_directory_preserves_drive_identity_and_store_root(
        self,
    ):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            mount = root / "mount"
            mount.mkdir()
            outside = root / "outside"
            outside.mkdir()
            (outside / "pass.kdbx").write_bytes(b"outside")
            config_path = root / "config.toml"
            drive = register_drive(root / "runtime", mount, "SERIAL:1234-abcd")
            for directory in (None, ".", "kp", "vault/kp"):
                with self.subTest(directory=directory):
                    config_path.write_text(
                        '[[endpoints]]\nname = "pendrive"\ntype = "file"\n'
                        'source = "runtime"\n'
                        + (
                            f'[drives]\ndirectory = "{directory}"\n'
                            if directory
                            else ""
                        )
                    )
                    config = load_config(
                        config_path,
                        environ={
                            "HOME": temp_dir,
                            "XDG_RUNTIME_DIR": temp_dir,
                        },
                    )
                    target = mount / (directory or ".") / "pass.kdbx"
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(b"database")
                    with patch(
                        "kp_sync.engine.list_drives", return_value=[drive]
                    ):
                        (endpoint,) = endpoints_from_config(
                            config, root / "runtime"
                        )
                    endpoint.identity_resolver = lambda _: drive.identity
                    self.assertEqual(endpoint.path, target)
                    self.assertEqual(
                        endpoint.identity, f"drive:{drive.identity}"
                    )
                    self.assertEqual(
                        endpoint.probe().sha256,
                        hashlib.sha256(b"database").hexdigest(),
                    )
                    store = DriveStore(endpoint, config.baseline["dir"])
                    self.assertEqual(store.root, mount / "kp-sync")
                    if directory not in (None, "."):
                        target.parent.rename(
                            target.parent.with_name(
                                target.parent.name + "-saved"
                            )
                        )
                        target.parent.symlink_to(
                            outside, target_is_directory=True
                        )
                        with self.assertRaisesRegex(DriveError, "escapes"):
                            endpoint.probe()
                        target.parent.unlink()

    def test_drive_registration_and_stale_removal(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            mount = root / "mount"
            mount.mkdir()
            run_dir = root / "runtime"
            drive = register_drive(run_dir, mount, "SERIAL:1234-abcd")
            self.assertEqual(drive.identity, "SERIAL:1234-abcd")

            def resolve_identity(_mount):
                return "SERIAL:1234-abcd"

            self.assertEqual(
                list_drives(run_dir, identity_resolver=resolve_identity),
                [drive],
            )

            mount.rmdir()
            self.assertEqual(
                list_drives(run_dir, identity_resolver=resolve_identity), []
            )
            self.assertEqual(list((run_dir / "drives").glob("*.json")), [])

    def test_identity_from_lsblk_and_invalid_record(self) -> None:
        def runner(argv, **kwargs):
            payload = {
                "blockdevices": [
                    {
                        "serial": "SERIAL",
                        "uuid": "1234-abcd",
                        "mountpoints": ["/mnt/key"],
                    }
                ]
            }
            return subprocess.CompletedProcess(
                argv, 0, json.dumps(payload), ""
            )

        self.assertEqual(
            identify_drive("/mnt/key", runner=runner),
            "SERIAL:1234-abcd",
        )

        with self.assertRaises(DriveError):
            identify_drive("/mnt/other", runner=runner)

    def test_a_serial_with_a_colon_is_encoded(self) -> None:
        # Sticks without a serial report udev's "_VENDOR_USB-0:0".
        def runner(argv, **kwargs):
            payload = {
                "blockdevices": [
                    {
                        "serial": "_VENDOR_USB-0:0",
                        "uuid": "1234-ABCD",
                        "mountpoints": ["/mnt/key"],
                    }
                ]
            }
            return subprocess.CompletedProcess(
                argv, 0, json.dumps(payload), ""
            )

        self.assertEqual(
            identify_drive("/mnt/key", runner=runner),
            "_VENDOR_USB-0%3A0:1234-ABCD",
        )

    def test_identity_encoding(self) -> None:
        from kp_sync.config import _DRIVE_IDENTITY
        from kp_sync.drives import (
            drive_identity,
            has_no_serial,
            raw_drive_identity,
        )
        from kp_sync.state import valid_drive_copy_identity

        for serial, expected in (
            ("0123456789ABCDEF", "0123456789ABCDEF"),
            (" 0123 ", "0123"),
            ("_VENDOR_USB-0:0", "_VENDOR_USB-0%3A0"),
            ("a/b\\c", "a%2Fb%5Cc"),
            ("50%", "50%25"),
            ("tab\there", "tab%09here"),
            ("x\x85y", "x%C2%85y"),
            ("ünï", "ünï"),
        ):
            with self.subTest(serial=serial):
                identity = drive_identity(serial, "AB12-CD34")
                self.assertEqual(identity, f"{expected}:AB12-CD34")
                # The grammar every release (0.5.0 on) accepts.
                self.assertTrue(valid_drive_copy_identity(f"drive:{identity}"))
                self.assertTrue(_DRIVE_IDENTITY.fullmatch(identity))
                self.assertEqual(
                    raw_drive_identity(f"{serial}:AB12-CD34"), identity
                )
        for serial, fs_uuid in (
            ("", "U"),
            ("S", "a:b"),
            ("S", ""),
            ("S", "é"),
        ):
            with self.subTest(serial=serial, fs_uuid=fs_uuid):
                with self.assertRaises(DriveError):
                    drive_identity(serial, fs_uuid)
        with self.assertRaises(DriveError):
            raw_drive_identity("no-separator")
        # A raw identity typed where the encoded one is expected.
        from kp_sync.drives import identity_hint, register_drive

        self.assertIn(
            "_VENDOR_USB-0%3A0:U-1", identity_hint("_VENDOR_USB-0:0:U-1")
        )
        self.assertEqual(identity_hint("SERIAL:U-1"), "")
        self.assertEqual(identity_hint("not an identity"), "")
        with tempfile.TemporaryDirectory() as name:
            with self.assertRaisesRegex(DriveError, "%XX: _V-0%3A0:U-1"):
                register_drive(name, name, "_V-0:0:U-1")
        self.assertTrue(has_no_serial("_PHILIPS_USB-0:0"))
        self.assertTrue(has_no_serial("SanDisk_Cruzer-0:1"))
        self.assertFalse(has_no_serial("0123456789ABCDEF"))
        self.assertFalse(has_no_serial("vendor-0x"))

    def test_partition_identity_inherits_disk_serial_without_crossing_disks(
        self,
    ):
        def runner(argv, **kwargs):
            self.assertIn("--tree", argv)
            payload = {
                "blockdevices": [
                    {
                        "serial": "FIRST",
                        "children": [
                            {
                                "serial": None,
                                "uuid": "1234-abcd",
                                "mountpoints": ["/mnt/key"],
                            },
                        ],
                    },
                    {
                        "serial": "SECOND",
                        "children": [
                            {
                                "serial": None,
                                "children": [
                                    {
                                        "serial": None,
                                        "uuid": "5678-efgh",
                                        "mountpoints": ["/mnt/other"],
                                    },
                                ],
                            },
                        ],
                    },
                    {
                        "serial": None,
                        "uuid": "9012-abcd",
                        "mountpoints": ["/mnt/no-serial"],
                    },
                ]
            }
            return subprocess.CompletedProcess(
                argv, 0, json.dumps(payload), ""
            )

        self.assertEqual(
            identify_drive("/mnt/key", runner=runner), "FIRST:1234-abcd"
        )
        self.assertEqual(
            identify_drive("/mnt/other", runner=runner), "SECOND:5678-efgh"
        )
        with self.assertRaises(DriveUnidentified):
            identify_drive("/mnt/no-serial", runner=runner)
        with self.assertRaises(DriveNotMounted) as absent:
            identify_drive("/mnt/absent", runner=runner)
        self.assertNotIsInstance(absent.exception, DriveUnidentified)

    def test_stale_mount_record_with_a_different_device_is_removed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            mount = root / "mount"
            mount.mkdir()
            run_dir = root / "runtime"
            register_drive(run_dir, mount, "SERIAL:1234-abcd")

            drives = list_drives(
                run_dir,
                identity_resolver=lambda _mount: "OTHER:5678-efgh",
            )

            self.assertEqual(drives, [])
            self.assertEqual(list((run_dir / "drives").glob("*.json")), [])

    def two_drives(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        mounts = []
        for name, identity in (("a", "A:1"), ("b", "B:2")):
            mounts.append(root / name)
            mounts[-1].mkdir()
            register_drive(root / "runtime", mounts[-1], identity)
        return root / "runtime", *mounts

    def test_a_drive_detached_while_listing_is_left_out(self):
        run_dir, first, second = self.two_drives()

        def resolver(mount):
            detach_drive(run_dir, "B:2")
            return "A:1"

        found = list_drives(run_dir, identity_resolver=resolver)
        self.assertEqual([drive.identity for drive in found], ["A:1"])

        def gone(mount):
            detach_drive(run_dir, "A:1")
            raise DriveNotMounted("unplugged")

        self.assertEqual(list_drives(run_dir, identity_resolver=gone), [])

    def test_a_drive_attached_again_while_listing_stays_registered(self):
        run_dir, first, second = self.two_drives()
        detach_drive(run_dir, "B:2")

        def resolver(mount):
            register_drive(run_dir, second, "A:1")
            raise DriveNotMounted("unplugged")

        self.assertEqual(list_drives(run_dir, identity_resolver=resolver), [])
        found = list_drives(run_dir, identity_resolver=lambda mount: "A:1")
        self.assertEqual([drive.mountpoint for drive in found], [second])

    def test_a_drive_without_a_usable_identity_replaces_the_recorded(self):
        run_dir, _, _ = self.two_drives()

        def odd(mount):
            raise DriveError("filesystem UUID is not letters")

        def unreadable(mount):
            raise DriveInspectionError("lsblk failed")

        with self.assertRaises(DriveInspectionError):
            list_drives(run_dir, identity_resolver=unreadable)
        self.assertEqual(len(list((run_dir / "drives").iterdir())), 2)
        self.assertEqual(list_drives(run_dir, identity_resolver=odd), [])
        self.assertEqual(list((run_dir / "drives").iterdir()), [])

    def test_a_byte_that_is_not_utf_8_hides_no_drive(self):
        with tempfile.TemporaryDirectory() as temp:
            good, odd = Path(temp, "KEY"), Path(temp, os.fsdecode(b"K\xff"))
            good.mkdir()
            odd.mkdir()
            answer = Path(temp, "lsblk.json")
            answer.write_bytes(
                b'{"blockdevices": [%s]}'
                % b", ".join(
                    b'{"type": "disk", "rm": true, "ro": false, '
                    b'"serial": "%s", "uuid": "1234-ABCD", '
                    b'"mountpoints": ["%s"]}' % (serial, os.fsencode(mount))
                    for serial, mount in ((b"S\xff", odd), (b"GOOD", good))
                )
            )

            def runner(argv, **kwargs):
                said = ["echo", "rw"]
                if argv[0] == "lsblk":
                    said = ["cat", str(answer)]
                return subprocess.run(said, **kwargs)

            expected = {odd: "S%FF:1234-ABCD", good: "GOOD:1234-ABCD"}
            for mount, identity in expected.items():
                self.assertEqual(
                    identify_drive(mount, runner=runner), identity
                )
            found = removable_mounts(runner=runner)
            self.assertEqual(
                {drive.mountpoint: drive.identity for drive in found},
                expected,
            )
            run_dir = Path(temp, "run")
            register_drive(run_dir, odd, expected[odd])
            [drive] = list_drives(
                run_dir,
                identity_resolver=lambda m: identify_drive(m, runner=runner),
            )
            self.assertEqual(drive.mountpoint, odd)

    def test_a_hanging_lsblk_is_given_up(self):
        def runner(argv, *, timeout=None, **kwargs):
            self.assertIsNotNone(timeout)
            raise subprocess.TimeoutExpired(argv, timeout)

        with self.assertRaises(DriveInspectionError):
            identify_drive("/", runner=runner)

    def test_drive_endpoint_rechecks_device_identity_before_access(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            mount = Path(temp_dir) / "mount"
            mount.mkdir()
            endpoint = DriveEndpoint(
                "pendrive",
                mount,
                "pass.kdbx",
                "SERIAL:1234-abcd",
                identity_resolver=lambda _mount: "OTHER:5678-efgh",
            )
            with self.assertRaises(EndpointUnavailable):
                endpoint.probe()

    def drive_events(self, *, exchange=True):
        """A drive, and what happens on its filesystem, in order."""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        mount = Path(temp.name).resolve() / "mount"
        mount.mkdir()
        endpoint = DriveEndpoint(
            "pendrive",
            mount,
            "pass.kdbx",
            "SERIAL:1234-abcd",
            identity_resolver=lambda _mount: "SERIAL:1234-abcd",
        )
        events = []

        def recorded(name, real):
            def call(*args, **kwargs):
                if str(args[0]).startswith(str(mount)):
                    # Not the probe for RENAME_NOREPLACE.
                    if "noreplace" not in str(args[0]):
                        events.append(name)
                return real(*args, **kwargs)

            return call

        for module, name in (
            (endpoint_file, "_rename_exchange"),
            (endpoint_file, "_rename_noreplace"),
            (endpoint_file.os, "rename"),
            (endpoint_file.os, "replace"),
            (endpoint_file.os, "unlink"),
        ):
            real = getattr(module, name)
            if name == "_rename_exchange" and not exchange:
                real = Mock(side_effect=_RenameUnsupported("no exchange"))
            self.enterContext(
                patch.object(module, name, recorded(name.strip("_"), real))
            )
        for module in ("endpoints.file", "baseline"):
            self.enterContext(
                patch(
                    f"kp_sync.{module}.sync_filesystem",
                    lambda path: events.append("syncfs"),
                )
            )
        return endpoint, events

    def assertSettled(self, events):
        """Each rename and removal is written before the next."""
        self.assertEqual(events[-1], "syncfs", events)
        changes = [n for n, item in enumerate(events) if item != "syncfs"]
        self.assertTrue(changes)
        for number in changes:
            self.assertEqual(events[number + 1], "syncfs", events)

    def test_every_write_to_a_drive_is_written_out(self):
        for exchange in (True, False):
            with self.subTest(exchange=exchange):
                endpoint, events = self.drive_events(exchange=exchange)
                source = endpoint.mountpoint.parent / "new"
                source.write_bytes(b"one")
                endpoint.store_if_unchanged(source, None)
                self.assertSettled(events)
                digest = hashlib.sha256(b"one").hexdigest()
                source.write_bytes(b"two")
                events.clear()
                endpoint.store_if_unchanged(source, digest)
                if not exchange:
                    self.assertEqual(events.pop(0), "rename_exchange")
                self.assertSettled(events)
                self.assertIn("unlink", events)
                self.assertEqual(endpoint.path.read_bytes(), b"two")

                store = DriveStore(endpoint, "kp-sync")
                for content in (b"old", b"new"):
                    events.clear()
                    source.write_bytes(content)
                    store.put("state.json", source)
                    if not exchange and content == b"new":
                        self.assertEqual(events.pop(0), "rename_exchange")
                    self.assertSettled(events)
                self.assertEqual(
                    (store.root / "state.json").read_bytes(), b"new"
                )
                name = "a" * 64 + ".kdbx"
                store.put(f"bases/{name}", source)
                for remove in (
                    lambda: store.delete_bases([name], Path()),
                    store.remove,
                ):
                    events.clear()
                    remove()
                    self.assertSettled(events)
                self.assertFalse(store.root.exists())

    def test_the_old_file_stays_if_the_new_one_may_not_be_written(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "new"
            source.write_bytes(b"new")
            folder = Path(temp) / "drive"
            folder.mkdir()
            endpoint = FileEndpoint("history", folder / "state.json")
            endpoint.path.write_bytes(b"old")
            endpoint.removable = True
            with (
                patch(
                    "kp_sync.endpoints.file.sync_filesystem",
                    side_effect=OSError(errno.EIO, "I/O error"),
                ),
                self.assertRaises(EndpointUnavailable),
            ):
                endpoint.store(source)
            self.assertEqual(
                {path.read_bytes() for path in folder.iterdir()},
                {b"old", b"new"},
            )

    def test_a_local_file_does_not_wait_for_its_filesystem(self):
        with (
            tempfile.TemporaryDirectory() as temp,
            patch("kp_sync.endpoints.file.sync_filesystem") as synced,
        ):
            source = Path(temp) / "new"
            source.write_bytes(b"one")
            endpoint = FileEndpoint("hub", Path(temp) / "hub.kdbx")
            endpoint.store_if_unchanged(source, None)
            endpoint.store(source)
            synced.assert_not_called()

    def test_sync_filesystem_calls_syncfs_and_reports_its_error(self):
        with tempfile.TemporaryDirectory() as temp:
            endpoint_file.sync_filesystem(temp)
            library = Mock()
            library.syncfs.return_value = -1
            with (
                patch.object(
                    endpoint_file.ctypes, "CDLL", lambda *a, **k: library
                ),
                self.assertRaises(OSError),
            ):
                endpoint_file.sync_filesystem(temp)
            with (
                patch.object(
                    endpoint_file.ctypes, "CDLL", lambda *a, **k: object()
                ),
                patch.object(endpoint_file.os, "sync") as everything,
            ):
                endpoint_file.sync_filesystem(temp)
            everything.assert_called_once_with()

    def test_drive_endpoint_rechecks_identity_before_replacement(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            mount = root / "mount"
            mount.mkdir()
            target = mount / "pass.kdbx"
            target.write_bytes(b"original")
            candidate = root / "candidate.kdbx"
            candidate.write_bytes(b"candidate")
            identities = iter(("SERIAL:1234-abcd", "OTHER:5678-efgh"))
            endpoint = DriveEndpoint(
                "pendrive",
                mount,
                "pass.kdbx",
                "SERIAL:1234-abcd",
                identity_resolver=lambda _mount: next(identities),
            )

            with self.assertRaises(EndpointChanged):
                endpoint.store_if_unchanged(
                    candidate,
                    hashlib.sha256(b"original").hexdigest(),
                )

            self.assertEqual(target.read_bytes(), b"original")


if __name__ == "__main__":
    unittest.main()
