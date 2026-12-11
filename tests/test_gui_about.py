# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The Help menu's About text (PLAN 36); no Qt needed."""

import importlib.metadata
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import kp_sync
from kp_sync.gui import about


class Metadata(dict):
    def get_all(self, key):
        return [
            "Homepage, https://example.org/kp",
            "Documentation, https://docs.example.org/",
            "Bad, http://plain.example/",
        ]


class Distribution:
    def __init__(self, package_file):
        self.package_file = package_file
        self.metadata = Metadata(
            {"Summary": "Synchronize it", "License-Expression": "GPL-3.0"}
        )

    def locate_file(self, name):
        return self.package_file


class AboutTest(unittest.TestCase):
    def installed(self, package_file):
        return patch.object(
            importlib.metadata,
            "distribution",
            return_value=Distribution(package_file),
        )

    def test_from_the_installed_package_metadata(self):
        with self.installed(kp_sync.__file__):
            info = about.project_info(root=None)
        self.assertEqual(info["version"], kp_sync.__version__)
        self.assertIsNone(info["checkout"])
        self.assertEqual(
            info["urls"],
            {
                "Homepage": "https://example.org/kp",
                "Documentation": "https://docs.example.org/",
            },
        )
        text = about.about_text(info, "6.9.0")
        self.assertTrue(text.startswith(f"kp-sync {kp_sync.__version__}\n"))
        self.assertIn("Synchronize it", text)
        self.assertIn(about.COPYRIGHT, text)
        self.assertIn("NO WARRANTY", text)
        self.assertIn("Qt 6.9.0", text)
        self.assertIn("Documentation: https://docs.example.org/", text)
        self.assertNotIn("checkout", text)

    def test_another_installed_release_is_not_this_one(self):
        # Live check: run from a checkout on a machine with a release
        # installed, the window showed the release's metadata.
        with self.installed("/elsewhere/site-packages/kp_sync/__init__.py"):
            info = about.project_info(root=None)
        self.assertEqual(info["urls"], {})
        self.assertNotIn("Synchronize it", about.about_text(info))
        with patch.object(
            importlib.metadata,
            "distribution",
            side_effect=importlib.metadata.PackageNotFoundError,
        ):
            self.assertEqual(about.project_info(root=None)["urls"], {})

    def test_a_checkout_names_its_revision(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "src" / "kp_sync").mkdir(parents=True)
            (root / ".git").mkdir()
            (root / "pyproject.toml").write_text(
                '[project]\ndescription = "From the checkout"\n'
                'license = "GPL-3.0-or-later"\n'
                '[project.urls]\nSource = "https://example.org/src"\n'
            )
            package = str(root / "src" / "kp_sync" / "__init__.py")
            self.assertEqual(about.checkout_root(package), root.resolve())
            (root / ".git").rmdir()
            self.assertIsNone(about.checkout_root(package))
            with self.installed("/elsewhere/kp_sync/__init__.py"):
                info = about.project_info(
                    root=root, revision=lambda _root: "v1.0-2-gabc-dirty"
                )
        self.assertEqual(
            info["checkout"],
            {"revision": "v1.0-2-gabc-dirty", "folder": str(root)},
        )
        self.assertEqual(info["urls"], {"Source": "https://example.org/src"})
        text = about.about_text(info)
        self.assertIn("From the checkout", text)
        self.assertIn("source checkout, not an installed release", text)
        self.assertIn("v1.0-2-gabc-dirty", text)
        self.assertIsNone(about.checkout_root("/usr/lib/kp_sync/__init__.py"))

    def test_revision_from_git_never_waits_for_input(self):
        calls = []

        def runner(argv, **kwargs):
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, 0, "v1.0-3-gabc\n", "")

        self.assertEqual(
            about.checkout_revision(Path("/repo"), runner), "v1.0-3-gabc"
        )
        argv, kwargs = calls[0]
        self.assertEqual(argv[:4], ["git", "-C", "/repo", "describe"])
        self.assertIn("--dirty", argv)
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)

        def missing(argv, **kwargs):
            raise FileNotFoundError("git")

        self.assertEqual(
            about.checkout_revision(Path("/repo"), missing),
            "unknown revision",
        )


if __name__ == "__main__":
    unittest.main()
