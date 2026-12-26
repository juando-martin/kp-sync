# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Tests for tools/releases.py, on throwaway repositories and fakes."""

import contextlib
import datetime
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import releases


def _git(repo, *args):
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


class ReleaseRepoTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            dir=os.environ.get("XDG_RUNTIME_DIR")
        )
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name) / "repo"
        (self.repo / "src" / "kp_sync").mkdir(parents=True)
        (self.repo / "pyproject.toml").write_text(
            '[project]\nname = "kp-sync"\nversion = "1.2.3"\n'
        )
        (self.repo / "src" / "kp_sync" / "__init__.py").write_text(
            '"""kp-sync."""\n\n__version__ = "1.2.3"\n'
        )
        for page in releases.MAN_PAGES:
            (self.repo / "man" / page).parent.mkdir(parents=True)
            (self.repo / "man" / page).write_text(
                '.TH KP-SYNC 1 "2026-01-01" "kp-sync 1.2.3" "Commands"\n'
            )
        (self.repo / "CHANGES.md").write_text(
            "# Changes\n\n## Unreleased\n\n- New.\n\n## 1.2.3 (2026-01-01)\n"
        )
        subprocess.run(
            ["git", "init", "-q", "-b", "main", str(self.repo)], check=True
        )
        for key, value in (
            ("user.name", "Test"),
            ("user.email", "test@example.invalid"),
            ("commit.gpgsign", "false"),
            ("tag.gpgsign", "false"),
        ):
            _git(self.repo, "config", key, value)
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "initial")
        self.checks = []

    def runner(self, check_status=0):
        def run(argv, **kwargs):
            if argv[0] == "git":
                return subprocess.run(argv, **kwargs)
            self.checks.append(argv)
            return subprocess.CompletedProcess(argv, check_status, "", "")

        return run

    def release(self, version="1.2.4", **kwargs):
        return releases.release(
            version,
            "a summary",
            repo=self.repo,
            today=datetime.date(2026, 11, 6),
            python=sys.executable,
            run=kwargs.pop("run", self.runner()),
            **kwargs,
        )

    def test_release_bumps_dates_checks_commits_and_tags(self):
        self.assertEqual(self.release(), "v1.2.4")
        self.assertIn(
            'version = "1.2.4"', (self.repo / "pyproject.toml").read_text()
        )
        self.assertIn(
            '__version__ = "1.2.4"',
            (self.repo / "src/kp_sync/__init__.py").read_text(),
        )
        for page in releases.MAN_PAGES:
            self.assertEqual(
                (self.repo / "man" / page).read_text(),
                '.TH KP-SYNC 1 "2026-11-06" "kp-sync 1.2.4" "Commands"\n',
            )
        changes = (self.repo / "CHANGES.md").read_text()
        self.assertIn("## 1.2.4 (2026-11-06)\n\n- New.", changes)
        self.assertNotIn("Unreleased", changes)
        log = subprocess.run(
            ["git", "-C", str(self.repo), "log", "-1", "--format=%s"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        self.assertEqual(log, "Release 1.2.4")
        message = subprocess.run(
            [
                "git",
                "-C",
                str(self.repo),
                "tag",
                "-n1",
                "--list",
                "v1.2.4",
            ],
            capture_output=True,
            text=True,
        ).stdout
        self.assertIn("kp-sync 1.2.4: a summary", message)
        self.assertEqual(len(self.checks), 3)
        self.assertNotIn("run_tests", " ".join(map(" ".join, self.checks)))

    def test_full_tests_run_a_real_suite_command(self):
        tests = self.repo / "tests"
        tests.mkdir()
        (self.repo / "tools").mkdir()
        shutil.copy(
            Path(releases.__file__).with_name("run_tests.py"),
            self.repo / "tools" / "run_tests.py",
        )
        (tests / "__init__.py").write_text("")
        (tests / "test_trivial.py").write_text(
            "import unittest\n\n\nclass T(unittest.TestCase):\n"
            "    def test_ok(self):\n        pass\n"
        )
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "tests")
        suites = []

        def run(argv, **kwargs):
            if "tools/run_tests.py" in argv:
                suites.append(argv)
                return subprocess.run(argv, capture_output=True, **kwargs)
            return self.runner()(argv, **kwargs)

        self.release(full_tests=True, run=run)
        self.assertEqual(len(suites), 1)

    def test_failed_check_restores_files_and_tags_nothing(self):
        with self.assertRaisesRegex(releases.ReleaseError, "check failed"):
            self.release(run=self.runner(check_status=1))
        self.assertIn(
            'version = "1.2.3"', (self.repo / "pyproject.toml").read_text()
        )
        self.assertIn("## Unreleased", (self.repo / "CHANGES.md").read_text())
        status = subprocess.run(
            ["git", "-C", str(self.repo), "status", "--porcelain"],
            capture_output=True,
            text=True,
        ).stdout
        self.assertEqual(status, "")
        tags = subprocess.run(
            ["git", "-C", str(self.repo), "tag"],
            capture_output=True,
            text=True,
        ).stdout
        self.assertEqual(tags, "")

    def test_release_refuses_unsafe_starting_points(self):
        with self.assertRaisesRegex(releases.ReleaseError, "not newer"):
            self.release("1.2.3")
        with self.assertRaisesRegex(releases.ReleaseError, "X.Y.Z"):
            self.release("1.2")
        (self.repo / "notes.txt").write_text("dirty")
        with self.assertRaisesRegex(releases.ReleaseError, "uncommitted"):
            self.release()
        (self.repo / "notes.txt").unlink()
        _git(self.repo, "checkout", "-q", "-b", "feature")
        with self.assertRaisesRegex(releases.ReleaseError, "from main"):
            self.release()
        _git(self.repo, "checkout", "-q", "main")
        (self.repo / "CHANGES.md").write_text("# Changes\n")
        _git(self.repo, "commit", "-q", "-am", "no unreleased")
        with self.assertRaisesRegex(releases.ReleaseError, "Unreleased"):
            self.release()
        self.assertEqual(self.checks, [])

    def contents(self):
        return {
            name: (self.repo / name).read_text()
            for name in (
                "CHANGES.md",
                "pyproject.toml",
                "src/kp_sync/__init__.py",
            )
        }

    def test_versions_that_differ_are_refused(self):
        init = self.repo / "src" / "kp_sync" / "__init__.py"
        init.write_text('__version__ = "1.2.2"\n')
        _git(self.repo, "commit", "-q", "-am", "mismatch")
        before = self.contents()
        with self.assertRaisesRegex(releases.ReleaseError, "__init__.py"):
            self.release()
        self.assertEqual(self.contents(), before)
        self.assertEqual(self.checks, [])

    def test_a_beta_version_on_main_is_refused(self):
        pyproject = self.repo / "pyproject.toml"
        pyproject.write_text(pyproject.read_text().replace("1.2.3", "1.3.0b1"))
        _git(self.repo, "commit", "-q", "-am", "beta")
        with self.assertRaisesRegex(releases.ReleaseError, "1.3.0b1"):
            self.release()

    def refused_by(self, hook):
        path = self.repo / ".git" / "hooks" / hook
        path.parent.mkdir(exist_ok=True)
        path.write_text("#!/bin/sh\nexit 1\n")
        path.chmod(0o755)

    def test_a_refused_commit_restores_the_files(self):
        before = self.contents()
        self.refused_by("pre-commit")
        with self.assertRaisesRegex(releases.ReleaseError, "commit"):
            self.release()
        self.assertEqual(self.contents(), before)
        self.assertEqual(releases._git(self.repo, "status", "--porcelain"), "")

    def test_a_failed_tag_says_the_commit_was_made(self):
        def run(argv, **kwargs):
            if "tag" in argv and "-a" in argv:
                return subprocess.CompletedProcess(argv, 1, "", "no key")
            return self.runner()(argv, **kwargs)

        with self.assertRaisesRegex(
            releases.ReleaseError, "no key.*committed.*git tag -a v1.2.4"
        ):
            self.release(run=run)

    def edited_during_checks(self, name, status):
        (self.repo / "README").write_text("text\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "readme")
        check = self.runner(status)

        def run(argv, **kwargs):
            if argv[0] != "git":
                (self.repo / name).write_text("my edit\n")
            return check(argv, **kwargs)

        return run

    def test_edits_made_during_the_checks_are_not_released(self):
        self.release(run=self.edited_during_checks("README", 0))
        self.assertEqual(
            releases._git(self.repo, "status", "--porcelain"), "M README"
        )

    def test_edits_to_the_released_files_stop_it_and_are_kept(self):
        for status in (0, 1):
            with self.subTest(status=status):
                with self.assertRaises(releases.ReleaseError) as caught:
                    self.release(
                        run=self.edited_during_checks("CHANGES.md", status)
                    )
                self.assertIn("CHANGES.md", str(caught.exception))
                after = self.contents()
                self.assertEqual(after["CHANGES.md"], "my edit\n")
                self.assertIn('"1.2.3"', after["pyproject.toml"])
                _git(self.repo, "checkout", "-q", "--", "CHANGES.md")
                _git(self.repo, "rm", "-q", "README")
                _git(self.repo, "commit", "-q", "-m", "again")

    def test_a_missing_report_directory_is_refused_first(self):
        with self.assertRaisesRegex(releases.ReleaseError, "directory"):
            releases.test(
                "v1.2.4",
                report=self.repo / "missing" / "report.md",
                profile="alpha",
                run=self.runner(),
            )
        self.assertEqual(self.checks, [])

    def test_export_extracts_the_tag_into_runtime_storage(self):
        _git(self.repo, "tag", "-a", "v1.2.3", "-m", "old")
        directory = releases.export("v1.2.3", self.repo)
        self.addCleanup(subprocess.run, ["rm", "-rf", str(directory)])
        self.assertTrue((directory / "pyproject.toml").is_file())
        if os.environ.get("XDG_RUNTIME_DIR"):
            self.assertEqual(
                directory.parent, Path(os.environ["XDG_RUNTIME_DIR"])
            )
        with self.assertRaises(releases.ReleaseError):
            releases.export("v9.9.9", self.repo)


PYPROJECT = (
    '[project]\nname = "kp-sync"\n'
    'dependencies = ["argcomplete>=3.0", "linux-keyctl"]\n'
    "[project.optional-dependencies]\n"
    'gui = ["PySide6-Essentials>=6.5", "tomlkit>=0.12"]\n'
)


class InstallTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(
            dir=os.environ.get("XDG_RUNTIME_DIR")
        )
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.calls = []
        self.probes = []
        self.exported = []
        # Dependency handling, recorded apart from the main commands.
        self.missing = []
        self.dependency_installs = []
        self.dependency_status = 0
        self.check_output = ""

    def fake_run(self, version="kp-sync 1.2.4", setuptools=True):
        def run(argv, **kwargs):
            if "import setuptools.build_meta" in argv:
                self.probes.append(argv)
                status = 0 if setuptools else 1
                return subprocess.CompletedProcess(argv, status, "", "")
            if argv[1] == "-c":  # which dependencies are missing
                found = "\n".join(n for n in argv[3:] if n in self.missing)
                return subprocess.CompletedProcess(argv, 0, found, "")
            if argv[1:4] == ["-m", "pip", "install"] and (
                "--no-deps" not in argv
            ):
                self.dependency_installs.append(argv)
                return subprocess.CompletedProcess(
                    argv, self.dependency_status, "", ""
                )
            if argv[1:4] == ["-m", "pip", "check"]:
                return subprocess.CompletedProcess(
                    argv, 1 if self.check_output else 0, self.check_output, ""
                )
            self.calls.append(argv)
            stdout = version + "\n" if "--version" in argv else ""
            return subprocess.CompletedProcess(argv, 0, stdout, "")

        return run

    def install(self, **kwargs):
        def export(tag, repo, run):
            directory = self.home / "export"
            directory.mkdir()
            (directory / "pyproject.toml").write_text(PYPROJECT)
            self.exported.append(directory)
            return directory

        original = releases.export
        releases.export = export
        self.addCleanup(setattr, releases, "export", original)
        return releases.install(
            "v1.2.4",
            profile="beta",
            home=self.home,
            python=str(self.home / "venv/bin/python"),
            run=kwargs.pop("run", self.fake_run()),
            **kwargs,
        )

    def installed_units(self, desktop):
        unit = self.home / ".config/systemd/user/kp-sync@beta.service"
        unit.parent.mkdir(parents=True)
        unit.write_text("[Service]\n")
        if desktop:
            for name in (
                ".local/share/applications/org.keepassxc.KeePassXC.desktop",
                ".config/autostart/kp-sync-keepassxc.desktop",
            ):
                entry = self.home / name
                entry.parent.mkdir(parents=True)
                entry.write_text("Exec=kp-sync --profile beta run\n")

    def test_install_refreshes_units_with_desktop_and_restarts(self):
        self.installed_units(desktop=True)
        done = self.install()
        program = str(self.home / "venv/bin/kp-sync")
        self.assertIn("--no-deps", self.calls[0])
        self.assertIn("--no-build-isolation", self.calls[0])
        self.assertEqual(len(self.probes), 1)
        self.assertEqual(self.calls[1], [program, "--version"])
        self.assertEqual(
            self.calls[2],
            [
                program,
                "--profile",
                "beta",
                "service",
                "install",
                "daemon",
                "--desktop",
            ],
        )
        self.assertEqual(
            self.calls[3],
            [program, "--profile", "beta", "service", "restart", "daemon"],
        )
        self.assertFalse(self.exported[0].exists())
        self.assertIn("installed kp-sync 1.2.4", done[0])

    def test_install_leaves_removed_or_disabled_desktop_entries(self):
        self.installed_units(desktop=True)
        own = "Exec=kp-sync --profile beta run\n"
        for name in (
            ".config/autostart/kp-sync-keepassxc.desktop",
            ".local/share/applications/org.keepassxc.KeePassXC.desktop",
        ):
            for text in (
                None,
                own + "X-GNOME-Autostart-enabled=false\n",
                own + "Hidden = true\n",
                own.replace("beta", "other"),
            ):
                with self.subTest(text, entry=name):
                    entry = self.home / name
                    if text is None:
                        entry.unlink()
                    else:
                        entry.write_text(text)
                    self.calls.clear()
                    done = self.install()
                    self.assertEqual(self.calls[2][-2:], ["install", "daemon"])
                    self.assertIn("desktop entries left as they are", done)
            # Unreadable or not UTF-8: left as it is, units still done.
            entry = self.home / name
            for damage in ("encoding", "mode"):
                with self.subTest(damage, entry=name):
                    if damage == "encoding":
                        entry.write_bytes("Name=Caf\xe9\n".encode("latin-1"))
                    else:
                        entry.write_text(own)
                        entry.chmod(0)
                    self.calls.clear()
                    done = self.install()
                    entry.chmod(0o600)
                    self.assertEqual(self.calls[2][-2:], ["install", "daemon"])
                    self.assertIn("desktop entries left as they are", done)
            (self.home / name).write_text(own)
        self.calls.clear()
        self.install()
        self.assertIn("--desktop", self.calls[2])

    def test_install_prefers_the_local_bin_link_and_can_skip_restart(self):
        self.installed_units(desktop=False)
        link = self.home / ".local/bin/kp-sync"
        link.parent.mkdir(parents=True)
        link.write_text("")
        self.install(restart=False)
        self.assertEqual(self.calls[1], [str(link), "--version"])
        self.assertEqual(self.calls[2][-2:], ["install", "daemon"])
        self.assertEqual(len(self.calls), 3)

    def test_install_handles_the_default_profile(self):
        unit = self.home / ".config/systemd/user/kp-sync.service"
        unit.parent.mkdir(parents=True)
        unit.write_text("[Service]\n")
        original = releases.export
        releases.export = lambda tag, repo, run: self.home / "export"
        (self.home / "export").mkdir()
        (self.home / "export" / "pyproject.toml").write_text(PYPROJECT)
        self.addCleanup(setattr, releases, "export", original)
        releases.install(
            "v1.2.4",
            profile="",
            home=self.home,
            python=str(self.home / "venv/bin/python"),
            run=self.fake_run(),
        )
        program = str(self.home / "venv/bin/kp-sync")
        self.assertEqual(
            self.calls[2:],
            [
                [program, "service", "install", "daemon"],
                [program, "service", "restart", "daemon"],
            ],
        )
        self.assertEqual(releases._unit_name(""), "kp-sync.service")

    def test_install_builds_in_isolation_without_setuptools(self):
        self.install(run=self.fake_run(setuptools=False))
        self.assertIn("--no-deps", self.calls[0])
        self.assertNotIn("--no-build-isolation", self.calls[0])

    def test_install_accepts_the_gui_extra_after_its_dependencies(self):
        self.missing = ["PySide6-Essentials>=6.5", "tomlkit>=0.12"]
        self.install(extras=("gui",))
        self.assertEqual(
            self.dependency_installs[0][-4:],
            [
                "argcomplete>=3.0",
                "linux-keyctl",
                "PySide6-Essentials>=6.5",
                "tomlkit>=0.12",
            ],
        )
        self.assertTrue(self.calls[0][-1].endswith("/export[gui]"))
        self.assertIn("--no-deps", self.calls[0])

    def test_install_without_units_only_explains_activation(self):
        done = self.install()
        self.assertEqual(len(self.calls), 2)
        self.assertIn("service enable daemon --now", done[-1])

    def test_install_fetches_only_missing_dependencies_first(self):
        self.installed_units(desktop=False)
        self.missing = ["linux-keyctl"]
        done = self.install()
        # Plain pip install of the requirements, before kp-sync:
        # satisfied ones stay as they are, missing ones are fetched.
        self.assertEqual(
            self.dependency_installs[0][-2:],
            ["argcomplete>=3.0", "linux-keyctl"],
        )
        self.assertNotIn("--upgrade", self.dependency_installs[0])
        self.assertIn("--no-deps", self.calls[0])
        self.assertIn("installed dependency linux-keyctl", done)

    def test_install_stops_before_kp_sync_when_dependencies_fail(self):
        self.installed_units(desktop=False)
        self.missing = ["linux-keyctl"]
        self.dependency_status = 1
        with self.assertRaisesRegex(
            releases.ReleaseError, "linux-keyctl.*nothing was changed"
        ):
            self.install()
        self.assertEqual(self.calls, [])  # kp-sync never installed
        self.assertFalse(self.exported[0].exists())

    def test_install_does_not_restart_with_broken_requirements(self):
        self.installed_units(desktop=False)
        self.check_output = (
            "types-flask 1.0 requires flask, which is not installed.\n"
            "kp-sync 1.2.4 requires linux-keyctl, which is not installed.\n"
        )
        with self.assertRaisesRegex(
            releases.ReleaseError, "requires linux-keyctl.*not restarted"
        ):
            self.install()
        self.assertEqual(len(self.calls), 1)  # only the kp-sync install
        # Unrelated problems elsewhere in the environment do not block.
        self.calls.clear()
        self.check_output = (
            "types-flask 1.0 requires flask, which is not installed.\n"
        )
        (
            (self.home / "export").rmdir()
            if (self.home / "export").exists()
            else None
        )
        self.install()
        self.assertEqual(self.calls[-1][-2:], ["restart", "daemon"])

    def test_install_stops_on_a_version_mismatch(self):
        self.installed_units(desktop=False)
        with self.assertRaisesRegex(releases.ReleaseError, "expected"):
            self.install(run=self.fake_run(version="kp-sync 1.2.3"))
        self.assertEqual(len(self.calls), 2)


class PyPITest(unittest.TestCase):
    """`--pypi`: the verified source package replaces the export."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory(
            dir=os.environ.get("XDG_RUNTIME_DIR")
        )
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.env = patch.dict(os.environ, {"XDG_RUNTIME_DIR": temp.name})
        self.env.start()
        self.addCleanup(self.env.stop)

    def sdist(self, version="1.2.4", inner="1.2.4"):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            for name, text in (
                ("pyproject.toml", f'[project]\nversion = "{inner}"\n'),
                ("src/kp_sync/__init__.py", "__version__ = 'x'\n"),
            ):
                data = text.encode()
                info = tarfile.TarInfo(f"kp_sync-{version}/{name}")
                info.size = len(data)
                archive.addfile(info, io.BytesIO(data))
        return buffer.getvalue()

    def opener(self, data, *, sha256=None, sdist=True, fail=None):
        index = {
            "urls": [
                {"packagetype": "bdist_wheel", "url": "w", "digests": {}},
                *(
                    [
                        {
                            "packagetype": "sdist",
                            "url": "https://files.example/s.tar.gz",
                            "digests": {
                                "sha256": sha256
                                or hashlib.sha256(data).hexdigest()
                            },
                        }
                    ]
                    if sdist
                    else []
                ),
            ]
        }
        self.urls = []

        def opener(url, timeout):
            self.urls.append(url)
            if fail is not None:
                raise fail
            body = json.dumps(index).encode() if "pypi.org" in url else data
            return contextlib.closing(io.BytesIO(body))

        return opener

    def test_fetch_unpacks_like_an_export(self):
        data = self.sdist()
        directory = releases.fetch_pypi("v1.2.4", opener=self.opener(data))
        self.addCleanup(shutil.rmtree, directory)
        self.assertEqual(
            self.urls[0], "https://pypi.org/pypi/kp-sync/1.2.4/json"
        )
        self.assertTrue((directory / "pyproject.toml").is_file())
        self.assertTrue((directory / "src/kp_sync/__init__.py").is_file())
        self.assertEqual(directory.parent, self.root)

    def test_fetch_refuses_bad_packages_and_leaves_nothing(self):
        data = self.sdist()
        cases = (
            ("1.2", self.opener(data), "X.Y.Z"),
            ("1.2.4", self.opener(data, sha256="0" * 64), "checksum"),
            ("1.2.4", self.opener(data, sdist=False), "no source package"),
            ("1.2.4", self.opener(data, fail=OSError("404")), "cannot fetch"),
            (
                "1.2.4",
                self.opener(self.sdist(inner="9.9.9")),
                "version mismatch",
            ),
        )
        for version, opener, message in cases:
            with self.subTest(message=message):
                with self.assertRaisesRegex(releases.ReleaseError, message):
                    releases.fetch_pypi(version, opener=opener)
                self.assertEqual(list(self.root.iterdir()), [])

    def test_install_and_test_take_the_pypi_source(self):
        fetched = []

        def fetch(version, **kwargs):
            fetched.append(version)
            directory = self.root / f"src-{len(fetched)}"
            directory.mkdir()
            (directory / "pyproject.toml").write_text(PYPROJECT)
            return directory

        def export(*args, **kwargs):
            raise AssertionError("no Git export with --pypi")

        def run(argv, **kwargs):
            if "--version" in argv:
                return subprocess.CompletedProcess(
                    argv, 0, "kp-sync 1.2.4\n", ""
                )
            return subprocess.CompletedProcess(argv, 0, "", "")

        with (
            patch.object(releases, "fetch_pypi", fetch),
            patch.object(releases, "export", export),
        ):
            done = releases.install(
                "1.2.4",
                profile="alpha",
                home=self.root,
                python=str(self.root / "venv/bin/python"),
                run=run,
                pypi=True,
            )
            self.assertIn("installed kp-sync 1.2.4", done[0])
            report = self.root / "report.md"
            releases.test(
                "1.2.4", report=report, profile="alpha", run=run, pypi=True
            )
        self.assertEqual(fetched, ["1.2.4", "1.2.4"])
        self.assertTrue(report.is_file())

    def test_command_line_passes_pypi(self):
        with patch.object(releases, "install", return_value=[]) as install:
            self.assertEqual(
                releases.main(
                    ["install", "0.6.0", "--pypi", "--profile", "z"]
                ),
                0,
            )
        self.assertTrue(install.call_args.kwargs["pypi"])
        with patch.object(releases, "install", return_value=[]) as install:
            self.assertEqual(
                releases.main(
                    [
                        "install",
                        "0.6.0",
                        "--profile",
                        "z",
                        "--extra",
                        "gui",
                    ]
                ),
                0,
            )
        self.assertEqual(install.call_args.kwargs["extras"], ("gui",))
        report = self.root / "report.md"
        with patch.object(releases, "test", return_value=True) as test:
            self.assertEqual(
                releases.main(
                    [
                        "test",
                        "0.6.0",
                        "--profile",
                        "z",
                        "--report",
                        str(report),
                        "--extra",
                        "gui",
                    ]
                ),
                0,
            )
        self.assertEqual(test.call_args.kwargs["extras"], ("gui",))


def _daemon(
    state="active",
    start="Wed 2026-12-02 10:43:44 CET",
    pid=9119,
    result="success",
):
    """``systemctl show`` output for the profile's daemon."""
    return (
        f"ActiveState={state}\nActiveEnterTimestamp={start}\n"
        f"MainPID={pid}\nResult={result}"
    )


class DaemonChangeTest(unittest.TestCase):
    """The test leaves the daemon alone; an idle exit is no change."""

    LATER = "Wed 2026-12-02 10:50:01 CET"

    def test_unchanged_and_an_idle_exit_pass(self):
        self.assertEqual(
            releases._daemon_change(_daemon(), _daemon()), (True, "unchanged")
        )
        self.assertEqual(
            releases._daemon_change(
                _daemon(), _daemon(state="inactive", pid=0)
            ),
            (True, "exited when idle"),
        )

    def test_a_restart_or_a_failure_still_fails(self):
        for after in (
            # Restarted: a newer start, another PID.
            _daemon(start=self.LATER, pid=9200),
            # Restarted, then exited when idle.
            _daemon(state="inactive", start=self.LATER, pid=0),
            # Exited with an error, or the unit failed.
            _daemon(state="inactive", pid=0, result="exit-code"),
            _daemon(state="failed", pid=0, result="exit-code"),
            # Still stopping, or unreadable.
            _daemon(state="deactivating"),
            "",
        ):
            with self.subTest(after=after):
                self.assertEqual(
                    releases._daemon_change(_daemon(), after),
                    (False, "CHANGED"),
                )

    def test_a_failed_unit_reset_during_the_test_fails(self):
        before = _daemon(state="failed", pid=0, result="exit-code")
        self.assertEqual(
            releases._daemon_change(before, _daemon(state="inactive", pid=0)),
            (False, "CHANGED"),
        )

    def test_a_daemon_started_during_the_test_fails(self):
        before = _daemon(state="inactive", pid=0, start="")
        self.assertEqual(
            releases._daemon_change(before, _daemon(start=self.LATER)),
            (False, "CHANGED"),
        )


class TestReportTest(unittest.TestCase):
    def test_report_records_results_and_daemon_state(self):
        with tempfile.TemporaryDirectory(
            dir=os.environ.get("XDG_RUNTIME_DIR")
        ) as name:
            root = Path(name)
            states = iter(["MainPID=1", "MainPID=1", "MainPID=1", "PID=2"])

            def run(argv, **kwargs):
                if argv[0] == "systemctl":
                    return subprocess.CompletedProcess(
                        argv, 0, next(states), ""
                    )
                if argv[1] == "-c" and "metadata" in argv[2]:
                    return subprocess.CompletedProcess(
                        argv, 0, "\n".join(missing), ""
                    )
                status = 1 if "pycodestyle" in argv and fail else 0
                return subprocess.CompletedProcess(argv, status, "Ran 5\n", "")

            def export(tag, repo, run):
                directory = root / f"export-{len(list(root.iterdir()))}"
                directory.mkdir()
                (directory / "pyproject.toml").write_text(PYPROJECT)
                (directory / "tests").mkdir()
                (directory / "tests" / "test_gui_window.py").write_text("")
                return directory

            original = releases.export
            releases.export = export
            self.addCleanup(setattr, releases, "export", original)
            report = root / "report.md"
            fail = False
            missing = []
            self.assertTrue(
                releases.test(
                    "v1.2.4", report=report, profile="alpha", run=run
                )
            )
            text = report.read_text()
            self.assertIn("## Full suite: OK", text)
            self.assertIn("## Daemon after: unchanged", text)
            self.assertIn("**Result: PASS**", text)
            states = iter(["MainPID=1", "MainPID=1"])
            commands = []

            def gui_run(argv, **kwargs):
                commands.append((argv, kwargs))
                return run(argv, **kwargs)

            with patch.dict(os.environ, {"QT_QPA_PLATFORM": "x11"}):
                self.assertTrue(
                    releases.test(
                        "v1.2.4",
                        report=report,
                        profile="alpha",
                        run=gui_run,
                        extras=("gui",),
                    )
                )
            gui = [
                (argv, kwargs)
                for argv, kwargs in commands
                if "tests.test_gui_window" in argv
            ]
            self.assertEqual(len(gui), 1)
            self.assertEqual(gui[0][1]["env"]["QT_QPA_PLATFORM"], "offscreen")
            text = report.read_text()
            self.assertIn("## Extras tested: gui", text)
            self.assertIn("## GUI tests (offscreen): OK", text)
            states = iter([_daemon(), _daemon(state="inactive", pid=0)])
            self.assertTrue(
                releases.test(
                    "v1.2.4", report=report, profile="alpha", run=run
                )
            )
            text = report.read_text()
            self.assertIn("## Daemon after: exited when idle", text)
            self.assertIn("**Result: PASS**", text)
            # Everything else passes: a restart alone fails the test.
            states = iter([_daemon(), _daemon(start="later", pid=2)])
            self.assertFalse(
                releases.test(
                    "v1.2.4", report=report, profile="alpha", run=run
                )
            )
            text = report.read_text()
            self.assertIn("## Full suite: OK", text)
            self.assertIn("## Daemon after: CHANGED", text)
            self.assertIn("**Result: FAIL**", text)
            states = iter(["MainPID=1", "PID=2"])
            fail = True
            self.assertFalse(
                releases.test(
                    "v1.2.4", report=report, profile="alpha", run=run
                )
            )
            text = report.read_text()
            self.assertIn("## pycodestyle: FAILED", text)
            self.assertIn("## Daemon after: CHANGED", text)
            self.assertIn("**Result: FAIL**", text)
            states = iter(["MainPID=1", "MainPID=1"])
            fail, missing = False, ["linux-keyctl"]
            self.assertFalse(
                releases.test(
                    "v1.2.4", report=report, profile="alpha", run=run
                )
            )
            text = report.read_text()
            self.assertIn("## Dependencies: MISSING", text)
            self.assertIn("pip install 'linux-keyctl'", text)


if __name__ == "__main__":
    unittest.main()
