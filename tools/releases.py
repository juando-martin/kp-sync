#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""Cut, install and test kp-sync releases.

Run with the interpreter of the environment kp-sync lives in, for
example ``~/.venvs/tools/bin/python tools/releases.py ...``:

``release VERSION SUMMARY``
    On a clean ``main``: bump ``pyproject.toml`` and
    ``src/kp_sync/__init__.py``, name the version and date in the
    headings of the man pages, date the ``## Unreleased`` section of
    ``CHANGES.md``, run the checks, then commit and add an annotated
    ``vVERSION`` tag. Failed checks or a refused commit restore the
    edited files. Only those files are committed: edits made to others
    while the checks run stay uncommitted, and edits made to those
    stop the release and are kept.
``install TAG --profile NAME [--extra gui]``
    Install ``TAG`` from a private export into this interpreter's
    environment (not editable), check the version, then refresh the
    profile's installed units and restart its daemon. First-time
    activation (``service enable daemon --now``) stays manual.
``test TAG --report FILE [--extra gui]``
    Run the focused tests, the full suite and pycodestyle from a
    private export, record the environment and the daemon state before
    and after, and write a Markdown report. With ``--extra gui``, its
    dependencies and every ``tests.test_gui*`` module are tested
    offscreen. The test fails if the
    daemon was restarted or failed meanwhile; an on-demand daemon that
    exited when idle (same start, clean exit) is no change.

Exports live under ``$XDG_RUNTIME_DIR`` and are removed afterwards. None
of these commands contacts endpoints or reads credentials, except that
``install`` restarts the daemon, which then works as usual.
"""

import argparse
import datetime
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CHECK_PATHS = ["src", "tests", "examples", "tools", "docs"]
MAN_PAGES = ("man1/kp-sync.1", "man5/kp-sync-config.5")
FOCUSED_TESTS = [
    "tests.test_compatibility",
    "tests.test_rclone_rcd.RealRcdTest",
]
VERSION = re.compile(r"\d+\.\d+\.\d+")


class ReleaseError(RuntimeError):
    """A release step cannot continue safely."""


def _git(repo: Path, *args: str, run=subprocess.run) -> str:
    result = run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise ReleaseError(
            f"git {' '.join(args)} failed: {result.stderr.strip()}"
        )
    return result.stdout.strip()


def _version_tuple(value: str) -> tuple[int, ...]:
    if not VERSION.fullmatch(value):
        raise ReleaseError(f"{value!r} is not a final version X.Y.Z")
    return tuple(int(part) for part in value.split("."))


def _read_version(repo: Path) -> str:
    text = (repo / "pyproject.toml").read_text(encoding="utf-8")
    match = re.search(r'^version = "([^"]+)"$', text, re.MULTILINE)
    if match is None:
        raise ReleaseError("pyproject.toml has no version line")
    return match.group(1)


def _check_commands(python: str, full: bool) -> list[list[str]]:
    commands = [
        [python, "-m", "black", "--check", "-q", *CHECK_PATHS],
        [
            python,
            "-m",
            "pycodestyle",
            "--config=.pycodestyle",
            *CHECK_PATHS,
        ],
        [python, "-m", "unittest", "-q", "tests.test_documentation"],
    ]
    if full:
        commands.append([python, "tools/run_tests.py"])
    return commands


def _test_environment(directory: Path) -> dict[str, str]:
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(directory / "src")
    environment["TMPDIR"] = os.environ.get(
        "XDG_RUNTIME_DIR", tempfile.gettempdir()
    )
    return environment


def release(
    version: str,
    summary: str,
    *,
    repo: Path = ROOT,
    full_tests: bool = False,
    today: datetime.date | None = None,
    python: str = sys.executable,
    run=subprocess.run,
) -> str:
    """Bump, check, commit and tag ``version``; return the tag name."""
    if not VERSION.fullmatch(version):
        raise ReleaseError("version must look like X.Y.Z")
    tag = f"v{version}"
    if _git(repo, "status", "--porcelain", run=run):
        raise ReleaseError("the working tree has uncommitted changes")
    if _git(repo, "rev-parse", "--abbrev-ref", "HEAD", run=run) != "main":
        raise ReleaseError("releases are cut from main")
    if _git(repo, "tag", "--list", tag, run=run):
        raise ReleaseError(f"tag {tag} already exists")
    current = _read_version(repo)
    if _version_tuple(version) <= _version_tuple(current):
        raise ReleaseError(f"{version} is not newer than {current}")
    changes = repo / "CHANGES.md"
    text = changes.read_text(encoding="utf-8")
    if "\n## Unreleased\n" not in text:
        raise ReleaseError("CHANGES.md has no '## Unreleased' section")
    date = (today or datetime.date.today()).isoformat()
    pyproject = repo / "pyproject.toml"
    init = repo / "src" / "kp_sync" / "__init__.py"
    pages = [repo / "man" / page for page in MAN_PAGES]
    before = {
        path: path.read_text(encoding="utf-8")
        for path in (changes, pyproject, init, *pages)
    }
    edits = {
        changes: text.replace(
            "\n## Unreleased\n", f"\n## {version} ({date})\n", 1
        ),
        pyproject: before[pyproject].replace(
            f'version = "{current}"', f'version = "{version}"', 1
        ),
        init: before[init].replace(
            f'__version__ = "{current}"', f'__version__ = "{version}"', 1
        ),
        **{
            page: re.sub(
                rf'\A(\.TH \S+ \d) "[^"]*" "kp-sync {re.escape(current)}"',
                rf'\1 "{date}" "kp-sync {version}"',
                before[page],
            )
            for page in pages
        },
    }
    for path, contents in edits.items():
        if contents == before[path]:
            raise ReleaseError(
                f"{path.relative_to(repo)} does not hold version {current}"
            )
    names = [str(path.relative_to(repo)) for path in edits]
    try:
        for path, contents in edits.items():
            path.write_text(contents, encoding="utf-8")
        for command in _check_commands(python, full_tests):
            result = run(command, cwd=repo, env=_test_environment(repo))
            if result.returncode != 0:
                raise ReleaseError(f"check failed: {' '.join(command)}")
        if _edited(edits):
            raise ReleaseError("files changed while the checks ran")
        _git(
            repo,
            "commit",
            "-q",
            "-m",
            f"Release {version}",
            "--",
            *names,
            run=run,
        )
    except BaseException as exc:
        kept = _edited(edits)
        for path in edits:
            if path not in kept:
                path.write_text(before[path], encoding="utf-8")
        if kept and isinstance(exc, ReleaseError):
            raise ReleaseError(
                f"{exc}; left as they are, edited meanwhile: "
                + ", ".join(str(path.relative_to(repo)) for path in kept)
            ) from exc
        raise
    message = f"kp-sync {version}: {summary}"
    try:
        _git(repo, "tag", "-a", tag, "-m", message, run=run)
    except ReleaseError as exc:
        raise ReleaseError(
            f"{exc}; the release is committed, only its tag is missing: "
            f"git tag -a {tag} -m {shlex.quote(message)}"
        ) from exc
    return tag


def _edited(edits: dict[Path, str]) -> list[Path]:
    """The files that no longer hold what ``release`` wrote."""
    return [
        path
        for path, contents in edits.items()
        if not path.is_file() or path.read_bytes() != contents.encode("utf-8")
    ]


def export(tag: str, repo: Path, *, run=subprocess.run) -> Path:
    """Extract ``tag`` into a new private runtime directory."""
    _git(repo, "rev-parse", "--verify", f"{tag}^{{commit}}", run=run)
    archive = run(
        ["git", "-C", str(repo), "archive", tag],
        capture_output=True,
    )
    if archive.returncode != 0:
        raise ReleaseError(f"git archive {tag} failed")
    base = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    directory = Path(tempfile.mkdtemp(prefix=f"kp-sync-{tag}.", dir=base))
    try:
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as source:
            source.extractall(directory, filter="data")
    except (OSError, tarfile.TarError) as exc:
        shutil.rmtree(directory, ignore_errors=True)
        raise ReleaseError(f"cannot unpack {tag}: {exc}") from exc
    return directory


PYPI_JSON = "https://pypi.org/pypi/kp-sync/{version}/json"


def fetch_pypi(version: str, *, opener=urllib.request.urlopen) -> Path:
    """Download kp-sync ``version``'s source package from PyPI.

    Verifies its SHA-256 against PyPI's and unpacks it into a new
    private runtime directory, laid out like :func:`export`'s.

    Raises:
        ReleaseError: If the version is unknown, has no source package,
            fails its checksum or is not a kp-sync source tree.
    """
    version = version.removeprefix("v")
    if not VERSION.fullmatch(version):
        raise ReleaseError("version must look like X.Y.Z")
    try:
        with opener(PYPI_JSON.format(version=version), timeout=30) as reply:
            files = json.load(reply).get("urls") or []
        sdist = next(f for f in files if f.get("packagetype") == "sdist")
        with opener(sdist["url"], timeout=300) as reply:
            data = reply.read()
    except StopIteration:
        raise ReleaseError(f"PyPI has no source package of kp-sync {version}")
    except (OSError, ValueError, KeyError) as exc:
        raise ReleaseError(
            f"cannot fetch kp-sync {version} from PyPI: {exc}"
        ) from exc
    if hashlib.sha256(data).hexdigest() != sdist.get("digests", {}).get(
        "sha256"
    ):
        raise ReleaseError(f"kp-sync {version} from PyPI fails its checksum")
    base = os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    directory = Path(
        tempfile.mkdtemp(prefix=f"kp-sync-v{version}-pypi.", dir=base)
    )
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as source:
            source.extractall(directory, filter="data")
        roots = [path for path in directory.iterdir() if path.is_dir()]
        if len(roots) != 1 or not (roots[0] / "pyproject.toml").is_file():
            raise ReleaseError(f"kp-sync {version}: unexpected source package")
        for path in roots[0].iterdir():
            path.rename(directory / path.name)
        roots[0].rmdir()
        project = tomllib.loads((directory / "pyproject.toml").read_text())
        if project["project"].get("version") != version:
            raise ReleaseError(f"kp-sync {version}: version mismatch inside")
    except (OSError, tarfile.TarError, tomllib.TOMLDecodeError) as exc:
        shutil.rmtree(directory, ignore_errors=True)
        raise ReleaseError(f"cannot unpack kp-sync {version}: {exc}") from exc
    except ReleaseError:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    return directory


def _source(tag: str, repo: Path, pypi: bool, run) -> Path:
    """The release's source tree: a Git export, or PyPI's package."""
    return fetch_pypi(tag) if pypi else export(tag, repo, run=run)


def _requirements(directory: Path, extras: tuple[str, ...] = ()) -> list[str]:
    """The runtime and selected extra dependencies in pyproject."""
    text = (directory / "pyproject.toml").read_text(encoding="utf-8")
    project = tomllib.loads(text)["project"]
    requirements = list(project.get("dependencies", []))
    optional = project.get("optional-dependencies", {})
    for extra in extras:
        if extra not in optional:
            raise ReleaseError(f"release has no {extra!r} extra")
        requirements += optional[extra]
    return requirements


def _missing(python: str, requirements: list[str], run) -> list[str]:
    """Requirements whose distribution ``python`` lacks entirely."""
    names = [
        re.match(r"[A-Za-z0-9._-]+", item).group(0) for item in requirements
    ]
    script = (
        "import sys\n"
        "from importlib import metadata\n"
        "for name in sys.argv[1:]:\n"
        "    try:\n"
        "        metadata.distribution(name)\n"
        "    except metadata.PackageNotFoundError:\n"
        "        print(name)\n"
    )
    result = run(
        [python, "-c", script, *names], capture_output=True, text=True
    )
    missing = set(result.stdout.split())
    return [item for item, name in zip(requirements, names) if name in missing]


def _ensure_requirements(
    directory: Path, python: str, run, extras: tuple[str, ...] = ()
) -> list[str]:
    """Install the release's missing dependencies; never upgrade others.

    Plain ``pip install`` of the declared requirements: satisfied ones
    are left as they are (no network needed), missing or too old ones
    are fetched. Returns the requirements that were missing.

    Raises:
        ReleaseError: If pip cannot install them; kp-sync is untouched.
    """
    requirements = _requirements(directory, extras)
    if not requirements:
        return []
    missing = _missing(python, requirements, run)
    result = run(
        [
            python,
            "-m",
            "pip",
            "install",
            "-q",
            "--no-input",
            "--disable-pip-version-check",
            *requirements,
        ]
    )
    if result.returncode != 0:
        raise ReleaseError(
            "could not install the release's dependencies ("
            + ", ".join(missing or requirements)
            + f"); install them with '{python} -m pip install "
            + " ".join(f"'{item}'" for item in (missing or requirements))
            + "' and retry; nothing was changed"
        )
    return missing


def _check_installed(python: str, run) -> None:
    """``pip check`` must report nothing broken for kp-sync itself."""
    result = run(
        [python, "-m", "pip", "check"], capture_output=True, text=True
    )
    problems = [
        line
        for line in (result.stdout or "").splitlines()
        if line.lower().startswith("kp-sync ")
    ]
    if problems:
        raise ReleaseError(
            "kp-sync was installed but its requirements are broken ("
            + "; ".join(problems)
            + "); the daemon was not restarted"
        )


def _unit_name(profile: str) -> str:
    # An empty profile is the default one (kp-sync.service).
    return f"kp-sync@{profile}.service" if profile else "kp-sync.service"


def _profile_args(profile: str) -> list[str]:
    return ["--profile", profile] if profile else []


def _own_entry(entry: Path, profile: str) -> bool:
    """Whether a desktop entry is this profile's and not disabled."""
    if not entry.is_file():
        return False
    try:
        text = entry.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        # Unreadable: leave the entries as they are.
        return False
    settings = {line.replace(" ", "").casefold() for line in text.splitlines()}
    if settings & {"hidden=true", "x-gnome-autostart-enabled=false"}:
        return False
    if profile:
        return f"--profile {profile} " in text
    return "--profile " not in text


def install(
    tag: str,
    *,
    profile: str,
    repo: Path = ROOT,
    restart: bool = True,
    home: Path | None = None,
    python: str = sys.executable,
    run=subprocess.run,
    pypi: bool = False,
    extras: tuple[str, ...] = (),
) -> list[str]:
    """Install ``tag`` and refresh ``profile``; return what was done.

    With ``pypi``, ``tag`` is a version (``X.Y.Z`` or ``vX.Y.Z``) taken
    from PyPI's source package instead of the Git repository. The
    selected extras are installed with ``--no-deps`` after their own
    declared requirements have been installed.
    """
    home = home or Path.home()
    done = []
    # Build in place when the environment has setuptools; otherwise
    # let pip build in isolation, which may download setuptools.
    local_build = (
        run(
            [python, "-c", "import setuptools.build_meta"],
            capture_output=True,
        ).returncode
        == 0
    )
    directory = _source(tag, repo, pypi, run)
    try:
        # Dependencies first, so a failure leaves kp-sync untouched; the
        # release itself stays --no-deps, which never upgrades others.
        for item in _ensure_requirements(directory, python, run, extras):
            done.append(f"installed dependency {item}")
        target = str(directory)
        if extras:
            target += f"[{','.join(extras)}]"
        result = run(
            [
                python,
                "-m",
                "pip",
                "install",
                "-q",
                "--no-deps",
                *(["--no-build-isolation"] if local_build else []),
                target,
            ]
        )
        if result.returncode != 0:
            raise ReleaseError("pip install failed")
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    _check_installed(python, run)
    program = Path(python).parent / "kp-sync"
    link = home / ".local" / "bin" / "kp-sync"
    command = str(link if link.exists() else program)
    version = run([command, "--version"], capture_output=True, text=True)
    expected = f"kp-sync {tag.removeprefix('v')}"
    if version.stdout.strip() != expected:
        raise ReleaseError(
            f"{command} reports {version.stdout.strip()!r}, "
            f"expected {expected!r}"
        )
    done.append(f"installed {expected} ({command})")
    unit = home / ".config" / "systemd" / "user" / _unit_name(profile)
    if not unit.exists():
        done.append(
            f"no units for profile {profile or '(default)'}; activate with "
            f"'{' '.join([command, *_profile_args(profile)])} service "
            "install daemon --desktop' and 'service enable daemon --now'"
        )
        return done
    # --desktop writes both entries: only when that brings back neither
    # one the user removed nor one they disabled or gave away.
    desktop = all(
        _own_entry(home / entry, profile)
        for entry in (
            ".local/share/applications/org.keepassxc.KeePassXC.desktop",
            ".config/autostart/kp-sync-keepassxc.desktop",
        )
    )
    if not desktop:
        done.append("desktop entries left as they are")
    for action in ["install"] + (["restart"] if restart else []):
        argv = [command, *_profile_args(profile), "service", action, "daemon"]
        if action == "install" and desktop:
            argv.append("--desktop")
        if run(argv).returncode != 0:
            raise ReleaseError(f"failed: {' '.join(argv)}")
        done.append(" ".join(argv[1:]))
    return done


def _output(argv: list[str], run, **kwargs) -> str:
    try:
        result = run(argv, capture_output=True, text=True, **kwargs)
    except OSError as exc:
        return f"(unavailable: {exc})"
    return (result.stdout + result.stderr).strip()


def _daemon_state(profile: str, run) -> str:
    return _output(
        [
            "systemctl",
            "--user",
            "show",
            "-p",
            "ActiveState",
            "-p",
            "ActiveEnterTimestamp",
            "-p",
            "MainPID",
            "-p",
            "Result",
            _unit_name(profile),
        ],
        run,
    )


def _daemon_change(before: str, after: str) -> tuple[bool, str]:
    """Judge the daemon's state after a test against before.

    The daemon is on-demand: with nothing holding it, it exits after
    ``idle_exit``, which a long suite can outlast. That is no change
    made by the test. A restart (a newer start, another PID), a failed
    unit or anything else unexplained still fails.

    Returns:
        Whether the test left the daemon alone, and the report's word.
    """
    if before == after:
        return True, "unchanged"

    def fields(text: str) -> dict[str, str]:
        return dict(
            line.split("=", 1) for line in text.splitlines() if "=" in line
        )

    old, new = fields(before), fields(after)
    if (
        old.get("ActiveState") == "active"
        and new.get("ActiveState") == "inactive"
        and new.get("Result") == "success"
        and new.get("ActiveEnterTimestamp")
        and new.get("ActiveEnterTimestamp") == old.get("ActiveEnterTimestamp")
    ):
        return True, "exited when idle"
    return False, "CHANGED"


def test(
    tag: str,
    *,
    report: Path,
    profile: str,
    repo: Path = ROOT,
    python: str = sys.executable,
    run=subprocess.run,
    pypi: bool = False,
    extras: tuple[str, ...] = (),
) -> bool:
    """Test ``tag`` (exported, or from PyPI); write ``report``.

    ``extras`` name the optional dependencies in the test environment;
    ``gui`` also runs every GUI test module offscreen.
    """
    if not report.absolute().parent.is_dir():
        # Known now, not after the whole suite.
        raise ReleaseError(f"no such directory for the report: {report}")
    lines = [
        f"# kp-sync {tag} test report ({socket.gethostname()}, "
        f"{datetime.date.today().isoformat()})",
        "",
    ]
    ok = True
    before = _daemon_state(profile, run)
    directory = _source(tag, repo, pypi, run)
    try:
        lines += [
            "## Extras tested: " + (", ".join(extras) if extras else "none"),
            "",
            "## Environment",
            "```",
        ]
        for argv in (
            ["keepassxc-cli", "--version"],
            ["rclone", "version"],
            [python, "--version"],
            [python, "-c", "import pykeepass; print(pykeepass.__version__)"],
        ):
            first = _output(argv, run).splitlines()
            lines.append(first[0] if first else "(none)")
        lines += ["```", "", "## Daemon before", "```", before, "```", ""]
        missing = _missing(python, _requirements(directory, extras), run)
        if missing:
            ok = False
            lines += [
                "## Dependencies: MISSING",
                "```",
                *missing,
                "```",
                "Install them first: "
                + f"`{python} -m pip install "
                + " ".join(f"'{item}'" for item in missing)
                + "`",
                "",
            ]
        else:
            lines += ["## Dependencies: OK", ""]
        environment = _test_environment(directory)
        checks = [
            ("Focused tests", [python, "-m", "unittest", *FOCUSED_TESTS]),
            (
                "Full suite",
                [python, "tools/run_tests.py"],
            ),
            (
                "pycodestyle",
                [
                    python,
                    "-m",
                    "pycodestyle",
                    "--config=.pycodestyle",
                    *CHECK_PATHS,
                ],
            ),
        ]
        if extras:
            gui_tests = sorted(
                f"tests.{path.stem}"
                for path in (directory / "tests").glob("test_gui*.py")
            )
            if "gui" in extras and not gui_tests:
                raise ReleaseError("release has no GUI tests")
            checks.insert(
                1,
                (
                    "GUI tests (offscreen)",
                    [
                        python,
                        "-m",
                        "unittest",
                        *gui_tests,
                    ],
                ),
            )
        for title, argv in checks:
            check_environment = dict(environment)
            if title.startswith("GUI"):
                check_environment["QT_QPA_PLATFORM"] = "offscreen"
            result = run(
                argv,
                cwd=directory,
                env=check_environment,
                capture_output=True,
                text=True,
            )
            ok = ok and result.returncode == 0
            tail = (result.stdout + result.stderr).strip().splitlines()[-5:]
            lines += [
                f"## {title}: {'OK' if result.returncode == 0 else 'FAILED'}",
                "```",
                *tail,
                "```",
                "",
            ]
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    after = _daemon_state(profile, run)
    alone, change = _daemon_change(before, after)
    ok = ok and alone
    lines += [
        f"## Daemon after: {change}",
        "```",
        after,
        "```",
        "",
        f"**Result: {'PASS' if ok else 'FAIL'}**",
        "",
    ]
    report.write_text("\n".join(lines), encoding="utf-8")
    return ok


def main(argv=None) -> int:
    """Run the command line."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    cut = commands.add_parser("release", help="bump, check, commit, tag")
    cut.add_argument("version")
    cut.add_argument("summary")
    cut.add_argument("--full-tests", action="store_true")
    put = commands.add_parser("install", help="install a tag")
    put.add_argument("tag", help="vX.Y.Z tag (a version with --pypi)")
    put.add_argument(
        "--profile",
        default=socket.gethostname().split(".")[0],
        help="profile to refresh (default: the host name; '' = default)",
    )
    put.add_argument("--no-restart", action="store_true")
    put.add_argument("--extra", action="append", choices=("gui",), default=[])
    check = commands.add_parser("test", help="test a tag, write a report")
    check.add_argument("tag", help="vX.Y.Z tag (a version with --pypi)")
    check.add_argument("--report", type=Path, required=True)
    check.add_argument(
        "--extra", action="append", choices=("gui",), default=[]
    )
    check.add_argument(
        "--profile",
        default=socket.gethostname().split(".")[0],
        help="daemon to watch (default: the host name; '' = default)",
    )
    for command in (cut, put, check):
        command.add_argument("--repo", type=Path, default=ROOT)
    for command in (put, check):
        command.add_argument(
            "--pypi",
            action="store_true",
            help="take the release from PyPI (its verified source package) "
            "instead of the Git repository",
        )
    args = parser.parse_args(argv)
    try:
        if args.command == "release":
            tag = release(
                args.version,
                args.summary,
                repo=args.repo,
                full_tests=args.full_tests,
            )
            print(f"tagged {tag}; push with: git push origin main {tag}")
        elif args.command == "install":
            for line in install(
                args.tag,
                profile=args.profile,
                repo=args.repo,
                restart=not args.no_restart,
                pypi=args.pypi,
                extras=tuple(args.extra),
            ):
                print(line)
        else:
            ok = test(
                args.tag,
                report=args.report,
                profile=args.profile,
                repo=args.repo,
                pypi=args.pypi,
                extras=tuple(args.extra),
            )
            print(f"{'PASS' if ok else 'FAIL'}: report in {args.report}")
            return 0 if ok else 1
    except ReleaseError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
