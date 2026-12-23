# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Tests for decommissioning and re-enrolling key drives."""

import contextlib
import io
import json
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from kp_sync.config import load_config
from kp_sync.credentials import CredentialProvider
from kp_sync.drive_retire import (
    DriveRetireError,
    resolve,
    retire,
    retire_preview,
)
from kp_sync.drive_setup import setup
from kp_sync.drives import DriveEndpoint
from kp_sync.endpoints import FileEndpoint
from kp_sync.engine import SyncEngine, SyncError
from kp_sync.history import CopyRecord, sha256_file
from kp_sync.state import HistoryState, StateError, merge_states
from kp_sync.ui.base import UI
from kp_sync.ui.fake import FakeUI
from kp_sync.ui.none import NoneUI
from tests.fixtures import kdbx4_bytes
from tests.test_credentials import FakeKeyring
from tests.udevmon_fake import FakeUdevmon
from tests.udevmon_fake import action as udevmon_action
from tests.udevmon_fake import device as udevmon_device

DRIVE = "drive:SERIAL1:UUID-1"


class NotifyingUI(FakeUI):
    def notify(self, message):
        self.events.append(("notify", message))
        UI.notify(self, message)  # the real one logs the message


SHA_A = "a" * 64
SHA_B = "b" * 64
SHA_C = "c" * 64


class DriveMarkerStateTest(unittest.TestCase):
    def history(self):
        state = HistoryState()
        state.commit(SHA_A, (), "h", ("hub:h", DRIVE, "drive:S2:U2"), size=1)
        return state

    def test_decommission_suppresses_records_from_any_store(self):
        stale = self.history()
        marked = self.history()
        self.assertTrue(marked.mark_drive(DRIVE, "decommissioned", "h"))
        self.assertNotIn(DRIVE, marked.copies)
        # A newer record (another machine attached it meanwhile).
        newer = self.history()
        newer.generation = 50
        newer.copies[DRIVE] = CopyRecord(
            SHA_A, 50, "2027-01-01T00:00:00+00:00", "alpha"
        )
        for ordering in ((marked, stale, newer), (newer, stale, marked)):
            merged = merge_states(ordering)
            self.assertNotIn(DRIVE, merged.copies)
            self.assertIn("drive:S2:U2", merged.copies)
            self.assertEqual(merged.decommissioned(), {DRIVE})
            with self.assertRaisesRegex(StateError, "decommissioned drive"):
                merged.record_copies(SHA_A, [DRIVE], "h")
        self.assertFalse(marked.mark_drive(DRIVE, "decommissioned", "h"))

    def test_schema_three_only_while_markers_exist(self):
        plain = self.history()
        self.assertEqual(plain.to_dict()["schema_version"], 2)
        self.assertNotIn("drive_markers", plain.to_dict())
        plain.mark_drive(DRIVE, "decommissioned", "h", name="key-extra")
        payload = plain.to_dict()
        self.assertEqual(payload["schema_version"], 3)
        loaded = HistoryState.from_dict(json.loads(json.dumps(payload)))
        self.assertEqual(loaded.drive_markers, plain.drive_markers)
        self.assertEqual(loaded.drive_markers[DRIVE].name, "key-extra")
        with self.assertRaises(StateError):
            HistoryState.from_dict(payload | {"schema_version": 5})

    def test_enrolment_lifts_marker_but_keeps_old_records_hidden(self):
        stale = self.history()
        state = self.history()
        state.mark_drive(DRIVE, "decommissioned", "h")
        self.assertFalse(
            self.history().mark_drive(DRIVE, "enrolled", "h"),
            "enrolment without a marker records nothing",
        )
        self.assertTrue(state.mark_drive(DRIVE, "enrolled", "h"))
        merged = merge_states((stale, state))
        self.assertNotIn(DRIVE, merged.copies)
        self.assertEqual(merged.decommissioned(), set())
        merged.record_copies(SHA_A, [DRIVE], "h")
        again = merge_states((stale, merged))
        self.assertIn(DRIVE, again.copies)
        # A later decommission wins over the enrolment.
        self.assertTrue(again.mark_drive(DRIVE, "decommissioned", "h"))
        self.assertEqual(
            merge_states((state, again)).decommissioned(), {DRIVE}
        )

    def test_invalid_identity_is_rejected(self):
        state = HistoryState()
        for identity in ("session:x", "drive:", "drive:a/b:U", "drive:S"):
            with self.assertRaises(StateError):
                state.mark_drive(identity, "decommissioned", "h")


class DriveDecommissionEngineTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(
            patch.object(
                CredentialProvider, "_backend", return_value=FakeKeyring()
            )
        )
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.runtime = self.root / "runtime"
        self.runtime.mkdir()
        self.hub_path = self.root / "hub.kdbx"
        config_path = self.root / "config.toml"
        config_path.write_text(
            f"hub = {json.dumps(str(self.hub_path))}\n"
            f'key_file = {json.dumps(str(self.root / "test.keyx"))}\n'
            "[sync]\nlock_timeout = 1\nmax_restarts = 1\n",
            encoding="utf-8",
        )
        self.config = load_config(
            config_path,
            environ={
                "HOME": str(self.root),
                "XDG_RUNTIME_DIR": str(self.runtime),
            },
            hostname="test-host",
        )
        self.run_dir = self.runtime / "kp-sync"
        self.run_dir.mkdir(mode=0o700)
        self.enterContext(
            patch.dict("os.environ", {"XDG_RUNTIME_DIR": str(self.runtime)})
        )

    def engine(self, endpoints=(), ui=None):
        return SyncEngine(
            self.config,
            endpoints,
            run_directory=self.run_dir,
            baseline_stores=(),
            ui=ui or NoneUI(),
        )

    def seed(self, copies, *, branch=False):
        state = HistoryState()
        state.commit(SHA_A, (), "test-host", copies, size=1)
        if branch:
            state.commit(SHA_B, (SHA_A,), "test-host", ("hub:x",), size=1)
            state.commit(SHA_C, (SHA_A,), "test-host", (DRIVE,), size=1)
        state.save(self.run_dir / "state.json")

    def test_preview_changes_nothing_and_apply_commits(self):
        self.seed((DRIVE, "drive:S2:U2", "hub:test-host"))
        original = (self.run_dir / "state.json").read_bytes()
        engine = self.engine()
        preview = engine.drive_decommission_preview("SERIAL1:UUID-1")
        self.assertEqual(preview["blockers"], [])
        self.assertTrue(preview["first_drive_marker"])
        self.assertEqual(preview["record"]["version"], SHA_A)
        self.assertEqual((self.run_dir / "state.json").read_bytes(), original)
        result = engine.decommission_drive("SERIAL1:UUID-1", name="key")
        self.assertTrue(result["changed"])
        self.assertEqual(result["runtime_history"], "committed")
        state = HistoryState.load(self.run_dir / "state.json")
        self.assertNotIn(DRIVE, state.copies)
        self.assertEqual(state.drive_markers[DRIVE].name, "key")
        again = engine.decommission_drive(DRIVE)
        self.assertFalse(again["changed"])

    def test_blockers(self):
        self.seed((DRIVE, "hub:test-host"))
        engine = self.engine()
        with self.assertRaisesRegex(SyncError, "last key drive"):
            engine.decommission_drive(DRIVE)
        drives = self.run_dir / "drives"
        drives.mkdir()
        (drives / "SERIAL1:UUID-1.json").write_text("{}")
        (self.run_dir / "pending.json").write_text(
            '{"decisions": {"drive-history:SERIAL1:UUID-1": {}}}'
        )
        with self.assertRaisesRegex(SyncError, "attached") as caught:
            engine.decommission_drive(DRIVE, last_history_drive=True)
        self.assertIn("pending decision", str(caught.exception))
        (drives / "SERIAL1:UUID-1.json").unlink()
        (self.run_dir / "pending.json").unlink()
        engine.decommission_drive(DRIVE, last_history_drive=True)
        self.assertEqual(
            HistoryState.load(self.run_dir / "state.json").decommissioned(),
            {DRIVE},
        )

    def test_the_preview_can_leave_out_what_the_caller_solves(self):
        self.seed((DRIVE, "hub:test-host"))
        drives = self.run_dir / "drives"
        drives.mkdir()
        (drives / "SERIAL1:UUID-1.json").write_text("{}")

        def blockers(**options):
            preview = self.engine().drive_decommission_preview(
                DRIVE, **options
            )
            return " ".join(preview["blockers"])

        self.assertIn("attached", blockers())
        self.assertNotIn("attached", blockers(detaching=True))
        self.assertIn("last key drive", blockers(detaching=True))
        self.assertEqual(blockers(detaching=True, last_history_drive=True), "")

    def test_unmerged_branch_blocks(self):
        self.seed(("hub:test-host", "drive:S2:U2"), branch=True)
        with self.assertRaisesRegex(SyncError, "not held or merged"):
            self.engine().decommission_drive(DRIVE)

    def test_a_session_does_not_count_as_a_copy(self):
        state = HistoryState()
        state.commit(SHA_A, (), "test-host", ("drive:S2:U2",), size=1)
        state.commit(
            SHA_B, (SHA_A,), "test-host", (DRIVE, "session:r:aa"), size=1
        )
        state.save(self.run_dir / "state.json")
        with self.assertRaisesRegex(SyncError, "not held or merged"):
            self.engine().decommission_drive(DRIVE)

    def test_only_this_machines_hub_counts_as_a_copy(self):
        # Another one may be this hub's own under an earlier identity.
        state = HistoryState()
        state.commit(SHA_A, (), "test-host", ("drive:S2:U2",), size=1)
        state.commit(SHA_B, (SHA_A,), "test-host", (DRIVE, "hub:x"), size=1)
        state.save(self.run_dir / "state.json")
        with self.assertRaisesRegex(SyncError, "not held or merged"):
            self.engine().decommission_drive(DRIVE)
        state.record_copies(SHA_B, ("hub:test-host",), "test-host")
        state.save(self.run_dir / "state.json")
        self.assertTrue(self.engine().decommission_drive(DRIVE)["changed"])

    def test_attached_decommissioned_drive_is_left_untouched(self):
        data = kdbx4_bytes(b"current" * 100)
        self.hub_path.write_bytes(data)
        sha, size = sha256_file(str(self.hub_path))
        other = self.root / "other.kdbx"
        other.write_bytes(data)
        state = HistoryState()
        state.commit(
            sha, (), "test-host", ("hub:test-host", "file:o"), size=size
        )
        state.mark_drive(DRIVE, "decommissioned", "beta")
        state.save(self.run_dir / "state.json")
        mount = self.root / "drive"
        mount.mkdir()

        def drive():
            return DriveEndpoint(
                "pendrive",
                mount,
                "pass.kdbx",
                "SERIAL1:UUID-1",
                identity_resolver=lambda _: "SERIAL1:UUID-1",
            )

        from kp_sync import log

        saved = log.settings()
        self.addCleanup(log.restore_settings, saved)
        log.configure(environ={})
        ui = NotifyingUI()
        endpoints = (FileEndpoint("o", other, identity="file:o"),)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = self.engine((*endpoints, drive()), ui).sync()
        log.restore_settings(saved)
        self.assertEqual(stderr.getvalue().count("is decommissioned"), 1)
        self.assertEqual(result.action, "unchanged")
        self.assertEqual(list(mount.iterdir()), [])
        notices = [event for event in ui.events if event[0] == "notify"]
        self.assertEqual(len(notices), 1)
        self.assertIn("decommissioned", notices[0][1])
        second = NotifyingUI()
        self.engine((*endpoints, drive()), second).sync()
        self.assertFalse([e for e in second.events if e[0] == "notify"])
        self.assertNotIn(
            DRIVE, HistoryState.load(self.run_dir / "state.json").copies
        )

        self.assertTrue(self.engine().enrol_drive("SERIAL1:UUID-1")["changed"])
        self.engine((*endpoints, drive())).sync()
        self.assertEqual(sha256_file(str(mount / "pass.kdbx"))[0], sha)
        self.assertIn(
            DRIVE, HistoryState.load(self.run_dir / "state.json").copies
        )

    def test_marker_learned_during_the_run_still_excludes_the_drive(self):
        data = kdbx4_bytes(b"current" * 100)
        self.hub_path.write_bytes(data)
        sha, size = sha256_file(str(self.hub_path))
        state = HistoryState()
        state.commit(sha, (), "test-host", ("hub:test-host",), size=size)
        state.save(self.run_dir / "state.json")
        mount = self.root / "drive"
        mount.mkdir()
        stale = mount / "pass.kdbx"
        stale.write_bytes(kdbx4_bytes(b"old" * 100))
        before = stale.read_bytes()
        engine = self.engine(
            (
                DriveEndpoint(
                    "pendrive",
                    mount,
                    "pass.kdbx",
                    "SERIAL1:UUID-1",
                    identity_resolver=lambda _: "SERIAL1:UUID-1",
                ),
            )
        )
        # Another machine's marker arrives after the engine was built.
        state.mark_drive(DRIVE, "decommissioned", "alpha")
        state.save(self.run_dir / "state.json")
        result = engine.sync()
        self.assertNotIn(DRIVE, result.classifications)
        self.assertEqual(stale.read_bytes(), before)


class DriveRetireCommandTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.environ = {
            "HOME": str(self.home),
            "XDG_RUNTIME_DIR": str(self.home / "run"),
        }
        profiles = self.home / ".config" / "kp-sync"
        profiles.mkdir(parents=True)
        (profiles / "beta.toml").write_text(
            f'hub = "{self.home}/hub/pass.kdbx"\n'
            "hub_persistent = true\nrequire_encrypted = false\n"
            '[[endpoints]]\nname = "pendrive"\ntype = "file"\n'
            'source = "runtime"\n'
            '[drives]\ndirectory = "kp"\n'
            "[drives.aliases]\n"
            '"SERIAL1:UUID-1" = "Extra"\n'
            '"SERIAL2:UUID-2" = "Twin"\n'
            '"SERIAL3:UUID-3" = "Twin"\n'
        )
        self.config = load_config(profile="beta", environ=self.environ)
        self.udevmon = FakeUdevmon()

    def test_resolution(self):
        loose = udevmon_device("loose", "SERIAL9", "x")
        loose["match"] = {"drive_serial": "SERIAL9"}
        self.udevmon.devices = [
            udevmon_device(
                "key-extra", "SERIAL1", "UUID-1", tags=("keepass", "rclone")
            ),
            loose,
        ]

        def resolved(name):
            return resolve(self.config, name, runner=self.udevmon)

        for name in ("key-extra", "Extra", "SERIAL1:UUID-1", DRIVE):
            found = resolved(name)
            self.assertEqual(found.identity, "SERIAL1:UUID-1")
            self.assertEqual(found.device, "key-extra")
        with self.assertRaisesRegex(DriveRetireError, "both"):
            resolved("loose")
        self.udevmon.devices.append(
            udevmon_device("colon", "_VENDOR_USB-0:0", "UUID-5")
        )
        found = resolved("colon")
        self.assertEqual(found.identity, "_VENDOR_USB-0%3A0:UUID-5")
        self.assertEqual(found.device, "colon")
        self.assertEqual(resolved("_VENDOR_USB-0%3A0:UUID-5").device, "colon")
        with self.assertRaisesRegex(DriveRetireError, "several"):
            resolved("Twin")
        with self.assertRaisesRegex(DriveRetireError, "not a udevmon"):
            resolved("nothing")
        with self.assertRaisesRegex(DriveRetireError, "%XX: _V-0%3A0:U-9"):
            resolved("_V-0:0:U-9")
        self.assertIsNone(resolved("SERIAL7:UUID-7").device)

    def test_the_named_or_changeable_device_is_chosen(self):
        self.udevmon.devices = [
            udevmon_device("by-hand", "SERIAL1", "UUID-1", dropin=None),
            udevmon_device("ours", "SERIAL1", "UUID-1"),
        ]
        for name, device in (
            ("ours", "ours"),
            ("by-hand", "by-hand"),
            ("Extra", "ours"),
        ):
            with self.subTest(name=name):
                found = resolve(self.config, name, runner=self.udevmon)
                self.assertEqual(found.device, device)

    def test_the_command_to_apply_can_be_pasted(self):
        profile = self.home / ".config" / "kp-sync" / "beta.toml"
        profile.write_text(profile.read_text().replace("Extra", "My Drive"))
        config = load_config(profile="beta", environ=self.environ)
        lines = []
        status = retire(
            config,
            self.FakeEngine(),
            "My Drive",
            runner=self.udevmon,
            out=lines.append,
        )
        self.assertEqual(status, 0)
        command = lines[-1].partition("To apply: ")[2]
        self.assertEqual(
            shlex.split(command),
            [
                "kp-sync",
                "drive-retire",
                "My Drive",
                "--confirm",
                "SERIAL1:UUID-1",
            ],
        )

    def test_udevmon_missing_or_too_old(self):
        self.udevmon.installed = False
        found = resolve(self.config, "Extra", runner=self.udevmon)
        self.assertEqual(
            (found.identity, found.device), ("SERIAL1:UUID-1", None)
        )
        self.assertTrue(found.no_udevmon)
        self.udevmon.installed = True
        self.udevmon.json_version = False
        self.udevmon.version = "0.8.0"
        with self.assertRaisesRegex(DriveRetireError, "0.9.0.*found 0.8.0"):
            resolve(self.config, "Extra", runner=self.udevmon)

    class FakeEngine:
        def __init__(self, blockers=()):
            self.blockers = list(blockers)
            self.applied = []

        def report(self):
            return {
                "identity": DRIVE,
                "record": None,
                "marker": None,
                "first_drive_marker": True,
                "blockers": self.blockers,
                "shared_stores": {"cloud": "awaiting publication"},
            }

        def drive_decommission_preview(self, identity):
            return self.report()

        def decommission_drive(self, identity, **kwargs):
            self.applied.append((identity, kwargs))
            return self.report() | {
                "changed": True,
                "runtime_history": "committed",
                "shared_stores": {"cloud": "published"},
                "publication_error": None,
            }

    def run_retire(self, engine, drive="key-extra", **kwargs):
        lines = []
        status = retire(
            self.config,
            engine,
            drive,
            runner=self.udevmon,
            out=lines.append,
            **kwargs,
        )
        return status, "\n".join(lines)

    def test_preview_apply_and_device_handling(self):
        self.udevmon.devices = [
            udevmon_device(
                "key-extra",
                "SERIAL1",
                "UUID-1",
                tags=("keepass-kp-test", "rclone", "backup"),
            )
        ]
        engine = self.FakeEngine()
        status, text = self.run_retire(engine)
        self.assertEqual(status, 0)
        self.assertIn("--confirm SERIAL1:UUID-1", text)
        self.assertIn("schema 3", text)
        self.assertIn("rclone tag stops too", text)
        self.assertIn("other tags stop too: backup.", text)
        # The preview shows udevmon's own diff and changes nothing.
        self.assertIn("-[devices.x]", text)
        self.assertIn(
            ["devices", "remove", "key-extra", "--dry-run"],
            self.udevmon.udevmon_calls(),
        )
        self.assertEqual(self.udevmon.edits(), [])
        self.assertEqual(engine.applied, [])
        with self.assertRaisesRegex(DriveRetireError, "exactly"):
            self.run_retire(engine, confirm="SERIAL1:UUID-2")
        self.assertEqual(engine.applied, [])

        status, text = self.run_retire(engine, confirm="SERIAL1:UUID-1")
        self.assertEqual(status, 0)
        self.assertEqual(engine.applied[0][1]["name"], "key-extra")
        self.assertEqual(
            self.udevmon.edits(), [["devices", "remove", "key-extra"]]
        )
        self.assertIn("remove kp/pass.kdbx, the kp-sync/ history", text)
        self.udevmon.calls.clear()
        self.run_retire(engine, confirm="SERIAL1:UUID-1", keep_device=True)
        self.assertEqual(
            self.udevmon.edits(), [["devices", "ignore", "key-extra"]]
        )

    def test_the_json_preview_is_the_preview_as_data(self):
        self.udevmon.devices = [
            udevmon_device(
                "key-extra", "SERIAL1", "UUID-1", tags=("keepass", "rclone")
            )
        ]
        engine = self.FakeEngine(["it is attached"])
        data = retire_preview(
            self.config, engine, "key-extra", runner=self.udevmon
        )
        self.assertEqual(json.loads(json.dumps(data)), data)
        self.assertEqual(data["identity"], "SERIAL1:UUID-1")
        self.assertEqual(data["blockers"], ["it is attached"])
        self.assertTrue(data["first_drive_marker"])
        self.assertEqual(
            data["shared_stores"], {"cloud": "awaiting publication"}
        )
        self.assertEqual(
            data["device"],
            {
                "name": "key-extra",
                "udevmon_installed": True,
                "in_drop_in": True,
                "change": ["devices", "remove", "key-extra"],
            },
        )
        self.assertIn("rclone tag stops too", " ".join(data["device_lines"]))
        kept = retire_preview(
            self.config,
            engine,
            "key-extra",
            keep_device=True,
            runner=self.udevmon,
        )
        self.assertEqual(
            kept["device"]["change"], ["devices", "ignore", "key-extra"]
        )
        # Nothing changed: no udevmon edit, no history marker.
        self.assertEqual(self.udevmon.edits(), [])
        self.assertEqual(engine.applied, [])

    def test_failed_device_change_says_the_marker_is_committed(self):
        self.udevmon.devices = [
            udevmon_device("key-extra", "SERIAL1", "UUID-1")
        ]
        self.udevmon.edit_status = 1
        with self.assertRaisesRegex(DriveRetireError, "already committed"):
            self.run_retire(self.FakeEngine(), confirm="SERIAL1:UUID-1")

    def test_blocked_preview_and_foreign_device_file(self):
        self.udevmon.devices = [
            udevmon_device("key-extra", "SERIAL1", "UUID-1", dropin=None)
        ]
        status, text = self.run_retire(self.FakeEngine(["it is attached"]))
        self.assertEqual(status, 1)
        self.assertIn("Blocked: it is attached.", text)
        status, text = self.run_retire(
            self.FakeEngine(), confirm="SERIAL1:UUID-1"
        )
        self.assertEqual(status, 0)
        self.assertEqual(self.udevmon.edits(), [])
        self.assertIn("not kp-sync's drop-in", text)

    def test_drive_setup_enables_ignored_device_and_enrols_first(self):
        program = "/opt/kp/bin/kp-sync"
        run = [program, "--profile", "beta", "drive-sync"]
        self.udevmon.devices = [
            udevmon_device("key-extra", "SERIAL1", "UUID-1", status="ignored")
        ]
        self.udevmon.actions = [
            udevmon_action("a", run + ["up"]),
            udevmon_action("b", run + ["down"]),
        ]
        mount = self.home / "media"
        mount.mkdir()
        self.udevmon.identity[str(mount.resolve())] = ("SERIAL1", "UUID-1")
        order = []

        def enrol(identity):
            order.append(("enrol", identity, list(self.udevmon.edits())))
            return {"changed": True}

        lines = []
        setup(
            self.config,
            mount,
            "key-extra",
            runner=self.udevmon,
            identify=lambda _: "SERIAL1:UUID-1",
            out=lines.append,
            enrol=enrol,
            executable=program,
        )
        self.assertEqual(order, [("enrol", "SERIAL1:UUID-1", [])])
        self.assertEqual(
            [steps for steps, dry in self.udevmon.applied],
            [[["devices", "enable", "key-extra"]]],
        )
        self.assertEqual(
            self.udevmon.edits(),
            [["apply"], ["trigger", "key-extra", "--wait", "--json"]],
        )
        self.assertIn("enrolled again", "\n".join(lines))


if __name__ == "__main__":
    unittest.main()
