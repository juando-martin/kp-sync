# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Readable conflict labels: entry titles, group paths, field names.

Labels are display only: the IDs that choices, pending decisions and
``resolve`` use stay ``KIND:UUID:KEY``. Labels are never masked, so a
protected title must not reach one.
"""

import shutil
import tempfile
import unittest
from pathlib import Path

from pykeepass import PyKeePass

from kp_sync.merge import merge_databases, merge_restore, merge_unknown_copy
from kp_sync.ui.fake import FakeUI
from tests.fixtures import create_database

PASSWORD = "test-password"
TITLE = "Mail: personal"


class ReviewLabelTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.base = self.root / "base.kdbx"
        self.hub = self.root / "hub.kdbx"
        self.other = self.root / "other.kdbx"
        create_database(str(self.base), password=PASSWORD)
        database = PyKeePass(str(self.base), password=PASSWORD)
        work = database.add_group(database.root_group, "Work")
        database.add_group(work, "Archive")
        database.add_group(database.root_group, "Home")
        entry = database.add_entry(
            work, TITLE, "user", "initial-password", url="https://a.test"
        )
        self.identifier = entry.uuid.hex
        self.root_name = database.root_group.name
        database.save()
        shutil.copyfile(self.base, self.hub)
        shutil.copyfile(self.base, self.other)

    def edit(self, path, change):
        database = PyKeePass(str(path), password=PASSWORD)
        change(database, database.find_entries(title=TITLE, first=True))
        database.save()

    def protect_title(self, database, entry):
        entry._element.find("String[Key='Title']/Value").set(
            "Protected", "True"
        )

    def merge(self, choices=None):
        return merge_databases(
            self.base,
            self.hub,
            self.other,
            self.root / "merged.kdbx",
            password=PASSWORD,
            ui=FakeUI(),
            choices=choices,
        )

    def both_sides(self, hub_change, other_change):
        self.edit(self.hub, hub_change)
        self.edit(self.other, other_change)

    def test_rows_name_the_entry_its_group_and_the_field(self):
        def side(name):
            def change(database, entry):
                entry.url = f"https://{name}.test"
                entry.notes = f"{name} notes"
                entry.set_custom_property("Extra", name)

            return change

        self.both_sides(side("hub"), side("other"))
        outcome = self.merge()

        self.assertFalse(outcome.merged)
        rows = {item["id"]: item for item in outcome.conflicts}
        prefix = f"entry:{self.identifier}:"
        self.assertEqual(
            set(rows),
            {
                prefix + key
                for key in ("String:URL", "String:Notes", "String:Extra")
            },
        )
        where = f"{TITLE} ({self.identifier[:8]}) in {self.root_name}/Work"
        self.assertEqual(
            {(row["where"], row["field"]) for row in rows.values()},
            {
                (where, "URL"),
                (where, "Notes"),
                (where, "Attribute Extra"),
            },
        )
        self.assertEqual(rows[prefix + "String:URL"]["label"], f"{where}: URL")
        # Choices still use the IDs.
        answer = self.merge({identifier: "other" for identifier in rows})
        self.assertTrue(answer.merged)
        merged = PyKeePass(str(self.root / "merged.kdbx"), password=PASSWORD)
        entry = merged.find_entries(title=TITLE, first=True)
        self.assertEqual(entry.url, "https://other.test")

    def test_a_protected_title_never_reaches_a_label(self):
        def side(name):
            def change(database, entry):
                self.protect_title(database, entry)
                entry.url = f"https://{name}.test"

            return change

        self.both_sides(side("hub"), side("other"))
        (row,) = self.merge().conflicts

        self.assertIn("(protected title)", row["where"])
        for text in (row["where"], row["label"], row["field"]):
            self.assertNotIn("Mail", text)

    def test_a_database_protecting_titles_hides_them_too(self):
        def side(name):
            def change(database, entry):
                protection = database.tree.find("Meta/MemoryProtection")
                protection.find("ProtectTitle").text = "True"
                entry.url = f"https://{name}.test"

            return change

        self.both_sides(side("hub"), side("other"))
        (row,) = self.merge().conflicts

        self.assertIn("(protected title)", row["label"])
        self.assertNotIn("Mail", row["label"])

    def test_a_location_conflict_shows_group_paths(self):
        def move(group_path):
            def change(database, entry):
                group = database.find_groups(path=group_path)
                database.move_entry(entry, group)

            return change

        self.both_sides(move(["Work", "Archive"]), move(["Home"]))
        rows = {
            item["field"]: item
            for item in self.merge().conflicts
            if item["id"].endswith(":location")
        }

        row = rows["Location"]
        self.assertEqual(row["hub"], f"{self.root_name}/Work/Archive")
        self.assertEqual(row["other"], f"{self.root_name}/Home")
        self.assertEqual(row["base"], f"{self.root_name}/Work")

    def protected_newer_copy(self):
        def change(database, entry):
            self.protect_title(database, entry)
            entry.url = "https://newer.test"

        self.edit(self.other, change)

    def assert_titled_and_hidden(self, rows, prefix=""):
        self.assertTrue(rows)
        for row in rows:
            self.assertNotIn("Mail", row["label"])
            self.assertIn("(protected title)", row["where"])
            self.assertEqual(
                row["label"], f"{prefix}{row['where']}: {row['field']}"
            )

    def test_unknown_copy_labels_hide_a_protected_title(self):
        self.protected_newer_copy()
        outcome = merge_unknown_copy(
            self.hub,
            self.other,
            self.root / "unknown.kdbx",
            password=PASSWORD,
            ui=FakeUI(),
            force_review=True,
        )
        self.assert_titled_and_hidden(outcome.conflicts)

    def test_restore_labels_hide_a_protected_title(self):
        self.protected_newer_copy()
        changed = merge_restore(
            self.hub,
            self.other,
            self.root / "restored.kdbx",
            password=PASSWORD,
            ui=FakeUI(),
        )
        self.assert_titled_and_hidden(changed.conflicts, "Restore ")

        # An entry deleted since: restoring it is one whole-entry row.
        hub = PyKeePass(str(self.hub), password=PASSWORD)
        hub.delete_entry(hub.find_entries(title=TITLE, first=True))
        hub.save()
        deleted = merge_restore(
            self.hub,
            self.other,
            self.root / "restored.kdbx",
            password=PASSWORD,
            ui=FakeUI(),
        )
        self.assert_titled_and_hidden(deleted.conflicts, "Restore ")
        self.assertIn(
            "Whole entry", {row["field"] for row in deleted.conflicts}
        )


if __name__ == "__main__":
    unittest.main()
