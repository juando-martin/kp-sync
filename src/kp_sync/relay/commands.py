# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""``kp-sync relay users|cert|check``."""

import getpass
import ipaddress
import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from kp_sync import log, remote_bootstrap
from kp_sync.paths import ensure_private_directory
from kp_sync.relay import users
from kp_sync.relay.channel import ssh_argv
from kp_sync.relay.settings import python_hint, relay_directory


def users_file(config, relay=None, file=None):
    """The users file to manage.

    ``file``, relay ``relay``'s, the one all configured relays share, or
    the default one without relays.

    Raises:
        UsersError: ``relay`` is not configured, or the relays use
            different files and none was chosen.
    """
    if file:
        return Path(file).expanduser()
    if relay is not None:
        if relay not in config.relays:
            raise users.UsersError(f"no configured relay named {relay!r}")
        return config.relays[relay]["users_file"]
    files = {settings["users_file"] for settings in config.relays.values()}
    if len(files) > 1:
        raise users.UsersError(
            "the relays use different users files; choose one with "
            "--relay NAME or --file PATH"
        )
    return files.pop() if files else relay_directory(Path.home()) / "users"


def users_command(
    config, action, name=None, file=None, *, relay=None, ask=None
):
    """Add, remove or list users of the users file; return the status.

    ``add`` asks the password twice on the terminal, never in argv.
    """
    try:
        path = users_file(config, relay, file)
        if action == "list":
            for user in users.load(path):
                print(user)
            return 0
        if not name:
            raise users.UsersError(f"{action} needs a user name")
        if action == "remove":
            if not users.remove(path, name):
                log.error(f"no user {name!r} in {path}")
                return 1
            log.info(f"removed {name} from {path}")
            return 0
        ask = ask or getpass.getpass
        password = ask(f"Password for {name}: ")
        if password != ask("Repeat it: "):
            log.error("the passwords differ")
            return 1
        users.add(path, name, password)
        log.info(f"saved {name} in {path}")
        return 0
    except users.UsersError as exc:
        log.error(str(exc))
        return 1


def cert_command(
    config, name, hostname, *, days=825, force=False, runner=subprocess.run
):
    """Create a self-signed certificate and key for relay ``name``."""
    settings = config.relays.get(name)
    if settings is None:
        log.error(f"no configured relay named {name!r}")
        return 1
    cert, key = Path(settings["tls_cert"]), Path(settings["tls_key"])
    if not force and (os.path.lexists(cert) or os.path.lexists(key)):
        log.error(f"{cert} or {key} exists; add --force to replace them")
        return 1
    if (
        not hostname
        or hostname.startswith("-")
        or any(c.isspace() or c in ",/" for c in hostname)
    ):
        log.error(f"invalid host name: {hostname!r}")
        return 1
    try:
        ipaddress.ip_address(hostname)
        alternative = f"IP:{hostname}"
    except ValueError:
        alternative = f"DNS:{hostname}"
    for path in (cert, key):
        if not path.parent.exists():
            ensure_private_directory(path.parent)
    with tempfile.TemporaryDirectory(dir=key.parent) as work:
        new_cert, new_key = Path(work) / "cert", Path(work) / "key"
        result = log.logged(runner)(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "ec",
                "-pkeyopt",
                "ec_paramgen_curve:P-256",
                "-nodes",
                "-days",
                str(int(days)),
                "-subj",
                f"/CN={hostname}",
                "-addext",
                f"subjectAltName={alternative}",
                "-keyout",
                str(new_key),
                "-out",
                str(new_cert),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            log.error(f"openssl failed: {result.stderr.strip()}")
            return 1
        os.chmod(new_key, 0o600)
        os.chmod(new_cert, 0o600)
        os.replace(new_key, key)
        os.replace(new_cert, cert)
    log.info(f"wrote {cert} and {key} for {hostname}")
    return 0


MAX_PEM = 1024 * 1024


class _Encrypted(Exception):
    """The key asked for a passphrase."""


def _no_passphrase():
    raise _Encrypted


def import_command(config, name, cert_source, key_source, *, force=False):
    """Copy an existing certificate and key into relay ``name``'s files.

    Both must load together as one TLS identity (a key that does not
    match the certificate, or that needs a passphrase, is refused). The
    copies are written 0600; the source files are left alone.
    """
    settings = config.relays.get(name)
    if settings is None:
        log.error(f"no configured relay named {name!r}")
        return 1
    cert, key = Path(settings["tls_cert"]), Path(settings["tls_key"])
    if not force and (os.path.lexists(cert) or os.path.lexists(key)):
        log.error(f"{cert} or {key} exists; add --force to replace them")
        return 1
    contents = []
    for source in (cert_source, key_source):
        path = Path(source).expanduser()
        try:
            with open(path, "rb") as stream:
                data = stream.read(MAX_PEM + 1)
        except OSError as exc:
            log.error(f"cannot read {path}: {exc}")
            return 1
        if len(data) > MAX_PEM:
            log.error(f"{path} is too large for a PEM file")
            return 1
        contents.append(data)
    for path in (cert, key):
        if not path.parent.exists():
            ensure_private_directory(path.parent)
    with tempfile.TemporaryDirectory(dir=key.parent) as work:
        new_cert, new_key = Path(work) / "cert", Path(work) / "key"
        for target, data in zip((new_cert, new_key), contents):
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as output:
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
        # The copies are checked: what is written is what was checked.
        try:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(
                str(new_cert), str(new_key), password=_no_passphrase
            )
        except _Encrypted:
            log.error(
                f"{key_source} needs a passphrase; the relay needs an "
                "unencrypted key (openssl pkey -in KEY -out NEW_KEY)"
            )
            return 1
        except (ssl.SSLError, OSError, ValueError) as exc:
            log.error(
                f"{cert_source} and {key_source} are not a PEM certificate "
                f"and its matching key: {exc}"
            )
            return 1
        os.replace(new_key, key)
        os.replace(new_cert, cert)
    log.info(f"wrote {cert} and {key} from {cert_source} and {key_source}")
    return 0


# The remote probe: reads one JSON line of what to check, answers one.
PROBE = r"""
import json, os, shutil, socket, sys
request = json.loads(sys.stdin.buffer.readline())
result = {"python": sys.version.split()[0],
          "shred": bool(shutil.which("shred")),
          "proc": os.path.exists("/proc/self/stat")}
try:
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(5)
    probe.connect(request["socket"])
    probe.close()
    result["forward"] = "ok"
except OSError as exc:
    result["forward"] = str(exc)
try:
    os.unlink(request["socket"])
except OSError:
    pass
result["tmp"] = os.access("/tmp", os.W_OK)
ports = {}
for port in request["ports"]:
    family = socket.AF_INET6 if ":" in request["address"] else socket.AF_INET
    s = socket.socket(family, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((request["address"], port))
        ports[str(port)] = "free"
    except OSError as exc:
        ports[str(port)] = exc.strerror or str(exc)
    finally:
        s.close()
result["ports"] = ports
key_dir = request.get("key_dir")
if key_dir:
    try:
        st = os.lstat(key_dir)
        import stat, fcntl
        if not stat.S_ISDIR(st.st_mode):
            result["key_dir"] = "not a directory"
        elif st.st_uid != os.getuid():
            result["key_dir"] = "not owned by this user"
        elif not os.access(key_dir, os.W_OK):
            result["key_dir"] = "not writable"
        else:
            lock = os.path.join(key_dir, ".kp-sync-relay.lock")
            if os.path.exists(lock):
                fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW)
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    result["key_dir"] = "ok"
                except OSError:
                    result["key_dir"] = "in use by a running relay"
                finally:
                    os.close(fd)
            else:
                result["key_dir"] = "ok"
    except FileNotFoundError:
        parent = os.path.dirname(key_dir.rstrip("/")) or "/"
        result["key_dir"] = ("missing (will be created)"
                             if os.access(parent, os.W_OK)
                             else "missing and cannot be created")
    except OSError as exc:
        result["key_dir"] = str(exc)
sys.stdout.buffer.write(json.dumps(result).encode() + b"\n")
sys.stdout.buffer.flush()
"""


def check_command(
    config,
    name,
    *,
    ssh_prefix=("ssh",),
    remote_dir="/tmp",
    popen=subprocess.Popen,
    out=None,
):
    """Probe relay ``name``'s host over ssh; print a table; 0 if OK."""
    out = out or sys.stdout
    settings = config.relays.get(name)
    if settings is None:
        log.error(f"no configured relay named {name!r}")
        return 1
    import secrets

    work = tempfile.mkdtemp(dir=os.environ.get("XDG_RUNTIME_DIR"))
    local = Path(work) / "probe.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(local))
    listener.listen(4)
    # Real ssh waits for every forwarded connection to close before it
    # exits: accept the probe's and close it at once.
    listener.settimeout(0.5)
    accepting = threading.Event()

    def accept_and_close():
        while not accepting.is_set():
            try:
                connection, _ = listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            connection.close()

    acceptor = threading.Thread(target=accept_and_close, daemon=True)
    acceptor.start()
    remote = (
        f"{remote_dir.rstrip('/')}/kp-sync-relay-{secrets.token_hex(16)}.sock"
    )
    argv = ssh_argv(
        ssh_prefix, settings["host"], remote, local, settings["remote_python"]
    )
    rows = []
    try:
        proc = log.logged(popen)(
            argv,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            remote_bootstrap.send_code(proc, PROBE, "kp-sync-relay-check.py")
            ports = [
                p for p in (settings["https_port"], settings["http_port"]) if p
            ]
            request = {
                "socket": remote,
                "address": settings["listen_address"],
                "ports": ports,
            }
            if config.key_file is not None:
                request["key_dir"] = settings["key_dir"]
            proc.stdin.write(json.dumps(request).encode() + b"\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            result = json.loads(line) if line else None
        except (remote_bootstrap.BootstrapError, ValueError, OSError):
            result = None
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass
            proc.stdin = None
            try:
                _, errors = proc.communicate(timeout=30)
                errors = errors.decode("utf-8", "replace")
            except subprocess.TimeoutExpired:
                proc.kill()
                _, errors = proc.communicate()
                errors = errors.decode("utf-8", "replace")
                errors += "\nssh did not exit"
            except (OSError, ValueError):
                errors = ""
    except OSError as exc:
        log.error(f"cannot run ssh: {exc}")
        return 1
    finally:
        accepting.set()
        acceptor.join(5)
        listener.close()
        local.unlink(missing_ok=True)
        os.rmdir(work)
    if result is None:
        detail = errors.strip().splitlines()
        reason = detail[-1] if detail else "no answer"
        if "forward" in errors.lower():
            reason += " (the server may forbid unix-socket forwarding)"
        python = settings["remote_python"]
        if "SyntaxError" in errors or any(
            python in line and ("not found" in line or "No such file" in line)
            for line in detail
        ):
            reason += f" ({python_hint(name, python)})"
        rows.append(("connection", False, reason))
    else:
        version = tuple(int(x) for x in result["python"].split(".")[:2])
        rows.append(
            ("ssh forward", result["forward"] == "ok", result["forward"])
        )
        rows.append(
            (
                "python",
                version >= (3, 7),
                result["python"]
                + (
                    ""
                    if version >= (3, 7)
                    else f" ({python_hint(name, settings['remote_python'])})"
                ),
            )
        )
        rows.append(
            (
                "shred",
                True,
                (
                    "yes"
                    if result["shred"]
                    else "no (keys are overwritten with zeros)"
                ),
            )
        )
        rows.append(
            (
                "/proc",
                True,
                (
                    "yes"
                    if result["proc"]
                    else "no (a reconnect cannot supersede the old relay)"
                ),
            )
        )
        rows.append(("/tmp writable", result["tmp"], str(result["tmp"])))
        for port, state in result["ports"].items():
            rows.append((f"port {port}", state == "free", state))
        if "key_dir" in result:
            state = result["key_dir"]
            rows.append(
                (
                    "key_dir",
                    state == "ok" or state == "missing (will be created)",
                    state,
                )
            )
    for label, ok, detail in rows:
        print(f"{label}: {'OK' if ok else 'ERROR'}: {detail}", file=out)
    return 0 if all(ok for _, ok, _ in rows) else 1


def autostart_command(config, *, runner=subprocess.run) -> int:
    """Start each relay with ``autostart = true`` not yet running
    (PLAN 39; run by the profile's autostart entry at login).

    Returns:
        0, or 1 when a start failed (each failure is logged).
    """
    from kp_sync.desktop_entries import autostart_relays
    from kp_sync.services import ServiceError, manage_service

    status = 0
    for name in autostart_relays(config):
        try:
            if manage_service(config, "start", "relay", name, runner=runner):
                status = 1
        except (ServiceError, OSError) as exc:
            log.error(f"relay {name}: cannot start it at login: {exc}")
            status = 1
    return status
