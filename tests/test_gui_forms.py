# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Settings records as forms (PLAN 34, 35): conversions; no Qt."""

import unittest

from kp_sync.gui import forms
from tests.test_gui import HAVE_QT, QtCase


class FormsTest(unittest.TestCase):
    def test_endpoint_round_trip(self):
        value = {
            "name": "cloud",
            "type": "rclone",
            "remote": "Drive:kp/pass.kdbx",
            "probe": ["rclone", "lsjson", "--hash", "{remote}"],
            "reach_check": False,
            "timeout": 45,
            "enabled": False,
        }
        shown, other = forms.texts(value, forms.ENDPOINT)
        self.assertEqual(other, {})
        self.assertEqual(shown["probe"], "rclone lsjson --hash '{remote}'")
        self.assertEqual(shown["reach_check"], "false")
        self.assertEqual(shown["enabled"], "false")
        self.assertEqual(forms.record(shown, other, forms.ENDPOINT), value)

    def test_an_empty_list_in_the_file_is_not_the_default(self):
        # process = [] turns off a predefined application's process
        # names; an edit of another field must not bring them back.
        value = {"command": ["keepassxc", "{file}"], "process": []}
        shown, other = forms.texts(value, forms.APP)
        self.assertNotIn("process", shown)
        self.assertEqual(forms.record(shown, other, forms.APP), value)
        shown["process"] = "keepassxc"
        self.assertEqual(
            forms.record(shown, other, forms.APP)["process"], ["keepassxc"]
        )

    def test_empty_texts_keep_the_default_and_type_drops_keys(self):
        shown = {
            "name": "stick",
            "type": "file",
            "path": "/media/key/pass.kdbx",
            "remote": "left over from rclone",
            "timeout": "",
            "reach_check": "auto",
        }
        self.assertEqual(
            forms.record(shown, {}, forms.ENDPOINT),
            {"name": "stick", "type": "file", "path": "/media/key/pass.kdbx"},
        )

    def test_command_words_and_quoting(self):
        shown = {
            "name": "ssh",
            "type": "command",
            "fetch": "scp 'host:my file.kdbx' {file}",
            "store": "scp {file} host:pass.kdbx",
            "probe_is_content_hash": "true",
            "timeout": "2.5",
        }
        value = forms.record(shown, {}, forms.ENDPOINT)
        self.assertEqual(
            value["fetch"], ["scp", "host:my file.kdbx", "{file}"]
        )
        self.assertIs(value["probe_is_content_hash"], True)
        self.assertEqual(value["timeout"], 2.5)
        back, _ = forms.texts(value, forms.ENDPOINT)
        self.assertEqual(
            forms.record(back, {}, forms.ENDPOINT)["fetch"], value["fetch"]
        )

    def test_refusals_name_the_field(self):
        cases = (
            ({"type": "file"}, "Name: required"),
            ({"name": "x", "type": "command", "store": "s {file}"}, "Fetch"),
            ({"name": "x", "type": "file", "timeout": "soon"}, "Timeout"),
            ({"name": "x", "type": "file", "enabled": "yes"}, "Enabled"),
            ({"name": "x", "type": "nfs"}, "Type"),
            (
                {
                    "name": "x",
                    "type": "command",
                    "fetch": "a 'b",
                    "store": "s",
                },
                "Fetch",
            ),
        )
        for shown, field in cases:
            with self.subTest(shown=shown):
                with self.assertRaisesRegex(forms.FormError, field):
                    forms.record(shown, {}, forms.ENDPOINT)

    def test_unknown_keys_are_kept(self):
        shown, other = forms.texts(
            {"command": ["kp", "{file}"], "future": 1}, forms.APP
        )
        self.assertEqual(other, {"future": 1})
        self.assertEqual(
            forms.record(shown, other, forms.APP),
            {"command": ["kp", "{file}"], "future": 1},
        )

    def test_app_and_session(self):
        shown = {"process": "keepassxc, KeePassXC ,", "discover": "false"}
        self.assertEqual(
            forms.record(shown, {}, forms.APP),
            {"process": ["keepassxc", "KeePassXC"], "discover": False},
        )
        self.assertEqual(
            forms.record(
                {"target": "bob@host", "mode": "rw", "unconfined": ""},
                {},
                forms.SESSION,
            ),
            {"target": "bob@host", "mode": "rw"},
        )


@unittest.skipUnless(HAVE_QT, "PySide6 is not installed")
class RecordFormTest(QtCase):
    def test_endpoint_type_shows_its_fields(self):
        from kp_sync.gui.wizards import RecordForm

        value = {"name": "cloud", "type": "rclone", "remote": "D:kp"}
        form = RecordForm(forms.ENDPOINT, value)
        self.addCleanup(form.deleteLater)
        visible = form.form.isRowVisible
        widgets = form.widgets
        self.assertTrue(visible(widgets["remote"]))
        self.assertFalse(visible(widgets["path"]))
        self.assertTrue(visible(widgets["timeout"]))
        self.assertEqual(form.value(), value)
        self.assertEqual(widgets["timeout"].placeholderText(), "30")
        self.assertEqual(widgets["enabled"].currentText(), "Default (true)")
        widgets["type"].setCurrentIndex(widgets["type"].findData("file"))
        self.assertFalse(visible(widgets["remote"]))
        self.assertTrue(visible(widgets["path"]))
        widgets["timeout"].setText("never")
        with self.assertRaisesRegex(forms.FormError, "Timeout"):
            form.value()
        widgets["timeout"].setText("")
        widgets["path"].setText("/media/key/pass.kdbx")
        self.assertEqual(
            form.value(),
            {"name": "cloud", "type": "file", "path": "/media/key/pass.kdbx"},
        )

    def test_a_bad_value_is_not_saved(self):
        from kp_sync.gui.wizards import SettingsRecordDialog

        saved = []
        dialog = SettingsRecordDialog(
            "Edit application",
            {"command": ["keepassxc"]},
            lambda *args: saved.append(args),
            name="keepassxc",
            fields=forms.APP,
        )
        self.addCleanup(dialog.deleteLater)
        dialog.form.widgets["command"].setText("keepassxc 'unclosed")
        dialog.save_button.click()
        self.assertIn("Command", dialog.message.text())
        self.assertEqual(saved, [])


if __name__ == "__main__":
    unittest.main()
