# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Juan Domingo Martín
"""The relay program, run on the intermediary for one ssh session.

kp-sync sends this file through :mod:`kp_sync.remote_bootstrap` to a
remote ``python3 -c 'eval(input())'``; it is never imported by kp-sync
at run time. It must stay one file using the standard library of
Python 3.7 only (see "The relay program" in ``design/relay.md``).

It listens on the intermediary's LAN, admits clients on the allow-list,
forwards each connection to the ssh forward socket after a PROXY v1
line, and places the key file on request, removing it after
``key_wait`` seconds and on every exit. Control messages are JSON lines
on stdin/stdout.
"""

import base64
import errno
import fcntl
import hashlib
import ipaddress
import json
import os
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import traceback

MAX_LINE = 1 << 20
LOCK_NAME = ".kp-sync-relay.lock"
LOOKUP_TIMEOUT = 3.0
LOOKUP_CACHE = 60.0
REJECT_INTERVAL = 60.0
START_RETRY = 5.0
# A client that takes nothing for SEND_TIMEOUT, or is still connected
# CLOSE_GRACE after the laptop closed, gives up its place.
SEND_TIMEOUT = 60
CLOSE_GRACE = 10.0

# The detached cleaner: removes a key file whose relay program was
# killed without its exit cleanup. Arguments: temporary path, final
# path, inode, key_wait. It removes whichever path holds the inode once
# its mtime is older than key_wait + 5 seconds and unchanged.
CLEANER = r"""
import os, shutil, stat, subprocess, sys, time
tmp, final, ino, wait = sys.argv[1], sys.argv[2], int(sys.argv[3]), \
    float(sys.argv[4])
def holder():
    for path in (final, tmp):
        try:
            st = os.lstat(path)
        except OSError:
            continue
        if st.st_ino == ino and stat.S_ISREG(st.st_mode):
            return path, st
    return None, None
def remove(path):
    if shutil.which("shred"):
        try:
            if subprocess.call(["shred", "-u", path],
                               stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL) == 0:
                return
        except OSError:
            pass
    fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if st.st_ino != ino:
            return
        os.write(fd, b"\0" * st.st_size)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.unlink(path)
while True:
    path, st = holder()
    if path is None:
        break
    now = time.time()
    due = st.st_mtime + wait + 5
    if now < due:
        time.sleep(min(due - now, 1.0))
        continue
    again, st2 = holder()
    if again is None:
        break
    if again != path or st2.st_mtime != st.st_mtime:
        continue
    try:
        remove(path)
    except OSError:
        pass
    break
"""


class StartError(Exception):
    """A start step failed; nothing was placed or adopted."""

    def __init__(self, message, code, status):
        Exception.__init__(self, message)
        self.code = code
        self.status = status


# --- allow-list ---


def _label_ok(label):
    if not 1 <= len(label) <= 63:
        return False
    if label[0] == "-" or label[-1] == "-":
        return False
    return all(c.isascii() and (c.isalnum() or c == "-") for c in label)


def _name_ok(name):
    return bool(name) and all(_label_ok(x) for x in name.split("."))


def parse_entry(text):
    """Classify one allow-list entry; return ``(kind, value)``.

    Kinds: ``any``, ``address``, ``network``, ``glob``, ``one-label``
    (``*.SUFFIX``), ``labels`` (``**.SUFFIX``) and ``name``. Raises
    ValueError for an invalid entry.
    """
    if not isinstance(text, str) or not text or text != text.strip():
        raise ValueError("invalid allow-list entry: %r" % (text,))
    if text == "*":
        return "any", "*"
    try:
        return "address", str(_unmap(ipaddress.ip_address(text)))
    except ValueError:
        pass
    if "/" in text:
        try:
            return "network", str(ipaddress.ip_network(text, strict=False))
        except ValueError:
            raise ValueError("invalid network: %r" % (text,))
    parts = text.split(".")
    if len(parts) == 4 and "*" in parts:
        for part in parts:
            if part != "*" and not (
                part.isdigit()
                and part.isascii()
                and int(part) <= 255
                and str(int(part)) == part
            ):
                raise ValueError("invalid address pattern: %r" % (text,))
        return "glob", text
    lower = text.lower()
    if lower.startswith("**."):
        kind, name = "labels", lower[3:]
    elif lower.startswith("*."):
        kind, name = "one-label", lower[2:]
    else:
        kind, name = "name", lower
    if not _name_ok(name):
        raise ValueError("invalid host name: %r" % (text,))
    return kind, name


def _unmap(address):
    if address.version == 6 and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def _call(function, args, timeout):
    """Run ``function(*args)`` in a helper thread; None on timeout."""
    box = {}

    def run():
        try:
            box["value"] = function(*args)
        except Exception as exc:
            box["error"] = exc

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive() or "error" in box:
        return None
    return box.get("value")


class AllowList(object):
    """Match peers against the allow-list, failing closed."""

    def __init__(
        self,
        entries,
        gethostbyaddr=None,
        getaddrinfo=None,
        clock=time.monotonic,
        timeout=LOOKUP_TIMEOUT,
    ):
        self.entries = [parse_entry(entry) for entry in entries]
        self.has_names = any(
            kind in ("one-label", "labels", "name") for kind, _ in self.entries
        )
        self.gethostbyaddr = gethostbyaddr or socket.gethostbyaddr
        self.getaddrinfo = getaddrinfo or socket.getaddrinfo
        self.clock = clock
        self.timeout = timeout
        self.cache = {}
        self.lock = threading.Lock()

    def allows(self, peer):
        """Return whether the peer address (a string) may connect."""
        try:
            address = _unmap(ipaddress.ip_address(peer.split("%")[0]))
        except ValueError:
            return False
        for kind, value in self.entries:
            if kind == "any":
                return True
            if kind == "address" and value == str(address):
                return True
            if kind == "network":
                network = ipaddress.ip_network(value)
                if network.version == address.version and (address in network):
                    return True
            if kind == "glob" and address.version == 4:
                octets = str(address).split(".")
                if all(
                    p == "*" or p == o
                    for p, o in zip(value.split("."), octets)
                ):
                    return True
        if not self.has_names:
            return False
        for name in self.names(address):
            for kind, value in self.entries:
                if kind == "name" and name == value:
                    return True
                if kind in ("one-label", "labels") and name.endswith(
                    "." + value
                ):
                    head = name[: -len(value) - 1]
                    if kind == "labels" or "." not in head:
                        return True
        return False

    def names(self, address):
        """Forward-confirmed names of ``address`` (cached)."""
        key = str(address)
        now = self.clock()
        with self.lock:
            cached = self.cache.get(key)
            if cached is not None and now - cached[0] < LOOKUP_CACHE:
                return cached[1]
        found = self._lookup(address)
        with self.lock:
            self.cache = {
                k: v
                for k, v in self.cache.items()
                if now - v[0] < LOOKUP_CACHE
            }
            self.cache[key] = (now, found)
        return found

    def _lookup(self, address):
        result = _call(self.gethostbyaddr, (str(address),), self.timeout)
        if not result:
            return ()
        candidates = [result[0]] + list(result[1] or ())
        confirmed = []
        for candidate in candidates:
            if not isinstance(candidate, str):
                continue
            name = candidate.lower().rstrip(".")
            if not _name_ok(name) or name in confirmed:
                continue
            infos = _call(self.getaddrinfo, (name, None), self.timeout)
            for info in infos or ():
                try:
                    other = ipaddress.ip_address(str(info[4][0]).split("%")[0])
                except (ValueError, IndexError, TypeError):
                    continue
                if _unmap(other) == address:
                    confirmed.append(name)
                    break
        return tuple(confirmed)


# --- helpers ---


def proc_start_time(pid):
    """Return ``(start_time, uid, state)`` of a process, or None."""
    try:
        with open("/proc/%d/stat" % pid, "rb") as handle:
            data = handle.read().decode("ascii", "replace")
        uid = os.stat("/proc/%d" % pid).st_uid
    except (OSError, ValueError):
        return None
    rest = data[data.rfind(")") + 2 :].split()
    try:
        return int(rest[19]), uid, rest[0]
    except (IndexError, ValueError):
        return None


def remove_file(path, inode):
    """Shred ``path`` if it is still the regular file ``inode``.

    Returns True when it was removed.
    """
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if st.st_ino != inode or not stat.S_ISREG(st.st_mode):
        return False
    if shutil.which("shred"):
        try:
            done = subprocess.call(
                ["shred", "-u", path],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError:
            done = 1
        if done == 0:
            return True
    fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW)
    try:
        st = os.fstat(fd)
        if st.st_ino != inode:
            return False
        os.write(fd, b"\0" * st.st_size)
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        if os.lstat(path).st_ino == inode:
            os.unlink(path)
            return True
    except OSError:
        pass
    return False


def _number(config, name, default, minimum):
    value = config.get(name, default)
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or value < minimum
    ):
        raise StartError("invalid %s" % name, "config", 2)
    return value


def check_config(config):
    """Validate a ``config`` message; raise StartError (code config)."""

    def fail(message):
        raise StartError(message, "config", 2)

    path = config.get("socket")
    if not isinstance(path, str) or not path.startswith("/"):
        fail("invalid socket")
    address = config.get("listen_address")
    try:
        ipaddress.ip_address(address)
    except (ValueError, TypeError):
        fail("invalid listen_address")
    ports = config.get("ports")
    if (
        not isinstance(ports, list)
        or not ports
        or any(
            isinstance(p, bool) or not isinstance(p, int) or not 0 <= p < 65536
            for p in ports
        )
    ):
        fail("invalid ports")
    hosts = config.get("allowed_hosts")
    if not isinstance(hosts, list) or not hosts:
        fail("invalid allowed_hosts")
    try:
        for entry in hosts:
            parse_entry(entry)
    except ValueError as exc:
        fail(str(exc))
    if "key_dir" in config:
        key_dir, key_name = config.get("key_dir"), config.get("key_name")
        if (
            not isinstance(key_dir, str)
            or not key_dir.startswith("/")
            or "\0" in key_dir
            or ".." in key_dir.split("/")
        ):
            fail("invalid key_dir")
        if (
            not isinstance(key_name, str)
            or not key_name
            or not (key_name[0].isascii() and key_name[0].isalnum())
            or not all(
                c.isascii() and (c.isalnum() or c in "._-") for c in key_name
            )
        ):
            fail("invalid key_name")
        _number(config, "key_wait", None, 0.001)
    _number(config, "heartbeat_timeout", 35, 0.001)
    _number(config, "max_connections", 16, 1)
    supersedes = config.get("supersedes")
    if supersedes is not None and not (
        isinstance(supersedes, dict)
        and isinstance(supersedes.get("pid"), int)
        and isinstance(supersedes.get("start_time"), int)
    ):
        fail("invalid supersedes")


# --- the relay program ---


class Relay(object):
    """One run of the relay program."""

    def __init__(self, inp, out, config):
        self.inp = inp
        self.out = out
        self.config = config
        self.out_lock = threading.Lock()
        self.key_lock = threading.Lock()
        self.count_lock = threading.Lock()
        self.stop = threading.Event()
        self.stop_reason = None
        self.channel_open = True
        self.signalled = False
        self.closed = False  # exit cleanup done: no more keys
        self.listeners = []
        self.ports = []
        self.socket_path = config["socket"]
        self.socket_inode = None
        self.key_dir = config.get("key_dir")
        self.key_name = config.get("key_name")
        self.key_wait = config.get("key_wait")
        self.lock_fd = None
        self.key = None  # (inode, sha256, deadline)
        self.connections = 0
        self.max_connections = config.get("max_connections", 16)
        self.heartbeat_timeout = config.get("heartbeat_timeout", 35)
        self.last_message = time.monotonic()
        self.rejected = {}
        self.forward_failed = None
        self.allow = AllowList(config["allowed_hosts"])

    # control channel

    def emit(self, event, **fields):
        fields["ev"] = event
        line = json.dumps(fields, sort_keys=True).encode("utf-8") + b"\n"
        with self.out_lock:
            if not self.channel_open:
                return
            try:
                self.out.write(line)
                self.out.flush()
            except (OSError, ValueError):
                self.channel_open = False

    def request_stop(self, reason):
        if self.stop_reason is None:
            self.stop_reason = reason
        self.stop.set()

    def on_signal(self, number, frame):
        """Note a signal; ``run`` acts on it.

        Only a flag: a handler can interrupt the main thread while it
        holds the stop event's lock, and setting it would wait for ever.
        """
        self.signalled = True

    def read_loop(self):
        try:
            while not self.stop.is_set():
                line = self.inp.readline(MAX_LINE + 1)
                if not line:
                    self.request_stop("eof")
                    return
                if not line.endswith(b"\n"):
                    self.emit("error", message="control line too long")
                    self.request_stop("protocol")
                    return
                self.last_message = time.monotonic()
                try:
                    message = json.loads(line.decode("utf-8"))
                except ValueError:
                    self.emit("error", message="invalid control line")
                    continue
                if not isinstance(message, dict):
                    self.emit("error", message="invalid control line")
                    continue
                self.dispatch(message)
        except Exception:
            traceback.print_exc()
            self.request_stop("error")

    def dispatch(self, message):
        op = message.get("op")
        if op == "heartbeat":
            return
        if op == "bye":
            self.request_stop("bye")
        elif op == "put-key":
            self.put_key(message.get("id"), message.get("data"))
        elif op == "remove-key":
            with self.key_lock:
                self.remove_key("requested")
        else:
            self.emit("error", message="unknown op: %r" % (op,))

    # start

    def verify_socket(self):
        deadline = time.monotonic() + START_RETRY
        while True:
            try:
                st = os.lstat(self.socket_path)
                break
            except FileNotFoundError:
                if time.monotonic() >= deadline:
                    raise StartError("forward socket missing", "config", 2)
                time.sleep(0.1)
            except OSError as exc:
                raise StartError("forward socket: %s" % exc, "config", 2)
        if not stat.S_ISSOCK(st.st_mode) or st.st_uid != os.getuid():
            raise StartError("forward socket is not our socket", "config", 2)
        os.chmod(self.socket_path, 0o600)
        self.socket_inode = (st.st_dev, st.st_ino)

    def supersede(self):
        old = self.config.get("supersedes")
        if not old:
            return False
        pid, start = old["pid"], old["start_time"]
        if pid == os.getpid():
            return False
        info = proc_start_time(pid)
        if info is None or info[0] != start or info[1] != os.getuid():
            return False
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return False
        deadline = time.monotonic() + START_RETRY
        while time.monotonic() < deadline:
            info = proc_start_time(pid)
            if info is None or info[0] != start or info[2] in "ZX":
                break
            time.sleep(0.1)
        return True

    def bind(self, retry):
        address = self.config["listen_address"]
        family = (
            socket.AF_INET6
            if ipaddress.ip_address(address).version == 6
            else socket.AF_INET
        )
        for port in self.config["ports"]:
            deadline = time.monotonic() + (START_RETRY if retry else 0)
            while True:
                listener = socket.socket(family, socket.SOCK_STREAM)
                try:
                    listener.setsockopt(
                        socket.SOL_SOCKET, socket.SO_REUSEADDR, 1
                    )
                    if family == socket.AF_INET6:
                        listener.setsockopt(
                            socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0
                        )
                    listener.bind((address, port))
                    listener.listen(16)
                    break
                except OSError as exc:
                    listener.close()
                    if time.monotonic() >= deadline:
                        for other in self.listeners:
                            other.close()
                        self.listeners = []
                        raise StartError(
                            "cannot listen on %s port %d: %s"
                            % (address, port, exc.strerror or exc),
                            "bind",
                            3,
                        )
                    time.sleep(0.2)
            self.listeners.append(listener)
            self.ports.append(listener.getsockname()[1])

    def open_key_dir(self):
        try:
            os.makedirs(self.key_dir, 0o700, exist_ok=True)
            st = os.lstat(self.key_dir)
        except OSError as exc:
            raise StartError("key_dir: %s" % exc, "key", 2)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise StartError("key_dir is not a directory of ours", "key", 2)
        os.chmod(self.key_dir, 0o700)
        path = os.path.join(self.key_dir, LOCK_NAME)
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        except OSError as exc:
            raise StartError("key_dir lock: %s" % exc, "key", 2)
        deadline = time.monotonic() + START_RETRY
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EWOULDBLOCK, errno.EAGAIN):
                    os.close(fd)
                    raise StartError("key_dir lock: %s" % exc, "key", 2)
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise StartError(
                        "key_dir is in use by another relay",
                        "key-busy",
                        2,
                    )
                time.sleep(0.2)
        self.lock_fd = fd
        self.sweep()

    def sweep(self):
        prefix = "." + self.key_name + "."
        for name in os.listdir(self.key_dir):
            if name.startswith(prefix) and name.endswith(".tmp"):
                path = os.path.join(self.key_dir, name)
                try:
                    remove_file(path, os.lstat(path).st_ino)
                except OSError:
                    pass
        path = self.key_path()
        try:
            st = os.lstat(path)
        except OSError:
            return
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return
        age = time.time() - st.st_mtime
        if age >= self.key_wait:
            if remove_file(path, st.st_ino):
                self.emit("key-removed", reason="sweep")
            return
        try:
            with open(path, "rb") as handle:
                digest = hashlib.sha256(handle.read()).hexdigest()
        except OSError:
            return
        self.key = (
            st.st_ino,
            digest,
            time.monotonic() + max(self.key_wait - age, 0),
        )

    def start(self):
        self.verify_socket()
        superseded = self.supersede()
        self.bind(superseded)
        if self.key_dir:
            self.open_key_dir()
        info = proc_start_time(os.getpid())
        self.emit(
            "listening",
            ports=self.ports,
            pid=os.getpid(),
            start_time=info[0] if info else None,
            python=sys.version.split()[0],
            shred=bool(shutil.which("shred")),
        )

    # key file

    def key_path(self):
        return os.path.join(self.key_dir, self.key_name)

    def remove_key(self, reason):
        """Remove the placed key (caller holds key_lock)."""
        if self.key is None:
            return
        inode = self.key[0]
        self.key = None
        try:
            remove_file(self.key_path(), inode)
        except OSError as exc:
            self.emit("error", message="removing key: %s" % exc)
            return
        self.emit("key-removed", reason=reason)

    def put_key(self, ident, data):
        if not self.key_dir:
            self.emit("error", id=ident, message="no key file configured")
            return
        try:
            if not isinstance(data, str):
                raise ValueError("no data")
            content = base64.b64decode(data.encode("ascii"), validate=True)
        except (ValueError, UnicodeEncodeError):
            self.emit("error", id=ident, message="invalid key data")
            return
        digest = hashlib.sha256(content).hexdigest()
        with self.key_lock:
            if self.closed:
                self.emit("error", id=ident, message="the relay is ending")
                return
            if self.key is not None and self.key[1] == digest:
                try:
                    st = os.lstat(self.key_path())
                    same = st.st_ino == self.key[0]
                except OSError:
                    same = False
                if same:
                    os.utime(self.key_path())
                    self.key = (
                        self.key[0],
                        digest,
                        time.monotonic() + self.key_wait,
                    )
                    self.emit("key-placed", id=ident)
                    return
            self.remove_key("replaced")
            self.place(ident, content, digest)

    def place(self, ident, content, digest):
        temporary = os.path.join(
            self.key_dir,
            ".%s.%s.tmp" % (self.key_name, os.urandom(8).hex()),
        )
        fd = inode = None
        try:
            fd = os.open(
                temporary,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                0o600,
            )
            inode = os.fstat(fd).st_ino
            subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    CLEANER,
                    temporary,
                    self.key_path(),
                    str(inode),
                    str(self.key_wait),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                start_new_session=True,
            )
            view = memoryview(content)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
            os.close(fd)
            fd = None
            os.replace(temporary, self.key_path())
            directory = os.open(self.key_dir, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except OSError as exc:
            if fd is not None:
                os.close(fd)
            # Under either name: it may have failed after the rename.
            for path in (temporary, self.key_path()):
                try:
                    remove_file(path, inode)
                except OSError:
                    pass
            self.emit("error", id=ident, message="placing key: %s" % exc)
            return
        self.key = (inode, digest, time.monotonic() + self.key_wait)
        self.emit("key-placed", id=ident)

    # connections

    def accept_loop(self, listener):
        while not self.stop.is_set():
            try:
                client, address = listener.accept()
            except OSError:
                if self.stop.is_set():
                    return
                time.sleep(0.1)
                continue
            with self.count_lock:
                if self.connections >= self.max_connections:
                    client.close()
                    continue
                self.connections += 1
            threading.Thread(
                target=self.serve, args=(client, address), daemon=True
            ).start()

    def serve(self, client, address):
        try:
            self.forward(client, address)
        except Exception as exc:
            # Transfer errors end in _pump; this is a forward that could
            # not start (socket gone, laptop server down): report it, at
            # most once a minute.
            now = time.monotonic()
            with self.count_lock:
                last = self.forward_failed
                report = last is None or now - last >= REJECT_INTERVAL
                if report:
                    self.forward_failed = now
            if report:
                self.emit(
                    "error",
                    message="cannot forward a connection: %s: %s"
                    % (exc.__class__.__name__, exc),
                )
        finally:
            client.close()
            with self.count_lock:
                self.connections -= 1

    def forward(self, client, address):
        peer = _unmap(ipaddress.ip_address(address[0].split("%")[0]))
        if not self.allow.allows(str(peer)):
            now = time.monotonic()
            with self.count_lock:
                last = self.rejected.get(str(peer))
                report = last is None or now - last >= REJECT_INTERVAL
                if report:
                    self.rejected = {
                        p: t
                        for p, t in self.rejected.items()
                        if now - t < REJECT_INTERVAL
                    }
                    self.rejected[str(peer)] = now
            if report:
                self.emit("rejected", peer=str(peer))
            return
        local = client.getsockname()
        here = _unmap(ipaddress.ip_address(local[0].split("%")[0]))
        family = "TCP4" if peer.version == 4 else "TCP6"
        if here.version != peer.version:
            return
        line = "PROXY %s %s %s %d %d\r\n" % (
            family,
            peer,
            here,
            address[1],
            local[1],
        )
        if not self.socket_is_ours():
            # Removed or replaced (a cleaner of /tmp): no connection can
            # be forwarded again, so end and let the laptop reconnect.
            if not self.stop.is_set():
                self.emit(
                    "error",
                    message="the forward socket is gone; ending so that "
                    "the laptop reconnects",
                )
                self.request_stop("socket")
            return
        upstream = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            upstream.connect(self.socket_path)
            upstream.sendall(line.encode("ascii"))
            client.setsockopt(
                socket.SOL_SOCKET,
                socket.SO_SNDTIMEO,
                struct.pack("ll", SEND_TIMEOUT, 0),
            )
            onward = threading.Thread(
                target=_pump, args=(client, upstream), daemon=True
            )
            onward.start()
            _pump(upstream, client)
            # The laptop has answered and closed. A client that never
            # closes must not keep its place for ever.
            onward.join(CLOSE_GRACE)
            for end in (client, upstream):
                try:
                    end.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            onward.join()
        finally:
            upstream.close()

    def socket_is_ours(self):
        """Whether the forward socket is still the one verified."""
        try:
            st = os.lstat(self.socket_path)
        except OSError:
            return False
        return (st.st_dev, st.st_ino) == self.socket_inode

    def unlink_socket(self):
        """Remove the forward socket (sshd leaves it) if it is ours."""
        if self.socket_is_ours():
            try:
                os.unlink(self.socket_path)
            except OSError:
                pass

    # lifecycle

    def run(self):
        reader = threading.Thread(target=self.read_loop, daemon=True)
        reader.start()
        for listener in self.listeners:
            threading.Thread(
                target=self.accept_loop, args=(listener,), daemon=True
            ).start()
        while not self.stop.wait(0.2):
            if self.signalled:
                self.request_stop("signal")
            now = time.monotonic()
            if now - self.last_message > self.heartbeat_timeout:
                self.request_stop("heartbeat")
            with self.key_lock:
                if self.key is not None and now >= self.key[2]:
                    self.remove_key("expired")

    def cleanup(self):
        """Exit cleanup: key, listeners, forward socket, ``bye``."""
        with self.key_lock:
            self.closed = True
            try:
                self.remove_key("exit")
            except Exception:
                traceback.print_exc()
        for listener in self.listeners:
            try:
                listener.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            listener.close()
        self.unlink_socket()
        self.emit("bye")


def _pump(source, target):
    try:
        while True:
            data = source.recv(65536)
            if not data:
                break
            target.sendall(data)
    except OSError:
        pass
    try:
        target.shutdown(socket.SHUT_WR)
    except OSError:
        pass


def main(inp=None, out=None):
    """Run the relay program on binary streams; return its status."""
    inp = inp or sys.stdin.buffer
    out = out or sys.stdout.buffer

    def say(event, **fields):
        fields["ev"] = event
        try:
            out.write(json.dumps(fields, sort_keys=True).encode() + b"\n")
            out.flush()
        except (OSError, ValueError):
            pass

    line = inp.readline(MAX_LINE + 1)
    try:
        config = json.loads(line.decode("utf-8"))
    except ValueError:
        config = None
    if not isinstance(config, dict) or config.get("op") != "config":
        say("error", message="expected config", code="config")
        return 2
    try:
        check_config(config)
    except StartError as exc:
        say("error", message=str(exc), code=exc.code)
        return exc.status
    relay = Relay(inp, out, config)
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, relay.on_signal)
    status = 0
    try:
        relay.start()
    except StartError as exc:
        relay.emit("error", message=str(exc), code=exc.code)
        for listener in relay.listeners:
            listener.close()
        relay.unlink_socket()
        return exc.status
    except BaseException:
        traceback.print_exc()
        relay.request_stop("error")
        status = 1
    try:
        relay.run()
    except BaseException:
        traceback.print_exc()
        status = 1
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, signal.SIG_IGN)
    relay.cleanup()
    return status


if __name__ == "__remote__":
    _status = 1
    try:
        _status = main()
    finally:
        sys.stderr.flush()
        os._exit(_status)
