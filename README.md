# kp-sync

`kp-sync` synchronizes one KeePass database across trusted copies such as a
local hub, Google Drive, pendrives, remote `sshfs` sessions, and a Windows
KeePass through the relay.
It uses a version history and verified merges rather than file modification
times. KeePassXC should be started through `kp-sync run` so saves are
observed and synchronized.

## Install

kp-sync runs on Linux with Python 3.11 or later. Install it from PyPI with
pipx, or with `python -m pip install` in a virtual environment:

```sh
pipx install kp-sync                      # the command line
pipx install 'kp-sync[gui,keepassxc]'     # or with the optional parts
```

`gui` adds the window and its dialogs (PySide6); `keepassxc` lets kp-sync
take the database password from a running KeePassXC.

It uses these programs of the system:

| Program | Needed for |
|---|---|
| `keepassxc-cli` | checking and merging databases |
| `rclone` | copies in the cloud |
| `zenity` or `kdialog` | questions on the desktop, without the `gui` extra |
| [udevmon](https://pypi.org/project/udevmon/) 0.9.0 or later | key drives (`pipx install --system-site-packages udevmon`) |
| `sshfs`, `sftp-server`, `bwrap` | remote sessions |
| `keyctl` (keyutils) | `kp-sync doctor` |

## Set up a machine

This is for a database that exists already; to create one, use **New
database...** on the window's Machines page. `setup` writes a profile with
a copy in the cloud, so first make the remote with `rclone config`. (For
one without the cloud, start from an
[example](https://github.com/juando-martin/kp-sync/blob/main/examples/README.md).)
`HOST` is the name of the profile, usually the computer's.

```sh
kp-sync setup HOST --dry-run     # asks what it needs and shows the plan
kp-sync setup HOST               # does it, after a yes
```

It writes `~/.config/kp-sync/HOST.toml`, installs and enables the user's
systemd units, runs a first synchronization and then `doctor`, which checks
the result. Give `--profile HOST` to every other command, or define
`alias kps='kp-sync --profile HOST'`.

To add a key drive, plug it in and give its mount point and a name for it:

```sh
kp-sync --profile HOST drive-setup /media/me/KEY key-daily --dry-run
kp-sync --profile HOST drive-setup /media/me/KEY key-daily
```

From then on the drive is synchronized whenever it is plugged in.
`drive-retire` takes a drive out of use, also a lost one. Where
boundvault is installed, a key drive can also carry the cloud credentials
encrypted, and `key-file encrypt` keeps the key file readable only while
such a drive is plugged in.

All commands are in `man kp-sync` and all settings in
`man 5 kp-sync-config`. The full documentation is at <https://kp-sync.readthedocs.io/>.

## Daily use

Start KeePassXC from its menu entry, which `setup` has changed to go through
kp-sync, or with the first of these:

```sh
kp-sync run --raise-existing     # synchronize, then open KeePassXC
kp-sync status                   # what the last synchronization found
kp-sync sync                     # synchronize now
```

Every save is then synchronized, and once more when KeePassXC closes. If it
is open already, its window is only brought to the front.

## Graphical window

The optional `kp-sync gui` window does the command-line workflow with
pages for status, copies, machines (new or joined databases), drives,
SSH sessions, relays, the daemon, doctor checks, history and restores,
maintenance, upgrades, settings, pending decisions, the password cache
and activity, plus a tray icon showing the synchronization state. It
sends the same daemon requests and runs the same kp-sync commands as the
command line, which stays equivalent; destructive steps ask first, with
No as the default. Only its New database wizard goes further: it can
create the database itself, with the password typed twice. Install the optional dependencies
with `pip install 'kp-sync[gui]'` (or the equivalent pipx command; Qt also
needs the system library libxcb-cursor0), then
add it to your applications menu with `kp-sync --profile P service
install gui` (`--autostart` also starts it in the tray at login), or
from its Profile menu; see `man kp-sync` (`gui`) for each page.

## Status and session history

`kp-sync status` shows cached synchronization history without probing
endpoints. It groups persistent copies and sessions separately, reports
recorded synchronization ages, and labels live, unfinished and
historical/unknown sessions. A status name never changes a copy's technical
identity. Optional drive aliases are display-only:

```toml
[drives.aliases]
"SERIAL:FS_UUID" = "Daily backup"
```

Text status uses hash prefixes of at least 12 characters, extended when
needed to distinguish recorded versions. `kp-sync status --long` displays
full hashes; `--json` always preserves full hashes.

`kp-sync retire-session` previews historical session identities from
available baseline history without changing it. The preview may contact
configured history stores. To retire one legacy identity, pass the exact
same identity to `--identity` and `--confirm`; the command rechecks local
session and staging evidence and reports local versus shared publication.
It does not delete database copies. Do not treat a missing remote session
or an unavailable store as evidence that its changes were synchronized.

`kp-sync retire-copy COPY` removes a machine you no longer use (its name
or `hub:ID`) or an old cloud remote (`cloud:REMOTE`) from the shared
history now, instead of after `keep_days`. Without `--confirm` it only
shows what it would do; `--confirm IDENTITY` applies it. It deletes
nothing, and a machine that syncs again is simply recorded again. It is
not revocation: for a lost machine, revoke its cloud token and change
the database password or key file. Upgrade every machine that shares
the history first: earlier releases cannot read a history with a
retired copy.

## Maintenance

Key drives keep the history of the database in `kp-sync/`, so that a
computer can start without the cloud. Do not remove its files by hand.

```sh
kp-sync doctor                          # check the installation
kp-sync cleanup                         # show what is no longer needed
kp-sync cleanup --store cloud --apply --confirm-writers-paused
kp-sync service restart daemon
```

Before `cleanup --apply` on a shared store, pause every other kp-sync that
uses the same history, on other computers too: the option only confirms that
you did. See `man kp-sync` for `repair-history` and for the `service`
commands that start, stop, enable, disable and uninstall the daemon.

## Optional KeePassXC password retrieval

With the `keepassxc` extra (`pipx install 'kp-sync[keepassxc]'`), kp-sync
can ask an unlocked KeePassXC for the database password. Turn it on in the
profile:

```toml
[credentials.keepassxc]
url = "https://kp-sync-default.invalid"
```

In KeePassXC, enable the browser integration and create one entry with this
URL and the database password. The URL is only a name to find the entry by
and is never contacted; use another one for each profile. At the first use
KeePassXC asks you to allow the connection.

If KeePassXC is closed or locked, kp-sync asks for the password as usual. A
password from KeePassXC is never cached. `kp-sync keepassxc-disconnect`
removes the pairing here; remove the connection in KeePassXC too. The
details are in `man 5 kp-sync-config`.

## Named remote services

Named SSH sessions run independently of the terminal that starts them.
Define them in the configuration:

```toml
[sessions]
enabled = true

[ssh_sessions.office]
target = "user@remote-host:~/kp"
mode = "rw"
```

These commands open or close live remote access; do not use them as
configuration-only checks.

```sh
kp-sync service start ssh-session office
kp-sync service status ssh-session office
kp-sync service stop ssh-session office
```

The SSH session mounts the staged database at its configured remote path and
keeps its restricted SSH access and synchronization lease until stopped.
Stopping it revokes the session key, performs the post-sync, and removes
staging only when synchronization completes safely. The service survives
terminal closure, but is not configured to survive user logout or reboot.
Logs go to the systemd user journal; use the unit name printed by `start`
with `journalctl --user -u UNIT`.

## Windows access through the relay

The relay serves the database to a Windows KeePass ("Open URL") over
HTTPS and the key file through a file share on an intermediary host that
the laptop reaches by SSH. Nothing is installed on the intermediary
(it needs `python3` 3.7 or newer); TLS ends on the laptop. It replaces
the kp-access package; see "Migration from kp-access" in
[examples/README.md](https://github.com/juando-martin/kp-sync/blob/main/examples/README.md). The design is in
[design/relay.md](https://github.com/juando-martin/kp-sync/blob/main/design/relay.md).

```toml
[access]
db_path = "/vault/pass.kdbx"   # the path Windows opens

[relays.office]
host = "me@intermediary"
allowed_hosts = ["10.0.0.0/8"]
key_dir = "/srv/share/keys"    # the share Windows reads the key file from
key_name = "pass.keyx"
```

```sh
kp-sync relay cert office --hostname intermediary.example  # or --import CERT KEY
kp-sync relay users add alice   # asks the password; needed to save
kp-sync relay check office      # contacts the intermediary
kp-sync service start relay office
kp-sync service stop relay office
```

Windows opens `https://intermediary.example:8443/vault/pass.kdbx`. A
request without credentials is approved on the laptop's desktop (or
refused with `anonymous_get = "deny"`); saving needs a user from the
users file (`~/.config/kp-sync/relay/users`). Plain HTTP is off unless
`http_port` is set, and never accepts credentials.

With `autostart = true` in `[relays.office]` (or **Start when the
desktop session starts** on the window's Relays page) the relay starts
at login, through a login entry kp-sync keeps in `~/.config/autostart`
(`kp-sync service install relays` after editing the file by hand). A
relay that cannot reach its intermediary for five minutes shows one
notification and keeps trying.

In KeePass for Windows type the relay user and password in the Open URL
dialog's fields, never in the URL (.NET ignores them there), and choose
to remember them so saves can send them. KeePass also remembers
credentials per URL in its recent files: remove an old entry for the
same URL (from kp-access, say) before opening it with new ones. KeePass
reads the file twice per open, so with the default settings it opens
only with credentials (see `reapprove_window` in kp-sync-config(5)). If the
intermediary's `python3` is missing or older than 3.7, set
`remote_python` to another one there (`python3.12`, a full path);
`key_dir` must be an absolute path.

## Upgrading

Quit KeePassXC and unplug the key drives, then run
`kp-sync --profile HOST upgrade` (`--check` first shows what would
refuse it). It installs the newest release from PyPI with the daemon
stopped, refreshes the units and restarts the daemon; it needs pip in
kp-sync's virtual environment (venv or pipx). After a manual upgrade run
`kp-sync --profile HOST post-install` instead.

## Shell completion

```sh
kp-sync completion install --alias kps    # Bash; --alias is optional
```

Run it again after upgrading `argcomplete`. For Zsh and Fish, see "SHELL
COMPLETION" in `man kp-sync`.

## Progress window

For desktop synchronization, the delayed Zenity window identifies the active
profile and configured database path. Hiding it does not stop synchronization.
Set `[ui].progress = false` to disable it.

## Documentation

- HTML guides and API reference: `docs/`, built with Sphinx and Napoleon.
  Install optional tools in a separate environment with
  `python -m pip install -e '.[docs,dev]'`; run
  `python tools/docs.py build` or `python tools/docs.py serve`.
  The preview binds to `127.0.0.1:8000`; Ctrl-C stops it.
  Generated HTML lives in ignored `docs/_build/html/`.
  Builds are offline/read-only with respect to endpoints, profiles and
  credentials; they fail on warnings.
- `docs/contributing.rst` describes PEP 257 Google-style docstrings, formatting,
  isolated tests, and warning-free documentation validation.
- `docs/api.rst` identifies the provisional 0.x Python integration surface;
  internal modules do not become supported APIs just by being documented.
- `man 1 kp-sync` describes commands and exit statuses.
- `man 5 kp-sync-config` describes configuration syntax and options.
- `DESIGN.md` indexes the authoritative architecture and safety chapters
  under `design/`, with safety references and task-specific reading guides.
- `PLAN.md` records implementation status and acceptance work.

## License

kp-sync is free software: you can redistribute it and/or modify it
under the terms of the GNU General Public License as published by the
Free Software Foundation, either version 3 of the License, or (at your
option) any later version. It is distributed in the hope that it will be
useful, but WITHOUT ANY WARRANTY; see [LICENSE](https://github.com/juando-martin/kp-sync/blob/main/LICENSE) for details.
The same license applies to every earlier version of kp-sync, including
all tagged releases, each of which contains the license file.

Copyright (C) 2026 Juan Domingo Martín.
