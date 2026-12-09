# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""An isolated localhost sshd for tests that need a real ssh connection.

It runs the system ``sshd`` binary as the current user with temporary
host and client keys, its own ``authorized_keys`` and configuration, on
a free loopback port. The ``ssh`` options it returns ignore the user's
ssh configuration, known hosts and agent. The remote command runs in the
user's login shell, whose start-up files may print; callers must cope
with that (the bootstrap skips such output).
"""

import contextlib
import shutil
import socket
import subprocess
import time
from pathlib import Path

#: Why the harness cannot run here, or None.
SKIP_REASON = (
    None
    if shutil.which("sshd")
    and shutil.which("ssh")
    and shutil.which("ssh-keygen")
    else "requires sshd, ssh and ssh-keygen"
)


def _keygen(path):
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(path)],
        check=True,
        capture_output=True,
        timeout=10,
    )


@contextlib.contextmanager
def isolated_sshd(root, extra_config=""):
    """Run a temporary sshd; yield the ``ssh`` options that reach it.

    Args:
        root: A private temporary directory for keys, config and log.
        extra_config: More ``sshd_config`` lines.

    Yields:
        A list of ``ssh`` arguments placed before the destination
        ``127.0.0.1`` (which callers append).
    """
    root = Path(root)
    _keygen(root / "host")
    _keygen(root / "client")
    authorized = root / "authorized_keys"
    authorized.write_bytes((root / "client.pub").read_bytes())
    authorized.chmod(0o600)
    known = root / "known_hosts"
    with socket.socket() as reserve:
        reserve.bind(("127.0.0.1", 0))
        port = reserve.getsockname()[1]
    host_key = (root / "host.pub").read_text().split()
    known.write_text(f"[127.0.0.1]:{port} {host_key[0]} {host_key[1]}\n")
    configuration = root / "sshd_config"
    configuration.write_text(
        f"Port {port}\nListenAddress 127.0.0.1\n"
        f"HostKey {root / 'host'}\n"
        f"PidFile {root / 'sshd.pid'}\n"
        f"AuthorizedKeysFile {authorized}\n"
        "StrictModes no\nUsePAM no\nPasswordAuthentication no\n"
        "KbdInteractiveAuthentication no\nPubkeyAuthentication yes\n"
        "PermitRootLogin yes\n" + extra_config
    )
    options = [
        "-F",
        "/dev/null",
        "-p",
        str(port),
        "-i",
        str(root / "client"),
        "-o",
        "IdentitiesOnly=yes",
        "-o",
        "IdentityAgent=none",
        "-o",
        f"UserKnownHostsFile={known}",
        "-o",
        "GlobalKnownHostsFile=/dev/null",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "LogLevel=ERROR",
    ]
    log_path = root / "sshd.log"
    with log_path.open("wb") as log:
        server = subprocess.Popen(
            [shutil.which("sshd"), "-D", "-e", "-f", str(configuration)],
            stderr=log,
        )
        try:
            deadline = time.monotonic() + 20
            while True:
                if server.poll() is not None:
                    raise RuntimeError(log_path.read_text())
                try:
                    with socket.create_connection(
                        ("127.0.0.1", port), timeout=0.2
                    ):
                        break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise RuntimeError(
                            "temporary sshd did not become ready"
                        ) from None
                    time.sleep(0.05)
            yield options
        finally:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
