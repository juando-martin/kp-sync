# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The Help menu's About text (PLAN 36); no Qt needed."""

import importlib.metadata
import unittest
from unittest.mock import patch

import kp_sync
from kp_sync.gui import about


class AboutTest(unittest.TestCase):
    def test_from_the_package_metadata(self):
        metadata = {
            "Summary": "Synchronize it",
            "License-Expression": "GPL-3.0-or-later",
        }

        class Metadata(dict):
            def get_all(self, key):
                return [
                    "Homepage, https://example.org/kp",
                    "Documentation, https://docs.example.org/",
                    "Bad, http://plain.example/",
                ]

        with patch.object(
            importlib.metadata, "metadata", return_value=Metadata(metadata)
        ):
            info = about.project_info()
        self.assertEqual(info["version"], kp_sync.__version__)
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

    def test_a_checkout_without_metadata_has_no_links(self):
        with patch.object(
            importlib.metadata,
            "metadata",
            side_effect=importlib.metadata.PackageNotFoundError,
        ):
            info = about.project_info()
        self.assertEqual(info["urls"], {})
        self.assertNotIn("https://", about.about_text(info))


if __name__ == "__main__":
    unittest.main()
