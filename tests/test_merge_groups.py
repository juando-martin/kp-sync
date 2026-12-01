# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Deleting a group deletes only what is deleted itself."""

import base64
import shutil
import tempfile
import unittest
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


def ago(hours):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    return now - timedelta(hours=hours)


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
        # Answered beforehand: while G's deletion is unanswered, G is
        # kept and the moves are a cycle (M9 in REVIEW.md).
        identifier = group(self.open("base"), "G").uuid.hex
        self.merge(first={f"group:{identifier}:existence": "other"})
        self.assertEqual(self.tree("out"), {"E": "S"})
        self.assertEqual(self.parents("out"), {"S": "Root", "Q": "S"})

    def with_bin(self):
        self.base({"A": (None, ["E"]), "Bin": (None, []), "Sub": ("Bin", [])})
        for name in ("base", "hub", "other"):
            self.change(name, lambda db: set_bin(db, "Bin"))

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

    def test_entry_the_writer_never_saw_in_a_group_it_deletes(self):
        self.base({"P": (None, []), "G": ("P", ["Seen"])})
        self.change("recorded", lambda db: add(db, "G", "E", 5))

        def phone(db):
            delete(db, entry(db, "Seen"), 1)
            delete(db, group(db, "G"), 1)

        self.change("phone", phone)
        self.assertEqual(self.filter(), {"E": "P"})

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
