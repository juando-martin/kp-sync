# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
import json
import tempfile
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
