# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pykeepass import PyKeePass

from tests.fixtures import create_database

from kp_sync.backups import backup_file
from kp_sync.config import load_config
from kp_sync.history_command import history_data, history_text
from kp_sync.kdbx import inspect_kdbx
from kp_sync.paths import ensure_private_directory, ensure_run_dir
from kp_sync.state import HistoryState


class CachedCredentials:
    def __init__(self, password):
        self.password = password

    def cached_password(self):
        return self.password


class HistoryCommandTest(unittest.TestCase):
    def fixture(self, name):
        """A profile with one committed version and one backup."""
        if True:
            root = Path(name)
            runtime = root / "runtime"
            runtime.mkdir()
            hub = root / "hub.kdbx"
            password = "synthetic-history-password"
            create_database(str(hub), password)
            database = PyKeePass(str(hub), password)
            database.add_entry(
                database.root_group, "Synthetic", "user", "secret"
            )
            database.save()
            config_file = root / "config.toml"
            config_file.write_text(
                f"hub = {json.dumps(str(hub))}\n"
                f"key_file = {json.dumps(str(root / 'missing.keyx'))}\n",
                encoding="utf-8",
            )
            config = load_config(
                config_file,
                environ={"HOME": str(root), "XDG_RUNTIME_DIR": str(runtime)},
                hostname="history-test",
            )
            run_directory = ensure_run_dir(
                config.profile,
                xdg_runtime_dir=runtime,
            )
            base_directory = ensure_private_directory(run_directory / "bases")
            digest = inspect_kdbx(hub).sha256
            (base_directory / f"{digest}.kdbx").write_bytes(hub.read_bytes())
            (base_directory / f"{digest}.kdbx").chmod(0o600)
            state = HistoryState()
            state.commit(
                digest,
                (),
                "history-test",
                ("hub:history-test",),
                size=hub.stat().st_size,
            )
            state.save(run_directory / "state.json")
            backup_file(
                hub,
                run_directory / "backups",
                identity="hub:history-test",
            )

            return config, run_directory, password, digest

    def test_history_lists_versions_backups_and_cached_entry_counts(self):
        with tempfile.TemporaryDirectory() as name:
            config, run_directory, password, digest = self.fixture(name)
            result = history_text(
                config,
                run_directory=run_directory,
                credentials=CachedCredentials(password),
            )

            self.assertIn(digest, result)
            self.assertIn("history-test", result)
            self.assertEqual(result.count("entries: 1"), 2)
            self.assertIn("Backups from this boot:", result)

    def test_history_data_is_the_same_history_as_json(self):
        with tempfile.TemporaryDirectory() as name:
            config, run_directory, password, digest = self.fixture(name)
            data = history_data(
                config,
                run_directory=run_directory,
                credentials=CachedCredentials(password),
            )
            text = history_text(
                config,
                run_directory=run_directory,
                credentials=CachedCredentials(password),
            )
            self.assertEqual(json.loads(json.dumps(data)), data)
            self.assertIsNone(data["database"])
            self.assertEqual(data["foreign"], [])
            (version,) = data["versions"]
            self.assertEqual(version["sha"], digest)
            self.assertEqual(version["host"], "history-test")
            self.assertEqual(version["parents"], [])
            self.assertEqual(version["entries"], 1)
            self.assertIsInstance(version["generation"], int)
            (backup,) = data["backups"]
            self.assertEqual(
                (backup["sha256"], backup["entries"]), (digest, 1)
            )
            self.assertNotIn(password, json.dumps(data))
            lines = text.splitlines()
            self.assertTrue(lines[0].startswith("Database: not recorded yet"))
            self.assertEqual(lines[1], "Retained versions:")
            self.assertEqual(
                lines[2],
                f"  {digest}  {version['time']}  history-test  "
                "parents: (root)  entries: 1",
            )
            self.assertEqual(lines[3], "Backups from this boot:")
            self.assertEqual(lines[4], f"  {backup['name']}  entries: 1")
            self.assertEqual(len(lines), 5)

    def test_without_a_cached_password_counts_are_unknown(self):
        with tempfile.TemporaryDirectory() as name:
            config, run_directory, _, _ = self.fixture(name)
            kwargs = {
                "run_directory": run_directory,
                "credentials": CachedCredentials(None),
            }
            data = history_data(config, **kwargs)
            self.assertIsNone(data["versions"][0]["entries"])
            self.assertIsNone(data["backups"][0]["entries"])
            text = history_text(config, **kwargs)
            self.assertEqual(text.count("entries: unavailable"), 2)

    def data(self, config, run_directory, password):
        kwargs = {
            "run_directory": run_directory,
            "credentials": CachedCredentials(password),
        }
        return history_data(config, **kwargs), history_text(config, **kwargs)

    def test_a_damaged_backup_does_not_hide_the_others(self):
        # A race can preserve a file that is no KeePass database.
        with tempfile.TemporaryDirectory() as name:
            config, run_directory, password, digest = self.fixture(name)
            backups = run_directory / "backups"
            (good,) = backups.glob("*.kdbx")
            damaged = bytearray(good.read_bytes())
            damaged[-60] ^= 1
            for stem, content in (
                ("1-junk", b"not a database"),
                ("2-damaged", bytes(damaged)),
                ("3-truncated", good.read_bytes()[:-40]),
            ):
                (backups / f"{stem}.kdbx").write_bytes(content)
                (backups / f"{stem}.kdbx").chmod(0o600)
            (backups / "4-open.kdbx").write_bytes(good.read_bytes())
            (backups / "4-open.kdbx").chmod(0o644)
            data, text = self.data(config, run_directory, password)
            found = {item["name"]: item for item in data["backups"]}
            self.assertEqual(len(found), 5)
            self.assertEqual(found[good.name]["entries"], 1)
            self.assertIsNone(found[good.name]["problem"])
            for stem in ("1-junk", "2-damaged", "3-truncated", "4-open"):
                item = found[f"{stem}.kdbx"]
                self.assertIsNone(item["entries"], stem)
                self.assertTrue(item["problem"], stem)
                self.assertIn(
                    f"  {stem}.kdbx  entries: unavailable "
                    f"({item['problem']})\n",
                    text,
                )
            self.assertIsNone(found["4-open.kdbx"]["sha256"], "not read")
            self.assertEqual(
                found["1-junk.kdbx"]["sha256"],
                hashlib.sha256(b"not a database").hexdigest(),
            )

    def test_a_damaged_base_is_named_at_its_version(self):
        with tempfile.TemporaryDirectory() as name:
            config, run_directory, password, digest = self.fixture(name)
            base = run_directory / "bases" / f"{digest}.kdbx"
            base.write_bytes(b"x" + base.read_bytes()[1:])
            data, text = self.data(config, run_directory, password)
            (version,) = data["versions"]
            self.assertIsNone(version["entries"])
            self.assertIn("wrong hash", version["problem"])
            self.assertIn(version["problem"], text)
            self.assertEqual(data["backups"][0]["entries"], 1)

    def test_a_backup_pruned_meanwhile_is_left_out(self):
        with tempfile.TemporaryDirectory() as name:
            config, run_directory, password, _ = self.fixture(name)
            gone = run_directory / "backups" / "9-gone.kdbx"
            glob = Path.glob

            def listed(path, pattern):
                found = list(glob(path, pattern))
                return found + ([gone] if path == gone.parent else [])

            with patch.object(Path, "glob", listed):
                data, _ = self.data(config, run_directory, password)
            self.assertEqual(len(data["backups"]), 1)


if __name__ == "__main__":
    unittest.main()
