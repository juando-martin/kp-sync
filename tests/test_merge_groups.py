# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Deleting a group deletes only what is deleted itself."""

import base64
import shutil
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from lxml import etree
from pykeepass import PyKeePass

from kp_sync.merge import (
    check_foreign_descent,
    filter_foreign_stale_cache,
    merge_databases,
)
from kp_sync.verify import verify_candidate
from tests.fixtures import create_database

PASSWORD = "test-password"
# Fixed: equal times must not depend on a second passing.
NOW = datetime.now(timezone.utc).replace(microsecond=0)


def ago(hours):
    return NOW - timedelta(hours=hours)


def stamp(database, item, modified, moved=None):
    times = item._element.find("Times")
    times.find("LastModificationTime").text = database._encode_time(modified)
    location = times.find("LocationChanged")
    if location is None:
        location = etree.SubElement(times, "LocationChanged")
    location.text = database._encode_time(moved or modified)


def entry(database, title):
    return database.find_entries(title=title, first=True)


def group(database, name):
    return database.find_groups(name=name, first=True)


def add(database, parent, title, hours=10):
    item = database.add_entry(group(database, parent), title, "u", "p")
    stamp(database, item, ago(hours))


def edit(database, title, password, hours):
    item = entry(database, title)
    item.password = password
    stamp(database, item, ago(hours), ago(10))


def move(database, title, parent, hours):
    item = entry(database, title)
    database.move_entry(item, group(database, parent))
    stamp(database, item, ago(10), ago(hours))


def move_group(database, name, parent, hours):
    item = group(database, name)
    database.move_group(item, group(database, parent))
    stamp(database, item, ago(10), ago(hours))


def delete(database, item, hours):
    """Delete an item, recording only that item."""
    root = database.tree.find("Root")
    deleted = root.find("DeletedObjects")
    if deleted is None:
        deleted = etree.SubElement(root, "DeletedObjects")
    record = etree.SubElement(deleted, "DeletedObject")
    identifier = item._element.findtext("UUID")
    etree.SubElement(record, "UUID").text = identifier
    etree.SubElement(record, "DeletionTime").text = database._encode_time(
        ago(hours)
    )
    item._element.getparent().remove(item._element)


def set_bin(database, name):
    database.tree.find("./Meta/RecycleBinUUID").text = (
        group(database, name)._element.findtext("UUID")
        if name
        else base64.b64encode(bytes(16)).decode()
    )


def bin_name(database):
    """Name of the group the database uses as its recycle bin."""
    encoded = database.tree.findtext("./Meta/RecycleBinUUID")
    return next(
        (
            item.name
            for item in database.groups
            if item._element.findtext("UUID") == encoded
        ),
        None,
    )


def is_deleted(database, name):
    """Return whether a live group has a deletion record."""
    encoded = group(database, name)._element.findtext("UUID")
    return encoded in {
        item.findtext("UUID") for item in database.tree.iter("DeletedObject")
    }


class GroupCase(unittest.TestCase):
    # Without a bin by default: what a merge drops is gone.
    recycle = "False"

    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def path(self, name):
        return self.directory / f"{name}.kdbx"

    def change(self, name, action):
        database = self.open(name)
        action(database)
        database.save()

    def open(self, name):
        return PyKeePass(str(self.path(name)), password=PASSWORD)

    def base(self, tree):
        """Create the base: ``{group: (parent, [entries])}``."""
        create_database(str(self.path("base")), password=PASSWORD)
        database = self.open("base")
        database.tree.find("./Meta/RecycleBinEnabled").text = self.recycle
        for name, (parent, titles) in tree.items():
            created = database.add_group(
                group(database, parent) if parent else database.root_group,
                name,
            )
            stamp(database, created, ago(10))
            for title in titles:
                add(database, name, title)
        database.save()
        for name in ("hub", "other", "recorded", "phone"):
            shutil.copyfile(self.path("base"), self.path(name))

    def tree(self, name):
        database = self.open(name)
        return {item.title: item.group.name for item in database.entries}

    def parents(self, name):
        return {
            item.name: item.parentgroup.name
            for item in self.open(name).groups
            if item.parentgroup is not None
        }

    def merge(self, first=None, **choices):
        """Merge; choices by kind (``entry``/``group``)."""

        def run(selected):
            return merge_databases(
                self.path("base"),
                self.path("hub"),
                self.path("other"),
                self.path("out"),
                password=PASSWORD,
                choices=selected,
            )

        result = run(first or {})
        if result.unresolved:
            result = run(
                {
                    item: choices[item.split(":")[0]]
                    for item in result.unresolved
                }
            )
        self.assertTrue(result.merged, result.unresolved)
        verify_candidate(
            self.path("out"),
            password=PASSWORD,
            require_keepassxc=shutil.which("keepassxc-cli") is not None,
        )
        return result


class MergeGroupTest(GroupCase):
    def test_entry_moved_into_a_group_the_other_side_deleted(self):
        self.base({"A": (None, ["E"]), "P": (None, []), "G": ("P", [])})
        self.change("hub", lambda db: move(db, "E", "G", 3))
        self.change("other", lambda db: delete(db, group(db, "G"), 2))
        self.merge(group="other")
        self.assertEqual(self.tree("out"), {"E": "P"})
        self.merge(group="hub")
        self.assertEqual(self.tree("out"), {"E": "G"})

    def test_either_side_may_be_the_one_that_moved(self):
        self.base({"A": (None, ["E"]), "P": (None, []), "G": ("P", [])})
        self.change("other", lambda db: move(db, "E", "G", 3))
        self.change("hub", lambda db: delete(db, group(db, "G"), 2))
        self.merge(group="hub")
        self.assertEqual(self.tree("out"), {"E": "P"})

    def test_entry_kept_explicitly_while_its_group_is_deleted(self):
        self.base({"G": (None, ["E", "F"])})

        def hub(db):
            edit(db, "E", "new", 3)
            group(db, "G").notes = "changed"

        def other(db):
            for title in ("E", "F"):
                delete(db, entry(db, title), 2)
            delete(db, group(db, "G"), 2)

        self.change("hub", hub)
        self.change("other", other)
        self.merge(entry="hub", group="other")
        # F, deleted and unchanged, stays deleted.
        self.assertEqual(self.tree("out"), {"E": "Root"})
        self.assertEqual(entry(self.open("out"), "E").password, "new")
        self.merge(entry="other", group="other")
        self.assertEqual(self.tree("out"), {})

    def test_new_entry_and_subgroup_in_a_deleted_group(self):
        self.base({"P": (None, []), "G": ("P", [])})

        def hub(db):
            add(db, "G", "N", 3)
            created = db.add_group(group(db, "G"), "S")
            stamp(db, created, ago(3))
            add(db, "S", "M", 3)

        self.change("hub", hub)
        self.change("other", lambda db: delete(db, group(db, "G"), 2))
        self.merge(group="other")
        self.assertEqual(self.tree("out"), {"N": "P", "M": "S"})
        self.assertEqual(self.parents("out"), {"P": "Root", "S": "P"})

    def test_several_levels_deleted(self):
        self.base(
            {"A": (None, ["E"]), "P": (None, []), "Q": ("P", [])}
            | {"G": ("Q", [])}
        )
        self.change("hub", lambda db: move(db, "E", "G", 3))

        def other(db):
            delete(db, group(db, "G"), 2)
            delete(db, group(db, "Q"), 2)

        self.change("other", other)
        self.merge(group="other")
        self.assertEqual(self.tree("out"), {"E": "P"})

    def test_reattached_group_makes_no_cycle(self):
        # Hub: S under G under Q. Other: G deleted, Q moved into S.
        self.base({"Q": (None, []), "S": (None, ["E"]), "G": ("Q", [])})
        self.change("hub", lambda db: move_group(db, "S", "G", 3))

        def other(db):
            delete(db, group(db, "G"), 2)
            move_group(db, "Q", "S", 2)

        self.change("other", other)
        # The answer to G's deletion also removes the cycle.
        self.merge(group="other")
        self.assertEqual(self.tree("out"), {"E": "S"})
        self.assertEqual(self.parents("out"), {"S": "Root", "Q": "S"})

    def with_bin(self):
        self.base({"A": (None, ["E"]), "Bin": (None, []), "Sub": ("Bin", [])})
        for name in ("base", "hub", "other"):
            self.change(name, lambda db: set_bin(db, "Bin"))

    def crossed(self):
        """Each side moved one group into the other."""
        self.base({"A": (None, ["E"]), "B": (None, ["F"]), "C": (None, [])})
        self.change("hub", lambda db: move_group(db, "A", "B", 3))
        self.change("other", lambda db: move_group(db, "B", "A", 2))
        base = self.open("base")
        return [
            f"group:{group(base, name).uuid.hex}:location" for name in "AB"
        ]

    def test_groups_moved_into_each_other_are_reviewed(self):
        ids = self.crossed()
        result = merge_databases(
            self.path("base"),
            self.path("hub"),
            self.path("other"),
            self.path("out"),
            password=PASSWORD,
        )
        self.assertFalse(result.merged)
        self.assertEqual(set(result.unresolved), set(ids))
        self.assertEqual(len(result.conflicts), 2)
        for first, second, expected in (
            ("hub", "hub", ("B", "Root")),
            ("other", "other", ("Root", "A")),
            ("other", "hub", ("Root", "Root")),
            ("base", "base", ("Root", "Root")),
            # Answers that are still a cycle: the hub's locations.
            ("hub", "other", ("B", "Root")),
        ):
            with self.subTest(first=first, second=second):
                self.merge(first=dict(zip(ids, (first, second))))
                parents = self.parents("out")
                self.assertEqual((parents["A"], parents["B"]), expected)
                self.assertEqual(self.tree("out"), {"E": "A", "F": "B"})

    def test_a_cycle_through_the_hubs_new_group(self):
        self.base({"A": (None, ["a"]), "B": (None, ["b"])})

        def hub(db):
            stamp(db, db.add_group(group(db, "B"), "N"), ago(3))
            move_group(db, "A", "N", 3)

        self.change("hub", hub)
        self.change("other", lambda db: move_group(db, "B", "A", 2))
        for choice, expected in (
            ("hub", {"A": "N", "B": "Root", "N": "B"}),
            ("other", {"A": "Root", "B": "A", "N": "B"}),
        ):
            result = self.merge(group=choice)
            self.assertEqual(len(result.conflicts), 2)
            self.assertEqual(self.parents("out"), expected)

    def test_a_longer_cycle_is_reviewed(self):
        self.base({name: (None, [name.lower()]) for name in "ABC"})

        def hub(db):
            move_group(db, "A", "B", 3)
            move_group(db, "B", "C", 3)

        self.change("hub", hub)
        self.change("other", lambda db: move_group(db, "C", "A", 2))
        self.merge(group="other")
        self.assertEqual(
            self.parents("out"), {"A": "Root", "B": "Root", "C": "A"}
        )
        self.merge(group="hub")
        self.assertEqual(
            self.parents("out"), {"A": "B", "B": "C", "C": "Root"}
        )

    def test_only_moved_groups_of_a_cycle_are_reviewed(self):
        self.base({"A": (None, []), "C": (None, []), "B": ("C", [])})
        self.change("hub", lambda db: move_group(db, "A", "B", 3))
        self.change("other", lambda db: move_group(db, "C", "A", 2))
        for choice, expected in (
            ("hub", {"A": "B", "B": "C", "C": "Root"}),
            ("other", {"A": "Root", "B": "C", "C": "A"}),
        ):
            result = self.merge(group=choice)
            base = self.open("base")
            self.assertEqual(
                {item["id"] for item in result.conflicts},
                {
                    f"group:{group(base, name).uuid.hex}:location"
                    for name in "AC"
                },
            )
            self.assertEqual(self.parents("out"), expected)
            # The answers are newer than both copies; B was not moved.
            out = self.open("out")
            for name, recent in (("A", True), ("B", False), ("C", True)):
                moved = out._decode_time(
                    group(out, name)._element.findtext("Times/LocationChanged")
                )
                self.assertIs(moved > ago(1), recent, name)

    def test_a_cycle_through_a_new_group(self):
        self.base({"A": (None, ["a"]), "B": (None, ["b"])})
        self.change("hub", lambda db: move_group(db, "A", "B", 3))

        def other(db):
            stamp(db, db.add_group(group(db, "A"), "N"), ago(2))
            move_group(db, "B", "N", 2)

        self.change("other", other)
        for choice, expected in (
            ("hub", {"A": "B", "B": "Root", "N": "A"}),
            ("other", {"A": "Root", "B": "N", "N": "A"}),
        ):
            self.merge(group=choice)
            self.assertEqual(self.parents("out"), expected)
            self.assertEqual(self.tree("out"), {"a": "A", "b": "B"})

    def test_recycled_entry_does_not_leave_a_deleted_bin(self):
        self.with_bin()
        for target in ("Bin", "Sub"):
            for clear in (False, True):
                for recycler, remover in (("hub", "other"), ("other", "hub")):
                    with self.subTest(
                        target=target, clear=clear, recycler=recycler
                    ):
                        self.recycled(target, clear, recycler, remover)

    def recycled(self, target, clear, recycler, remover):
        for name in ("hub", "other"):
            shutil.copyfile(self.path("base"), self.path(name))
        self.change(recycler, lambda db: move(db, "E", target, 3))

        def remove(db):
            delete(db, group(db, "Bin"), 2)
            if clear:
                set_bin(db, None)

        self.change(remover, remove)
        self.merge(group=remover)
        self.assertEqual(self.tree("out"), {"E": "Bin"})
        self.assertEqual(self.parents("out"), {"A": "Root", "Bin": "Root"})
        out = self.open("out")
        self.assertEqual(bin_name(out), "Bin")
        self.assertFalse(is_deleted(out, "Bin"))
        # A later save from the remover's cache removes the same bin.
        options = {
            "password": PASSWORD,
            "key_file": None,
            "recorded_at": ago(1).isoformat(),
        }
        paths = (self.path("out"), self.path(remover))
        self.assertFalse(check_foreign_descent(*paths, **options).descends)
        filter_foreign_stale_cache(
            *paths, self.path("filtered"), allow_clock_skew=True, **options
        )
        self.assertEqual(self.tree("filtered"), {"E": "Bin"})

    def test_a_kept_bin_joins_the_new_one(self):
        self.with_bin()
        self.change("other", lambda db: move(db, "E", "Bin", 3))

        def hub(db):
            delete(db, group(db, "Bin"), 2)
            stamp(db, db.add_group(db.root_group, "Bin2"), ago(1))
            set_bin(db, "Bin2")

        self.change("hub", hub)
        self.merge(group="hub")
        self.assertEqual(self.tree("out"), {"E": "Bin2"})
        self.assertEqual(self.parents("out"), {"A": "Root", "Bin2": "Root"})
        self.assertEqual(bin_name(self.open("out")), "Bin2")

    def test_changing_the_bin_never_recycles_the_old_one(self):
        self.with_bin()

        def other(db):
            stamp(db, db.add_group(db.root_group, "Bin2"), ago(1))
            set_bin(db, "Bin2")
            move(db, "E", "Bin", 1)

        self.change("other", other)
        self.change("hub", lambda db: add(db, "A", "F", 1))
        self.merge()
        self.assertEqual(self.tree("out"), {"E": "Bin", "F": "A"})
        self.assertEqual(self.parents("out")["Bin"], "Root")

    def test_a_group_that_is_no_longer_the_bin_keeps_its_contents(self):
        self.with_bin()

        def hub(db):
            stamp(db, db.add_group(db.root_group, "Bin2"), ago(3))
            set_bin(db, "Bin2")
            add(db, "Bin", "Live", 3)

        self.change("hub", hub)
        self.change("other", lambda db: add(db, "A", "F", 1))
        self.merge()
        self.assertEqual(self.tree("out"), {"E": "A", "Live": "Bin", "F": "A"})
        self.assertEqual(bin_name(self.open("out")), "Bin2")

    def test_a_bin_inside_another_one(self):
        self.with_bin()

        def other(db):
            stamp(db, db.add_group(db.root_group, "Outer"), ago(3))
            move_group(db, "Bin", "Outer", 3)
            set_bin(db, "Outer")

        self.change("other", other)
        self.change("hub", lambda db: add(db, "A", "F", 1))
        self.merge()
        self.assertEqual(
            self.parents("out"),
            {"A": "Root", "Outer": "Root", "Bin": "Outer", "Sub": "Bin"},
        )

    def test_the_first_bin_of_either_side_is_the_databases(self):
        self.base({"A": (None, ["E"])})

        def other(db):
            stamp(db, db.add_group(db.root_group, "Bin"), ago(3))
            set_bin(db, "Bin")
            move(db, "E", "Bin", 3)

        self.change("other", other)
        self.change("hub", lambda db: add(db, "A", "F", 1))
        self.merge()
        self.assertEqual(self.tree("out"), {"E": "Bin", "F": "A"})
        self.assertEqual(bin_name(self.open("out")), "Bin")

        # Each side created its own.
        def hub(db):
            stamp(db, db.add_group(db.root_group, "Mine"), ago(3))
            set_bin(db, "Mine")

        self.change("hub", hub)
        self.merge()
        self.assertEqual(self.tree("out"), {"E": "Mine", "F": "A"})
        self.assertNotIn("Bin", self.parents("out"))


def materialize(database, *, strings=False):
    """Write out the defaults that KeePassXC writes."""
    for item in database.entries:
        for tag in ("OverrideURL", "Tags", "ForegroundColor"):
            if item._element.find(tag) is None:
                etree.SubElement(item._element, tag)
        if strings and item.notes is None:
            string = etree.SubElement(item._element, "String")
            etree.SubElement(string, "Key").text = "Notes"
            etree.SubElement(string, "Value")
    for item in database.groups:
        if item._element.find("DefaultAutoTypeSequence") is None:
            etree.SubElement(item._element, "DefaultAutoTypeSequence")


class MergeDefaultsTest(GroupCase):
    def base(self, tree):
        super().base(tree)
        # Without any of the defaults.
        for name in ("base", "hub", "other"):
            self.change(name, self.strip)

    @staticmethod
    def strip(database):
        for item in (*database.entries, *database.groups):
            for tag in (
                "OverrideURL",
                "Tags",
                "ForegroundColor",
                "DefaultAutoTypeSequence",
            ):
                for element in item._element.findall(tag):
                    item._element.remove(element)
        for item in database.entries:
            for string in item._element.findall("String"):
                if string.findtext("Key") == "Notes":
                    item._element.remove(string)

    def test_a_saved_default_is_no_edit_of_a_deleted_item(self):
        for deleter, saver in (("hub", "other"), ("other", "hub")):
            with self.subTest(deleter=deleter):
                self.base({"G": (None, ["E", "F"])})

                def remove(db):
                    for title in ("E", "F"):
                        delete(db, entry(db, title), 2)
                    delete(db, group(db, "G"), 2)

                self.change(deleter, remove)
                self.change(saver, materialize)
                self.assertEqual(self.merge().conflicts, ())
                self.assertEqual(self.tree("out"), {})
                self.assertEqual(self.parents("out"), {})

    def test_a_real_edit_of_a_deleted_item_is_reviewed(self):
        self.base({"G": (None, ["E"])})
        self.change("hub", lambda db: delete(db, entry(db, "E"), 2))

        def other(db):
            materialize(db)
            entry(db, "E").tags = ["real"]

        self.change("other", other)
        self.assertEqual(len(self.merge(entry="hub").conflicts), 1)

    def test_a_saved_default_is_no_edit_of_a_field(self):
        for saver, editor in (("hub", "other"), ("other", "hub")):
            with self.subTest(saver=saver):
                self.base({"G": (None, ["E"])})
                self.change(saver, lambda db: materialize(db, strings=True))

                def edits(db):
                    entry(db, "E").notes = "text"
                    entry(db, "E").tags = ["real"]

                self.change(editor, edits)
                self.assertEqual(self.merge().conflicts, ())
                out = entry(self.open("out"), "E")
                self.assertEqual(out.notes, "text")
                self.assertEqual(out.tags, ["real"])

    def test_a_field_cleared_to_its_default_stays_cleared(self):
        self.base({"G": (None, ["E"])})

        def fill(db):
            entry(db, "E").notes = "text"
            entry(db, "E").tags = ["real"]

        for name in ("base", "hub", "other"):
            self.change(name, fill)
        for clearer, other in (("hub", "other"), ("other", "hub")):
            with self.subTest(clearer=clearer):
                for name in ("hub", "other"):
                    shutil.copyfile(self.path("base"), self.path(name))

                def clear(db):
                    entry(db, "E").notes = ""
                    entry(db, "E")._element.find("Tags").text = None

                self.change(clearer, clear)
                self.change(other, lambda db: edit(db, "E", "new password", 1))
                self.assertEqual(self.merge().conflicts, ())
                out = entry(self.open("out"), "E")
                self.assertFalse(out.notes)
                self.assertFalse(out.tags)
                self.assertEqual(out.password, "new password")
                # The empty fields stay in the file as they were.
                self.assertIsNotNone(out._element.find("Tags"))

    def test_the_hubs_order_is_kept(self):
        names = [f"g{number}" for number in range(6)]
        titles = [f"e{number}" for number in range(6)]
        self.base({"P": (None, titles)} | {name: ("P", []) for name in names})

        def randomize(db):
            for item in (*db.entries, *db.groups):
                if item.parentgroup is not None or item in db.entries:
                    item.uuid = uuid.uuid5(uuid.NAMESPACE_DNS, str(item))

        self.change("base", randomize)
        for name in ("hub", "other"):
            shutil.copyfile(self.path("base"), self.path(name))
        self.change("hub", lambda db: edit(db, "e0", "hub", 2))

        def other(db):
            edit(db, "e1", "other", 2)
            add(db, "P", "new", 2)
            stamp(db, db.add_group(group(db, "P"), "newg"), ago(2))
            element = group(db, "P")._element
            # Reordered there: the hub's order counts.
            for child in element.findall("Entry")[:3]:
                element.append(child)

        self.change("other", other)
        self.merge()
        out = group(self.open("out"), "P")
        self.assertEqual(
            [item.title for item in out.entries], titles + ["new"]
        )
        self.assertEqual(
            [item.name for item in out.subgroups], names + ["newg"]
        )


class MergeTimesTest(GroupCase):
    def stale(self, name, recorded=1):
        """Whether a copy is no later save of ``out``."""
        return not check_foreign_descent(
            self.path("out"),
            self.path(name),
            password=PASSWORD,
            key_file=None,
            recorded_at=ago(recorded).isoformat(),
        ).descends

    def times(self, title, tag="LocationChanged"):
        database = self.open("out")
        item = entry(database, title) or group(database, title)
        return database._decode_time(item._element.findtext(f"Times/{tag}"))

    def test_a_one_sided_move_keeps_its_time(self):
        for mover, editor in (("hub", "other"), ("other", "hub")):
            for later in (2, 6):
                with self.subTest(mover=mover, later=later):
                    self.base({"A": (None, ["E"]), "B": (None, ["X"])})
                    self.change(mover, lambda db: move(db, "E", "B", 4))
                    self.change(editor, lambda db: edit(db, "E", "new", later))
                    self.merge()
                    self.assertEqual(self.tree("out")["E"], "B")
                    out = entry(self.open("out"), "E")
                    self.assertEqual(out.password, "new")
                    self.assertEqual(out.mtime, ago(later))
                    self.assertEqual(self.times("E"), ago(4))
                    self.assertTrue(self.stale("base"))

    def test_a_group_move_keeps_its_time(self):
        self.base({"A": (None, []), "B": (None, ["X"])})
        self.change("other", lambda db: move_group(db, "A", "B", 4))
        self.change("hub", lambda db: edit(db, "X", "new", 2))
        self.merge()
        self.assertEqual(self.times("A"), ago(4))

    def test_a_reviewed_location_is_newer_than_both_copies(self):
        self.base({"A": (None, ["E"]), "B": (None, []), "C": (None, [])})
        self.change("hub", lambda db: move(db, "E", "B", 4))
        self.change("other", lambda db: move(db, "E", "C", 3))
        for choice, parent in (("hub", "B"), ("other", "C"), ("base", "A")):
            with self.subTest(choice=choice):
                self.merge(entry=choice)
                self.assertEqual(self.tree("out"), {"E": parent})
                self.assertGreater(self.times("E"), ago(1))
                for name in ("base", "hub", "other"):
                    self.assertTrue(self.stale(name))

    def test_a_reviewed_group_location_is_newer_than_both_copies(self):
        self.base({"S": (None, []), "B": (None, []), "C": (None, [])})
        self.change("hub", lambda db: move_group(db, "S", "B", 4))
        self.change("other", lambda db: move_group(db, "S", "C", 3))
        self.merge(group="hub")
        self.assertEqual(self.parents("out")["S"], "B")
        self.assertGreater(self.times("S"), ago(1))

    def test_a_reattached_item_is_newer_than_both_copies(self):
        self.base({"A": (None, ["E"]), "G": (None, []), "S": (None, [])})

        def hub(db):
            move(db, "E", "G", 3)
            move_group(db, "S", "G", 3)

        self.change("hub", hub)
        self.change("other", lambda db: delete(db, group(db, "G"), 2))
        self.merge(group="other")
        for name in ("E", "S"):
            self.assertGreater(self.times(name), ago(1))
        self.assertTrue(self.stale("hub"))

    def test_an_item_kept_in_review_has_no_deletion_record(self):
        for deleter, keeper in (("hub", "other"), ("other", "hub")):
            with self.subTest(deleter=deleter):
                self.base({"A": (None, ["E", "F"])})

                def remove(db):
                    for title in ("E", "F"):
                        delete(db, entry(db, title), 2)

                self.change(deleter, remove)
                self.change(keeper, lambda db: edit(db, "E", "new", 3))
                self.merge(entry=keeper)
                out = self.open("out")
                self.assertEqual(self.tree("out"), {"E": "A"})
                self.assertFalse(self.recorded(entry(out, "E")))
                # F, really deleted, keeps its record.
                self.assertEqual(len(list(out.tree.iter("DeletedObject"))), 1)
                # The deleter's copy is no later deletion of E.
                self.assertGreater(entry(out, "E").mtime, ago(1))
                self.assertTrue(self.stale(deleter))

    def recorded(self, item):
        encoded = item._element.findtext("UUID")
        root = item._element.getroottree()
        return encoded in {
            record.findtext("UUID") for record in root.iter("DeletedObject")
        }

    def test_a_kept_group_keeps_its_contents_without_records(self):
        self.base({"G": (None, ["E"]), "S": ("G", ["F"])})

        def other(db):
            for item in (entry(db, "E"), entry(db, "F")):
                delete(db, item, 2)
            delete(db, group(db, "S"), 2)
            delete(db, group(db, "G"), 2)

        def hub(db):
            group(db, "G").notes = "changed"
            stamp(db, group(db, "G"), ago(3), ago(10))

        self.change("hub", hub)
        self.change("other", other)
        self.merge(group="hub")
        self.assertEqual(self.tree("out"), {"E": "G", "F": "S"})
        out = self.open("out")
        self.assertEqual(list(out.tree.iter("DeletedObject")), [])
        for item in (*out.entries, group(out, "G"), group(out, "S")):
            self.assertGreater(item.mtime, ago(1))
        self.assertTrue(self.stale("other"))

    def test_what_the_merge_recycled_stays_recycled(self):
        self.recycle = "True"
        self.base({"A": (None, ["E", "X"])})
        self.change("hub", lambda db: delete(db, entry(db, "E"), 2))
        self.change("other", lambda db: edit(db, "X", "new", 2))
        self.merge()
        self.assertEqual(self.tree("out")["E"], "Recycle Bin")
        self.assertGreater(self.times("E"), ago(1))
        self.assertTrue(self.stale("other"))

    def test_what_moves_to_the_named_bin_gets_the_merges_time(self):
        self.base({"A": (None, ["E"]), "Mine": (None, [])})
        self.change("hub", lambda db: set_bin(db, "Mine"))

        def other(db):
            stamp(db, db.add_group(db.root_group, "Bin"), ago(3))
            set_bin(db, "Bin")
            move(db, "E", "Bin", 3)

        self.change("other", other)
        self.merge()
        self.assertEqual(self.tree("out"), {"E": "Mine"})
        self.assertGreater(self.times("E"), ago(1))

    def test_a_chosen_deletion_outlives_the_rejected_change(self):
        for deleter, keeper in (("hub", "other"), ("other", "hub")):
            with self.subTest(deleter=deleter):
                self.base({"G": (None, ["E"]), "A": (None, ["X"])})

                def remove(db):
                    delete(db, entry(db, "E"), 4)
                    delete(db, group(db, "G"), 4)

                def change(db):
                    edit(db, "E", "rejected", 3)
                    group(db, "G").notes = "rejected"
                    stamp(db, group(db, "G"), ago(3), ago(10))

                self.change(deleter, remove)
                self.change(keeper, change)
                self.merge(entry=deleter, group=deleter)
                self.assertEqual(self.tree("out"), {"X": "A"})
                shutil.copyfile(self.path("out"), self.path("recorded"))
                shutil.copyfile(self.path(keeper), self.path("phone"))
                self.change("phone", lambda db: edit(db, "X", "later", -0.1))
                options = {
                    "password": PASSWORD,
                    "key_file": None,
                    "recorded_at": ago(2).isoformat(),
                }
                paths = (self.path("recorded"), self.path("phone"))
                self.assertFalse(
                    check_foreign_descent(*paths, **options).descends
                )
                filter_foreign_stale_cache(
                    *paths,
                    self.path("filtered"),
                    allow_clock_skew=True,
                    **options,
                )
                self.assertEqual(self.tree("filtered"), {"X": "A"})

    def test_a_writers_clock_ahead_does_not_undo_an_answer(self):
        self.base({"A": (None, ["E"]), "B": (None, []), "C": (None, [])})
        self.change("hub", lambda db: move(db, "E", "B", 3))
        self.change("other", lambda db: move(db, "E", "C", -1))
        self.merge(entry="hub")
        self.assertEqual(self.tree("out"), {"E": "B"})
        self.assertGreater(self.times("E"), ago(-1))
        # The same for an item kept against a deletion.
        self.base({"A": (None, ["E"])})
        self.change("hub", lambda db: edit(db, "E", "kept", 3))
        self.change("other", lambda db: delete(db, entry(db, "E"), -1))
        self.merge(entry="hub")
        self.assertGreater(self.times("E", "LastModificationTime"), ago(-1))

    def test_a_chosen_deletion_outlives_a_change_with_its_clock_ahead(self):
        self.base({"A": (None, ["E"])})
        self.change("hub", lambda db: delete(db, entry(db, "E"), 2))
        self.change("other", lambda db: edit(db, "E", "rejected", -1))
        self.merge(entry="hub")
        out = self.open("out")
        (record,) = out.tree.iter("DeletedObject")
        self.assertGreater(
            out._decode_time(record.findtext("DeletionTime")), ago(-1)
        )

    def test_every_history_is_trimmed(self):
        self.base({"A": (None, ["E", "F", "X"])})

        def histories(db):
            db.tree.find("./Meta/HistoryMaxItems").text = "2"
            for title in ("E", "F", "X"):
                for hours in (9, 8, 7, 6):
                    entry(db, title).save_history()
                    edit(db, title, str(hours), hours)

        for name in ("base", "hub", "other"):
            self.change(name, histories)
        self.change("hub", lambda db: edit(db, "E", "hub", 2))
        self.change("other", lambda db: edit(db, "F", "other", 2))
        self.merge()
        for item in self.open("out").entries:
            self.assertEqual(len(item.history), 2, item.title)

    def test_new_contents_of_a_kept_group_keep_their_times(self):
        self.base({"G": (None, ["E"])})

        def hub(db):
            group(db, "G").notes = "changed"
            stamp(db, group(db, "G"), ago(3), ago(10))
            add(db, "G", "N", 4)
            stamp(db, db.add_group(group(db, "G"), "S"), ago(4))

        def other(db):
            delete(db, entry(db, "E"), 2)
            delete(db, group(db, "G"), 2)

        self.change("hub", hub)
        self.change("other", other)
        self.merge(group="hub")
        for name in ("N", "S"):
            self.assertEqual(self.times(name, "LastModificationTime"), ago(4))
        self.assertGreater(self.times("E", "LastModificationTime"), ago(1))

    def test_recycled_items_keep_their_record_in_later_merges(self):
        self.recycle = "True"
        self.base({"A": (None, ["E", "X"])})
        self.change("hub", lambda db: delete(db, entry(db, "E"), 2))
        self.change("other", lambda db: edit(db, "X", "new", 2))
        self.merge()
        for name in ("base", "hub", "other"):
            shutil.copyfile(self.path("out"), self.path(name))
        self.change("hub", lambda db: edit(db, "X", "newer", 1))
        self.change("other", lambda db: add(db, "A", "Y", 1))
        self.merge()
        out = self.open("out")
        self.assertEqual(self.tree("out")["E"], "Recycle Bin")
        self.assertTrue(self.recorded(entry(out, "E")))
        self.assertFalse(self.recorded(entry(out, "X")))


class StaleCacheTest(GroupCase):
    def filter(self, *, trust=False):
        times = {
            "password": PASSWORD,
            "key_file": None,
            "recorded_at": ago(5).isoformat(),
        }
        paths = (self.path("recorded"), self.path("phone"))
        self.assertFalse(check_foreign_descent(*paths, **times).descends)
        _, suspicious = filter_foreign_stale_cache(
            *paths, self.path("filtered"), allow_clock_skew=trust, **times
        )
        self.assertEqual(suspicious, ())
        # The run's merge: the recorded version is the ancestor.
        shutil.copyfile(self.path("recorded"), self.path("base"))
        shutil.copyfile(self.path("recorded"), self.path("hub"))
        shutil.copyfile(self.path("filtered"), self.path("other"))
        self.merge()
        result = self.tree("out")
        self.assertEqual(result, self.tree("filtered"))
        return result

    def questions(self, recorded=5):
        """Titles and names whose timestamps would be reviewed."""
        options = {
            "password": PASSWORD,
            "key_file": None,
            "recorded_at": ago(recorded).isoformat(),
        }
        paths = (self.path("recorded"), self.path("phone"))
        check = check_foreign_descent(*paths, **options)
        suspicious = check.suspicious
        if not check.descends:
            _, suspicious = filter_foreign_stale_cache(
                *paths, self.path("filtered"), **options
            )
        names = {}
        for name in ("recorded", "phone"):
            database = self.open(name)
            for item in database.entries:
                names[item.uuid.hex] = item.title
            for item in database.groups:
                names[item.uuid.hex] = item.name
        return check.descends, {names[item] for item in suspicious}

    def test_an_ordinary_stale_save_asks_nothing(self):
        self.base(
            {"A": (None, ["E", "F", "D"]), "B": (None, []), "S": (None, [])}
        )

        def recorded(db):
            edit(db, "E", "recorded", 5)
            move(db, "F", "B", 5)
            move_group(db, "S", "B", 5)
            group(db, "B").notes = "recorded"
            stamp(db, group(db, "B"), ago(5), ago(10))
            delete(db, entry(db, "D"), 5)

        self.change("recorded", recorded)
        self.change("phone", lambda db: add(db, "A", "N", 1))
        self.assertEqual(self.questions(), (False, set()))
        self.assertEqual(self.filter(), {"E": "A", "F": "B", "N": "A"})
        self.assertEqual(self.parents("out")["S"], "B")
        self.assertEqual(group(self.open("out"), "B").notes, "recorded")
        self.assertEqual(entry(self.open("out"), "E").password, "recorded")

    def test_a_copy_that_only_lacks_a_deletion_is_stale(self):
        self.base({"A": (None, ["E", "D"]), "G": (None, [])})

        def recorded(db):
            delete(db, entry(db, "D"), 5)
            delete(db, group(db, "G"), 5)

        self.change("recorded", recorded)
        self.assertEqual(self.questions(), (False, set()))
        self.assertEqual(self.filter(), {"E": "A"})
        self.assertNotIn("G", self.parents("out"))

    def test_an_item_edited_after_its_deletion_is_no_stale_one(self):
        self.base({"A": (None, ["E", "D"])})
        self.change("recorded", lambda db: delete(db, entry(db, "D"), 5))
        self.change("phone", lambda db: edit(db, "D", "newer", 1))
        self.assertEqual(self.questions(), (True, set()))

    def test_what_a_stale_writer_edited_after_its_deletion_survives(self):
        self.base({"A": (None, ["E", "X"]), "G": (None, ["D", "O"])})

        def recorded(db):
            delete(db, entry(db, "D"), 5)
            delete(db, entry(db, "O"), 5)
            delete(db, group(db, "G"), 5)
            edit(db, "X", "recorded", 5)

        self.change("recorded", recorded)
        self.change("phone", lambda db: edit(db, "D", "newer", 1))
        self.assertEqual(self.questions(), (False, set()))
        self.assertEqual(self.filter(), {"E": "A", "X": "A", "D": "Root"})
        out = self.open("out")
        self.assertEqual(entry(out, "D").password, "newer")
        self.assertFalse(
            entry(out, "D")._element.findtext("UUID")
            in {
                item.findtext("UUID")
                for item in out.tree.iter("DeletedObject")
            }
        )

        # The group itself, changed later.
        def phone(db):
            group(db, "G").notes = "newer"
            stamp(db, group(db, "G"), ago(1), ago(10))

        self.change("phone", phone)
        self.assertEqual(self.filter(), {"E": "A", "X": "A", "D": "G"})

    def test_an_edit_that_came_too_late_is_kept_in_the_history(self):
        self.base({"A": (None, ["E", "F"])})

        def recorded(db):
            for title in ("E", "F"):
                entry(db, title).save_history()
                edit(db, title, "recorded", 5)

        # F is only stale; E was edited before the recorded edit.
        self.change("recorded", recorded)
        self.change("phone", lambda db: edit(db, "E", "offline", 7))
        # Written out by the phone's application: still only stale.
        self.change(
            "phone",
            lambda db: etree.SubElement(
                entry(db, "F")._element, "ForegroundColor"
            ),
        )
        self.assertEqual(self.questions(), (False, set()))
        self.filter()
        for name in ("filtered", "out"):
            database = self.open(name)
            for title, expected in (("E", {"p", "offline"}), ("F", {"p"})):
                item = entry(database, title)
                self.assertEqual(item.password, "recorded")
                self.assertEqual(
                    {old.password for old in item.history}, expected
                )
                self.assertEqual(len(item.history), len(expected))

    def test_an_item_without_times_is_not_a_deleted_one(self):
        self.base({"A": (None, ["E"])})

        def phone(db):
            created = db.add_group(db.root_group, "Bare")
            created._element.remove(created._element.find("Times"))

        self.change("phone", phone)
        self.assertTrue(self.questions()[0])

    def test_times_of_what_is_taken_are_reviewed(self):
        for when in (7, -2):
            with self.subTest(when=when):
                self.base(
                    {"A": (None, ["E", "X", "D"]), "S": (None, ["F"])}
                    | {"G": (None, [])}
                )
                self.change(
                    "recorded", lambda db: edit(db, "X", "recorded", 5)
                )

                def phone(db):
                    edit(db, "E", "taken", when)
                    move(db, "F", "A", when)
                    group(db, "S").notes = "taken"
                    stamp(db, group(db, "S"), ago(when), ago(10))
                    add(db, "A", "N", when)
                    stamp(db, db.add_group(db.root_group, "M"), ago(when))
                    delete(db, entry(db, "D"), when)
                    delete(db, group(db, "G"), when)

                self.change("phone", phone)
                descends, names = self.questions()
                self.assertFalse(descends)
                self.assertLessEqual({"E", "F", "S", "N", "M", "D"}, names)
                self.assertNotIn("X", names)
                self.assertFalse(self.path("filtered").exists())

    def test_a_change_with_the_same_time_is_reviewed(self):
        self.base({"A": (None, ["E", "X"])})
        self.change("recorded", lambda db: edit(db, "X", "recorded", 5))
        self.change("phone", lambda db: edit(db, "E", "undated", 10))
        self.assertEqual(self.questions(), (False, {"E"}))

    def test_times_of_a_descendant_are_reviewed(self):
        self.base({"A": (None, ["E"])})
        self.change("phone", lambda db: edit(db, "E", "old", 7))
        self.assertEqual(self.questions(), (True, {"E"}))

    def test_entry_the_writer_never_saw_in_a_group_it_deletes(self):
        self.base({"P": (None, []), "G": ("P", ["Seen"])})
        self.change("recorded", lambda db: add(db, "G", "E", 5))

        def phone(db):
            delete(db, entry(db, "Seen"), 1)
            delete(db, group(db, "G"), 1)

        self.change("phone", phone)
        self.assertEqual(self.filter(), {"E": "P"})
        # Newer than copies that still have it in G.
        out = self.open("out")
        moved = entry(out, "E")._element.findtext("Times/LocationChanged")
        self.assertGreater(out._decode_time(moved), ago(1))

    def test_several_levels_deleted(self):
        self.base({"P": (None, []), "Q": ("P", []), "G": ("Q", [])})
        self.change("recorded", lambda db: add(db, "G", "E", 5))

        def phone(db):
            delete(db, group(db, "G"), 1)
            delete(db, group(db, "Q"), 1)

        self.change("phone", phone)
        self.assertEqual(self.filter(), {"E": "P"})

    def test_group_the_writer_never_saw_in_a_group_it_deletes(self):
        self.base({"P": (None, []), "G": ("P", [])})

        def recorded(db):
            created = db.add_group(group(db, "G"), "S")
            stamp(db, created, ago(5))
            add(db, "S", "E", 5)

        self.change("recorded", recorded)
        self.change("phone", lambda db: delete(db, group(db, "G"), 1))
        self.assertEqual(self.filter(), {"E": "S"})
        self.assertEqual(self.parents("out"), {"P": "Root", "S": "P"})

    def with_bin(self):
        self.base(
            {"Bin": (None, ["Seen"]), "A": (None, ["E"]), "S": (None, ["F"])}
        )
        for name in ("recorded", "phone"):
            self.change(name, lambda db: set_bin(db, "Bin"))

    def test_a_bin_the_writer_deletes_keeps_what_it_did_not(self):
        self.with_bin()

        def recorded(db):
            add(db, "Bin", "Unseen", 5)
            move(db, "E", "Bin", 5)
            move_group(db, "S", "Bin", 5)
            created = db.add_group(group(db, "Bin"), "New")
            stamp(db, created, ago(5))
            add(db, "New", "G", 5)

        def phone(db):
            delete(db, entry(db, "Seen"), 1)
            delete(db, group(db, "Bin"), 1)

        self.change("recorded", recorded)
        self.change("phone", phone)
        expected = {"Unseen": "Bin", "E": "Bin", "F": "S", "G": "New"}
        self.assertEqual(self.filter(trust=True), expected)
        self.assertEqual(
            self.parents("out"),
            {"Bin": "Root", "A": "Root", "S": "Bin", "New": "Bin"},
        )
        self.assertFalse(is_deleted(self.open("out"), "Bin"))
        self.assertEqual(bin_name(self.open("out")), "Bin")

    def test_a_removed_bin_with_only_a_group_is_kept(self):
        self.with_bin()
        self.change("recorded", lambda db: move_group(db, "S", "Bin", 5))

        def phone(db):
            set_bin(db, None)
            delete(db, entry(db, "Seen"), 1)
            delete(db, group(db, "Bin"), 1)

        self.change("phone", phone)
        self.assertEqual(self.filter(trust=True), {"E": "A", "F": "S"})
        self.assertEqual(self.parents("out")["S"], "Bin")
        # Also in the filtered copy itself, newer than its deletion.
        filtered = self.open("filtered")
        self.assertFalse(is_deleted(filtered, "Bin"))
        self.assertGreater(group(filtered, "Bin").mtime, ago(1))

    def test_an_empty_bin_nobody_deleted_is_kept(self):
        for side in ("recorded", "phone"):
            with self.subTest(side=side):
                self.base({"A": (None, ["E", "F"])})
                self.change(
                    "recorded", lambda db: edit(db, "E", "recorded", 5)
                )
                self.change("phone", lambda db: edit(db, "F", "newer", 1))

                def create(db):
                    stamp(db, db.add_group(db.root_group, "Bin"), ago(4))
                    set_bin(db, "Bin")

                self.change(side, create)
                self.filter(trust=True)
                self.assertEqual(
                    self.parents("out"), {"A": "Root", "Bin": "Root"}
                )

    def test_an_emptied_bin_the_writer_deletes_is_deleted(self):
        self.with_bin()
        self.change("recorded", lambda db: edit(db, "E", "recorded", 5))

        def phone(db):
            delete(db, entry(db, "Seen"), 1)
            delete(db, group(db, "Bin"), 1)

        self.change("phone", phone)
        self.filter(trust=True)
        self.assertNotIn("Bin", self.parents("filtered"))

    def test_the_writer_recycles_into_a_bin_the_recorded_version_removed(self):
        for clear in (False, True):
            with self.subTest(clear=clear):
                self.with_bin()

                def recorded(db):
                    delete(db, entry(db, "Seen"), 5)
                    delete(db, group(db, "Bin"), 5)
                    edit(db, "F", "recorded", 5)
                    if clear:
                        set_bin(db, None)

                def phone(db):
                    move(db, "E", "Bin", 1)
                    add(db, "Bin", "N", 1)

                self.change("recorded", recorded)
                self.change("phone", phone)
                self.assertEqual(
                    self.filter(trust=True), {"E": "Bin", "N": "Bin", "F": "S"}
                )
                out = self.open("out")
                self.assertEqual(bin_name(out), "Bin")
                self.assertFalse(is_deleted(out, "Bin"))

    def test_a_removed_bin_the_writer_did_not_use_stays_removed(self):
        self.with_bin()

        def recorded(db):
            delete(db, entry(db, "Seen"), 5)
            delete(db, group(db, "Bin"), 5)
            edit(db, "F", "recorded", 5)

        self.change("recorded", recorded)
        self.change("phone", lambda db: add(db, "A", "N", 1))
        self.assertEqual(
            self.filter(trust=True), {"E": "A", "N": "A", "F": "S"}
        )
        self.assertNotIn("Bin", self.parents("out"))

    def test_recycled_in_a_removed_group_of_a_removed_bin(self):
        self.base(
            {"Bin": (None, []), "Sub": ("Bin", []), "A": (None, ["E", "F"])}
        )
        for name in ("recorded", "phone"):
            self.change(name, lambda db: set_bin(db, "Bin"))

        def recorded(db):
            delete(db, group(db, "Sub"), 5)
            delete(db, group(db, "Bin"), 5)
            edit(db, "F", "recorded", 5)

        self.change("recorded", recorded)
        self.change("phone", lambda db: move(db, "E", "Sub", 1))
        self.assertEqual(self.filter(trust=True), {"E": "Bin", "F": "A"})

    def test_an_entry_rescued_from_the_bin_is_not_recycled_again(self):
        self.with_bin()

        def recorded(db):
            stamp(db, db.add_group(db.root_group, "H"), ago(10))
            move(db, "Seen", "H", 5)

        self.change("recorded", recorded)

        def phone(db):
            # An empty group H of its own recorded deletion.
            stamp(db, db.add_group(db.root_group, "H"), ago(10))
            group(db, "H").uuid = group(self.open("recorded"), "H").uuid
            delete(db, group(db, "H"), 1)

        self.change("phone", phone)
        self.assertEqual(self.filter(trust=True)["Seen"], "Root")

    def test_stale_content_is_never_kept_for_a_deleted_group(self):
        self.base({"G": (None, ["E"]), "A": (None, []), "H": (None, [])})

        def recorded(db):
            edit(db, "E", "current", 5)
            item = entry(db, "E")
            db.move_entry(item, group(db, "H"))
            stamp(db, item, ago(5))

        def phone(db):
            # Moved without its time, as some applications do.
            db.move_entry(entry(db, "E"), group(db, "A"))
            delete(db, group(db, "H"), 1)

        self.change("recorded", recorded)
        self.change("phone", phone)
        self.assertEqual(self.filter(trust=True), {"E": "Root"})
        self.assertEqual(entry(self.open("out"), "E").password, "current")

    def resurrected(self):
        """The recorded version moved E to H and deleted G."""
        self.base(
            {"P": (None, []), "G": ("P", ["E"]), "H": (None, ["X"])}
            | {"B": ("G", ["F"]), "D": ("G", [])}
        )

        def recorded(db):
            move(db, "E", "H", 5)
            move_group(db, "B", "H", 5)
            delete(db, group(db, "D"), 5)
            delete(db, group(db, "G"), 5)
            edit(db, "X", "recorded", 5)

        self.change("recorded", recorded)

    def test_what_the_writer_did_in_a_deleted_group_survives(self):
        self.resurrected()

        def phone(db):
            edit(db, "E", "newer", 1)
            edit(db, "F", "newer", 1)
            add(db, "G", "N", 1)
            add(db, "D", "M", 1)
            created = db.add_group(group(db, "D"), "S")
            stamp(db, created, ago(1))
            add(db, "S", "O", 1)

        self.change("phone", phone)
        self.assertEqual(
            self.filter(trust=True),
            {"E": "H", "F": "B", "N": "P", "M": "P", "O": "S", "X": "H"},
        )
        self.assertEqual(
            self.parents("out"),
            {"P": "Root", "H": "Root", "B": "H", "S": "P"},
        )
        out = self.open("out")
        for title in ("E", "N", "M"):
            moved = entry(out, title)._element.findtext(
                "Times/LocationChanged"
            )
            self.assertGreater(out._decode_time(moved), ago(1))
        self.assertEqual(entry(out, "E").password, "newer")
        self.assertEqual(entry(out, "F").password, "newer")
        self.assertEqual(entry(out, "X").password, "recorded")

    def test_a_group_changed_later_in_a_deleted_group_survives(self):
        self.resurrected()

        def phone(db):
            group(db, "B").notes = "later"
            stamp(db, group(db, "B"), ago(1), ago(10))

        self.change("phone", phone)
        self.filter(trust=True)
        self.assertEqual(
            self.parents("out"), {"P": "Root", "H": "Root", "B": "H"}
        )
        self.assertEqual(group(self.open("out"), "B").notes, "later")

    def test_moving_a_group_back_makes_no_cycle(self):
        self.resurrected()

        def phone(db):
            # H, where the recorded version put B, is now inside B.
            group(db, "B").notes = "later"
            stamp(db, group(db, "B"), ago(1), ago(10))
            db.move_group(group(db, "H"), group(db, "B"))
            stamp(db, group(db, "H"), ago(1))

        self.change("phone", phone)
        self.filter(trust=True)
        self.assertEqual(
            self.parents("out"), {"P": "Root", "B": "Root", "H": "B"}
        )

    def test_entries_the_recorded_version_deleted_stay_deleted(self):
        self.base({"G": (None, ["E"]), "H": (None, ["X"])})

        def recorded(db):
            delete(db, entry(db, "E"), 5)
            delete(db, group(db, "G"), 5)
            edit(db, "X", "recorded", 5)

        self.change("recorded", recorded)
        self.change("phone", lambda db: add(db, "G", "N", 1))
        self.assertEqual(self.filter(trust=True), {"N": "Root", "X": "H"})


class RecycledMergeGroupTest(MergeGroupTest):
    recycle = "True"

    def test_entry_kept_explicitly_while_its_group_is_deleted(self):
        self.base({"G": (None, ["E", "F"])})
        self.change("hub", lambda db: edit(db, "E", "new", 3))

        def other(db):
            for title in ("E", "F"):
                delete(db, entry(db, title), 2)
            delete(db, group(db, "G"), 2)

        self.change("other", other)
        self.merge(entry="hub", group="other")
        self.assertEqual(self.tree("out"), {"E": "Root", "F": "Recycle Bin"})


class RecycledStaleCacheTest(StaleCacheTest):
    recycle = "True"

    def test_entry_the_writer_never_saw_in_a_group_it_deletes(self):
        self.base({"P": (None, []), "G": ("P", [])})
        self.change("recorded", lambda db: add(db, "G", "E", 5))
        self.change("phone", lambda db: delete(db, group(db, "G"), 1))
        self.assertEqual(self.filter(), {"E": "P"})


if __name__ == "__main__":
    unittest.main()
