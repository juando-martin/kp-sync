# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""A fake ``udevmon`` command answering as udevmon 0.9.0 does.

The JSON shapes are those of real udevmon 0.9.0 output (``version``,
``devices list``, ``actions list``, ``devices identify``, ``check``,
``status``, ``trigger --wait``), with neutral values.
"""

from __future__ import annotations

import json
import subprocess

FEATURES_0_9 = [
    "dropins",
    "order",
    "lock",
    "retries",
    "notify-on-failure",
    "vars",
    "from-mountpoint",
    "trigger",
    "trigger-wait",
    "trigger-json",
    "trigger-exit-codes",
    "present-json",
    "list-json",
    "check-json",
    "explain-json",
    "identify",
    "edit-dry-run",
    "version-json",
    "env-script-dir",
    "env-state-root",
    "edit",
    "retry-backoff",
    "reload-result",
    "max-workers-commands",
    "shutdown-retries",
    "trigger-output",
    "dropin-script-dir",
    "action-program",
    "apply",
    "status",
    "action-env-cwd",
    "disconnect-surprise",
]

CONFIG_DIR = "/home/user/.config/udevmon"


def device(
    name,
    serial,
    fs_uuid,
    *,
    tags=("keepass",),
    dropin="50-kp-sync",
    status="active",
):
    """One ``devices list --json`` entry."""
    return {
        "name": name,
        "description": "",
        "match": {"fs_uuid": fs_uuid, "drive_serial": serial},
        "strength": "strong",
        "status": status,
        "tags": list(tags),
        "rule_tags": [],
        "exclude_tags": [],
        "vars": {},
        "actions": [],
        "file": _file(dropin),
        "dropin": dropin,
    }


def action(
    name,
    run,
    *,
    tags=("keepass",),
    on=("startup", "mounted"),
    dropin="50-kp-sync",
    program=None,
    lookup=None,
):
    """One ``actions list --json`` entry."""
    if lookup is None:
        lookup = "path" if run[0].startswith("/") else "PATH"
    if program is None and run[0].startswith("/"):
        program = run[0]
    return {
        "name": name,
        "devices": [],
        "tags": list(tags),
        "tag_mode": "any",
        "on": list(on),
        "run": list(run),
        "timeout": 120.0,
        "allow_unnamed": None,
        "enabled": True,
        "detach": False,
        "lock": "keydisk",
        "retries": 0,
        "retry_delay": 1.0,
        "retry_backoff": 1.0,
        "order": 50,
        "notify_on_failure": True,
        "env": {},
        "cwd": None,
        "script_dir": [],
        "program": program,
        "program_lookup": lookup,
        "file": _file(dropin),
        "dropin": dropin,
    }


def _file(dropin):
    if dropin is None:
        return f"{CONFIG_DIR}/config.toml"
    return f"{CONFIG_DIR}/config.d/{dropin}.toml"


def _done(argv, status=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(argv, status, stdout, stderr)


class FakeUdevmon:
    """A runner that answers ``udevmon`` commands; others succeed."""

    def __init__(self):
        self.version = "0.9.0"
        self.features = list(FEATURES_0_9)
        self.installed = True
        self.boundvault = None  # a runner for it, when installed
        self.json_version = True  # False: older than 0.9.0
        self.devices = []
        self.actions = []
        self.identity = {}  # mount point -> (serial, fs_uuid)
        self.check = {"ok": True, "errors": [], "warnings": [], "notes": []}
        self.running = True
        self.daemon_version = "0.9.0"
        self.results = []
        self.trigger_status = 0
        self.trigger_reply = None
        self.apply_status = 0
        self.edit_status = 0
        self.calls = []
        self.applied = []  # (steps, dry_run)

    def udevmon_calls(self):
        """Every udevmon command, without the program name."""
        return [argv[1:] for argv, _ in self.calls if argv[0] == "udevmon"]

    def edits(self):
        """Commands that change something (not listings or previews)."""
        reading = {"version", "--version", "check", "status"}
        listing = (["devices", "list"], ["actions", "list"])
        return [
            words
            for words in self.udevmon_calls()
            if "--dry-run" not in words
            and words[0] not in reading
            and words[:2] not in listing
            and words[:2] != ["devices", "identify"]
        ]

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if argv[0] == "boundvault":
            if self.boundvault is None:
                raise FileNotFoundError("boundvault")
            return self.boundvault(argv, **kwargs)
        if argv[0] != "udevmon":
            return _done(argv)
        if not self.installed:
            raise FileNotFoundError("udevmon")
        words = list(argv[1:])
        if words == ["--version"]:
            return _done(argv, 0, f"{self.version}\n")
        if words == ["version", "--json"]:
            if not self.json_version:
                return _done(argv, 2, "", "udevmon: error: invalid choice")
            reply = {"version": self.version, "features": self.features}
            return _done(argv, 0, json.dumps(reply))
        if words == ["devices", "list", "--json"]:
            return _done(argv, 0, json.dumps(self.devices))
        if words == ["actions", "list", "--json"]:
            return _done(argv, 0, json.dumps(self.actions))
        if words[:2] == ["devices", "identify"]:
            found = self.identity.get(words[2])
            if found is None:
                return _done(
                    argv, 1, "", f"error: {words[2]} is not the mount point"
                )
            serial, fs_uuid = found
            reply = {
                "mountpoint": words[2],
                "fs_uuid": fs_uuid,
                "drive_serial": serial,
                "match": {"fs_uuid": fs_uuid, "drive_serial": serial},
                "problem": None,
                "devices": [],
                "tags": [],
            }
            return _done(argv, 0, json.dumps(reply))
        if words == ["check", "--json"]:
            return _done(
                argv, 0 if self.check.get("ok") else 1, json.dumps(self.check)
            )
        if words == ["status", "--json"]:
            if not self.running:
                reply = {"exit_status": 3, "results": [], "running": False}
                return _done(argv, 3, json.dumps(reply))
            reply = {
                "exit_status": 0,
                "results": self.results,
                "running": True,
                "pid": 4242,
                "version": self.daemon_version,
            }
            return _done(argv, 0, json.dumps(reply))
        if words[0] == "apply":
            dry_run = "--dry-run" in words
            steps = json.loads(kwargs.get("input") or "[]")
            self.applied.append((steps, dry_run))
            if self.apply_status:
                return _done(
                    argv,
                    self.apply_status,
                    "",
                    "error: step 1 failed; nothing was written",
                )
            if dry_run:
                return _done(
                    argv, 0, "--- a\n+++ b\nDry run: nothing was written.\n"
                )
            return _done(argv, 0, f"Applied {len(steps)} step(s).\n")
        if words[0] == "trigger":
            reply = self.trigger_reply or {
                "exit_status": self.trigger_status,
                "ok": self.trigger_status == 0,
                "error": None,
                "message": None,
                "statuses": [],
            }
            return _done(argv, self.trigger_status, json.dumps(reply))
        if "--dry-run" in words:
            return _done(
                argv,
                self.edit_status,
                "--- a\n+++ b\n-[devices.x]\nDry run: nothing was written.\n",
            )
        return _done(
            argv, self.edit_status, "", "refused" * bool(self.edit_status)
        )
