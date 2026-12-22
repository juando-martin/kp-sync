# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
import hashlib
import unittest
from pathlib import Path
from datetime import datetime, timezone

from kp_sync.classify import CopyState, classify_all
from kp_sync.history import (
    CopyRecord,
    Version,
    current_version,
    is_ancestor,
    merge_base,
    prune_history,
    validate_graph,
)
from kp_sync.state import HistoryState, StateError, merge_states


def sha(number: int) -> str:
    return hashlib.sha256(str(number).encode()).hexdigest()


def version(
    number: int,
    parents=(),
    *,
    generation=1,
    host="host",
    time="2026-01-01T00:00:00+00:00",
):
    return Version(
        sha(number), tuple(parents), generation, host, time, size=100
    )


class HistoryTest(unittest.TestCase):
    def test_schema_one_migrates_and_retirement_dominates_stale_records(
        self,
    ) -> None:
        original = HistoryState()
        original.commit(
            sha(30), (), "host", ("session:remote:abcdef12",), size=100
        )
        legacy = original.to_dict()
        legacy["schema_version"] = 1
        legacy.pop("retirements")
        migrated = HistoryState.from_dict(legacy)
        self.assertEqual(migrated.copies, original.copies)
        self.assertEqual(migrated.to_dict()["schema_version"], 2)

        migrated.retire(
            "session:remote:abcdef12",
            "host",
            retired_at="2026-01-02T00:00:00+00:00",
        )
        stale = HistoryState(
            99,
            original.versions.copy(),
            {
                "session:remote:abcdef12": CopyRecord(
                    sha(30), 99, "2026-02-01T00:00:00+00:00", "stale"
                )
            },
        )
        for ordering in ((migrated, stale), (stale, migrated)):
            merged = merge_states(ordering)
            self.assertNotIn("session:remote:abcdef12", merged.copies)
            self.assertIn("session:remote:abcdef12", merged.retirements)
            with self.assertRaisesRegex(StateError, "retired session"):
                merged.record_copies(
                    sha(30), ["session:remote:abcdef12"], "host"
                )
            merged.prune(now=datetime(2026, 1, 3, tzinfo=timezone.utc))
            self.assertIn("session:remote:abcdef12", merged.retirements)
            self.assertEqual(merged.versions, {})

    def test_merge_base_heads_and_deterministic_current(self) -> None:
        root = version(1)
        left = version(2, (root.sha,), generation=2, host="a")
        right = version(3, (root.sha,), generation=2, host="b")
        merge = version(4, (left.sha, right.sha), generation=3)
        graph = {item.sha: item for item in (root, left, right, merge)}
        self.assertEqual(merge_base(left.sha, right.sha, graph), root.sha)
        self.assertTrue(is_ancestor(root.sha, merge.sha, graph))

        copies = {
            "left": CopyRecord(left.sha, 1, "2026-01-01T00:00:00+00:00", "a"),
            "right": CopyRecord(
                right.sha, 1, "2026-01-01T00:00:00+00:00", "b"
            ),
        }
        self.assertEqual(current_version(graph, copies), right.sha)
        copies["merged"] = CopyRecord(
            merge.sha, 1, "2026-01-01T00:00:00+00:00", "c"
        )
        self.assertEqual(current_version(graph, copies), merge.sha)

    def test_pruning_contracts_graph_and_keeps_merge_base(self) -> None:
        root = version(1)
        ancestor = version(2, (root.sha,), generation=2)
        left = version(3, (ancestor.sha,), generation=3, host="a")
        right = version(4, (ancestor.sha,), generation=3, host="b")
        graph = {item.sha: item for item in (root, ancestor, left, right)}
        recent = "2026-01-01T00:00:00+00:00"
        copies = {
            "left": CopyRecord(left.sha, 3, recent, "a"),
            "right": CopyRecord(right.sha, 4, recent, "b"),
            "expired": CopyRecord(
                root.sha, 1, "2020-01-01T00:00:00+00:00", "old"
            ),
        }
        pruned, records = prune_history(
            graph,
            copies,
            now=datetime(2026, 1, 2, tzinfo=timezone.utc),
            keep_days=180,
        )
        self.assertNotIn(root.sha, pruned)
        self.assertIn(ancestor.sha, pruned)
        self.assertEqual(merge_base(left.sha, right.sha, pruned), ancestor.sha)
        self.assertNotIn("expired", records)
        self.assertTrue(is_ancestor(ancestor.sha, left.sha, pruned))

    def test_state_merge_unions_version_parents_and_picks_newest_record(
        self,
    ) -> None:
        root = version(10)
        left = version(11, (root.sha,), generation=2, host="a")
        right = version(12, (root.sha,), generation=2, host="b")
        shared = version(13, (left.sha,), generation=3)
        expanded = version(13, (right.sha,), generation=3)
        a = HistoryState(
            5,
            {root.sha: root, left.sha: left, shared.sha: shared},
            {
                "cloud": CopyRecord(
                    shared.sha, 5, "2026-01-01T00:00:00+00:00", "a"
                )
            },
        )
        b = HistoryState(
            6,
            {root.sha: root, right.sha: right, expanded.sha: expanded},
            {
                "cloud": CopyRecord(
                    shared.sha, 6, "2026-01-02T00:00:00+00:00", "b"
                )
            },
        )
        merged = merge_states((a, b))
        self.assertEqual(
            set(merged.versions[shared.sha].parents), {left.sha, right.sha}
        )
        self.assertEqual(merged.copies["cloud"].host, "b")
        self.assertEqual(merged.generation, 6)

    def test_a_merge_raises_generations_above_the_union_of_parents(
        self,
    ) -> None:
        # Host a commits the bytes over an old version, host b over a
        # newer one a does not know; a then commits a child.
        root = version(1)
        older = version(2, (root.sha,), generation=2)
        newer = version(3, (older.sha,), generation=3)
        at_a = version(4, (root.sha,), generation=2, host="a")
        child = version(5, (at_a.sha,), generation=3, host="a")
        at_b = version(4, (newer.sha,), generation=4, host="b")
        a = HistoryState(3, {v.sha: v for v in (root, at_a, child)})
        b = HistoryState(4, {v.sha: v for v in (root, older, newer, at_b)})
        merged = merge_states((a, b))
        self.assertEqual(merge_states((b, a)), merged)
        self.assertEqual(merged.versions[at_a.sha].generation, 4)
        self.assertEqual(merged.versions[child.sha].generation, 5)
        self.assertTrue(is_ancestor(newer.sha, child.sha, merged.versions))
        # Stable once a store holds the merged state.
        self.assertEqual(merge_states((merged, a, b)), merged)

    def test_a_merge_that_makes_a_cycle_is_refused(self) -> None:
        a = HistoryState(
            2,
            {
                v.sha: v
                for v in (version(1), version(2, (sha(1),), generation=2))
            },
        )
        b = HistoryState(
            2,
            {
                v.sha: v
                for v in (version(2), version(1, (sha(2),), generation=2))
            },
        )
        with self.assertRaisesRegex(StateError, "cycle"):
            merge_states((a, b))

    def test_a_long_history_is_validated(self) -> None:
        versions, parents = [], ()
        for number in range(3000):
            versions.append(version(number, parents, generation=number + 1))
            parents = (versions[-1].sha,)
        validate_graph({item.sha: item for item in reversed(versions)})

    def test_pruning_keeps_the_last_synchronized_records(self) -> None:
        state = HistoryState()
        old = "2025-01-01T00:00:00+00:00"
        state.commit(sha(1), (), "a", ("drive",), size=1, synced_at=old)
        state.commit(
            sha(2), (sha(1),), "a", ("hub", "cloud"), size=1, synced_at=old
        )
        # Nothing synchronized for longer than keep_days.
        state.prune(now=datetime(2026, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(set(state.copies), {"hub", "cloud"})
        self.assertEqual(set(state.versions), {sha(2)})

        state.commit(sha(3), (sha(2),), "a", ("hub",), size=1)
        state.prune(keep_days=0)
        self.assertEqual(set(state.copies), {"hub"})
        self.assertEqual(set(state.versions), {sha(3)})

    def test_the_current_version_is_one_a_copy_holds(self) -> None:
        old = version(1)
        new = version(2, (old.sha,), generation=2)
        graph = {item.sha: item for item in (old, new)}
        record = CopyRecord(old.sha, 1, old.time, "host")

        def classify(fingerprints, copies):
            current, classified = classify_all(
                fingerprints, copies, graph, hub_identity="hub"
            )
            return current, {k: v.state for k, v in classified.items()}

        # No record for the hub (a new identity), or an outdated one.
        for copies in ({"drive": record}, {"drive": record, "hub": record}):
            self.assertEqual(
                classify({"hub": new.sha, "drive": old.sha}, copies),
                (
                    new.sha,
                    {"hub": CopyState.UNCHANGED, "drive": CopyState.STALE},
                ),
            )
        self.assertEqual(
            classify({"hub": new.sha}, {}),
            (new.sha, {"hub": CopyState.UNCHANGED}),
        )
        # A copy put back to an older version does not lower it.
        newest = CopyRecord(new.sha, 2, new.time, "host")
        self.assertEqual(
            classify({"hub": old.sha}, {"hub": newest}),
            (new.sha, {"hub": CopyState.STALE}),
        )

    def test_same_bytes_committed_by_two_hosts_merge_deterministically(
        self,
    ) -> None:
        root = version(1)
        left = version(
            2,
            (root.sha,),
            generation=3,
            host="b",
            time="2026-01-02T00:00:00+00:00",
        )
        right = version(
            2, (), generation=2, host="a", time="2026-01-03T00:00:00+00:00"
        )
        a = HistoryState(3, {root.sha: root, left.sha: left}, {})
        b = HistoryState(2, {right.sha: right}, {})
        for order in ((a, b), (b, a)):
            merged = merge_states(order).versions[left.sha]
            self.assertEqual((merged.generation, merged.host), (2, "a"))
            self.assertEqual(merged.parents, (root.sha,))
        different = Version(left.sha, (), 2, "a", left.time, size=101)
        with self.assertRaisesRegex(StateError, "conflicting immutable"):
            merge_states((a, HistoryState(2, {left.sha: different}, {})))

    def test_the_newer_history_marker_is_private_and_checked(self) -> None:
        import tempfile

        from kp_sync.state import (
            NewerHistoryError,
            clear_newer_history,
            read_newer_history,
            record_newer_history,
        )

        with tempfile.TemporaryDirectory() as name:
            directory = Path(name)
            self.assertIsNone(read_newer_history(directory))
            record_newer_history(directory, NewerHistoryError(7))
            read = read_newer_history(directory)
            self.assertEqual(read["schema_version"], 7)
            self.assertIn("upgrade kp-sync", read["message"])
            marker = directory / "newer-history.json"
            marker.chmod(0o644)  # not this program's: ignored
            self.assertIsNone(read_newer_history(directory))
            marker.chmod(0o600)
            marker.write_text('{"schema_version": "7"}')
            self.assertIsNone(read_newer_history(directory))
            clear_newer_history(directory)
            clear_newer_history(directory)  # already gone: fine
            self.assertFalse(marker.exists())

    def test_unknown_schema_is_refused(self) -> None:
        from kp_sync.state import NewerHistoryError

        def load(version):
            return HistoryState.from_dict(
                {
                    "schema_version": version,
                    "generation": 0,
                    "versions": {},
                    "copies": {},
                }
            )

        # PLAN 41: a newer one names the fix, not a damaged history.
        with self.assertRaisesRegex(
            NewerHistoryError,
            r"written by a newer kp-sync \(state schema 9; this release "
            r"reads up to 4\): upgrade kp-sync on this machine",
        ):
            load(9)
        for version in (0, -1, True, "5", None):
            with self.subTest(version=version):
                with self.assertRaisesRegex(
                    StateError, "unsupported state schema"
                ) as caught:
                    load(version)
                self.assertNotIsInstance(caught.exception, NewerHistoryError)


if __name__ == "__main__":
    unittest.main()
