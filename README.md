# kp-sync

`kp-sync` synchronizes one KeePass database across trusted copies such as a
local hub, Google Drive, pendrives, remote `sshfs` sessions, and a Windows
KeePass through the relay.
It uses a version history and verified merges rather than file modification
times. KeePassXC should be started through `kp-sync run` so saves are
observed and synchronized.

## Install and configure

kp-sync runs on Linux with Python 3.11 or later. Install it from PyPI,
preferably with pipx (or `python -m pip install kp-sync` in a virtual
environment); add the `keepassxc` extra for optional password retrieval
from a running KeePassXC, and the `gui` extra (PySide6) for the optional
Qt dialogs (`[ui] gui = "qt"`):

```sh
pipx install kp-sync            # or: pipx install 'kp-sync[keepassxc]'
```

It drives existing tools, which the system provides: `keepassxc-cli`
(verifying and merging), `rclone` (cloud copies), `zenity` or `kdialog`
(desktop questions and progress), and for remote sessions `sshfs`,
`sftp-server` and `bwrap`. `kp-sync doctor` uses the `keyctl` command
from keyutils. [udevmon](https://pypi.org/project/udevmon/) 0.9.0 or
later (0.7.0 for the drive actions alone), installed as its own tool (`pipx install --system-site-packages
udevmon`), triggers synchronization when a key drive is plugged in. Full documentation:
<https://kp-sync.readthedocs.io/>.

Create `~/.config/kp-sync/config.toml`, or use `--profile NAME` to load
`~/.config/kp-sync/NAME.toml`. See `man 5 kp-sync-config` for all options.
Ready-made profiles (cloud, Dropbox, pendrives, folders, the rcd
transport, every option) and udevmon actions are in
[examples/](https://github.com/juando-martin/kp-sync/blob/main/examples/README.md).
Install and check the user-level daemon integration with:

```sh
kp-sync service install daemon --desktop
kp-sync service enable daemon --now
kp-sync doctor
```

`service install daemon` writes unit files without enabling or starting them;
`--desktop` also writes menu/autostart entries. `doctor` can
probe configured external endpoints, so use these commands only for a profile
whose activation and endpoints you intend to check.

Launch KeePassXC and synchronize through the normal workflow:

```sh
kp-sync run --raise-existing --app keepassxc
kp-sync status
kp-sync sync
```

An already-running single instance is raised immediately without pre-sync.
New instances pre-sync and launch through the daemon; drive-triggered `up`
still synchronizes normally.

The daemon and its private runtime state use `$XDG_RUNTIME_DIR`; the package
does not install or activate production units as part of installation.

## Graphical window

The optional `kp-sync gui` window does the command-line workflow with
pages for status, copies, machines (new or joined databases), drives,
SSH sessions, the daemon, doctor checks, history and restores,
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

Configured writable pendrives keep synchronization history and retained
bases in `kp-sync/`, even while Google Drive is online. This is required for
offline startup after a reboot, when runtime history and the hub are gone.
A drive from an older installation needs one successful sync with recognized
history available first. Do not remove its `state.json` or retained bases
manually; unknown copies still require normal reconciliation.

```sh
kp-sync cleanup                         # preview stores and runtime cache
kp-sync cleanup --store cloud           # preview one baseline endpoint
kp-sync cleanup --runtime --apply       # clean only the local base cache
kp-sync cleanup --store cloud --apply --confirm-writers-paused

kp-sync service status daemon
kp-sync service restart daemon
kp-sync --profile kp-test service restart daemon
```

Before shared cleanup, pause every other writer using the shared history
for the entire operation, including other hosts/profiles. The confirmation
flag asserts this precondition; it does not pause those writers for you.
Cleanup deletes only recognized base files absent from all available
history, without downloading database contents or changing history.
Disconnected copies and retained ancestors remain protected. Pending
decisions, recovery progress and unavailable history block application.
Preview/apply return JSON with candidate bytes, protected/deleted files,
blockers and partial errors. Apply requires one explicit store or runtime
scope, bypasses automatic batching and works with unchanged history.
Google Drive cannot atomically lock history and deletion: do not apply
shared cleanup while other writers may run.

Daemon service controls support `start`, `stop`, `restart` and `status`.
They manage installed default/profile units, verify startup through the
control socket, and do not install units. Stop leaves socket/path/timer
activation enabled, so a later trigger may start the daemon again.
`service start|stop|status ssh-session|relay NAME` manage named sessions
and relays (below). Custom configuration paths without an installed profile
mapping are rejected rather than controlling the wrong daemon.

```sh
kp-sync service enable daemon          # enable configured installed triggers
kp-sync service enable daemon --now    # also start those triggers
kp-sync service disable daemon        # disable, without stopping
kp-sync service disable daemon --now   # stop triggers, then daemon gracefully
kp-sync service uninstall daemon       # also remove profile unit files
kp-sync service uninstall daemon --desktop  # also remove its desktop entries
```

Enable does not install or rewrite files; use `service install daemon` first.
Status shows each trigger's active/enabled state. Disable is not a permanent
block: explicit requests, desktop/udev launchers and fallback startup can
still start the daemon. Uninstall preserves shared templates, other profiles,
configuration, databases and recovery data. It refuses modified/unsafe files
and leaves drop-ins/vendor units untouched; desktop removal also refuses
entries owned by another profile. Stop issuing requests during uninstall.

## Optional KeePassXC password retrieval

The `keepassxc` extra adds browser-protocol retrieval without depending on
ssspwd. Install `.[keepassxc]` in the environment running kp-sync, then
opt in per profile:

```toml
[credentials.keepassxc]
url = "https://kp-sync-default.invalid"
```

Create one entry with that URL and the database password in an unlocked
KeePassXC database, with browser integration enabled. The URL is a lookup
identifier, not contacted over the network. Choose a unique hostname per
profile. First interactive use asks KeePassXC to associate; name the
connection for kp-sync and approve or deny entry access normally.

When a sync actually needs credentials, it tries KeePassXC before the
manual password cache and existing prompt. Browser passwords are validated
and kept only for that operation, never cached in the keyring. The key
file is still required. Multiple matches warn and fall back without
selecting one. Locked/missing KeePassXC also falls back; kp-sync never
requests unlocking. Silent polls skip browser retrieval to avoid dialogs.
Keep the entry updated when changing the master password.

Private pairing metadata persists under
`$XDG_STATE_HOME/kp-sync/` (default `~/.local/state/kp-sync/`), isolated by
configured host and profile and pinned to the selected database identity.
Selecting another database falls back instead of silently re-pairing.
`kp-sync forget` clears manual caches only. Use
`kp-sync keepassxc-disconnect` to remove local pairing, and revoke the
connection in KeePassXC to remove its authorization there. The next
interactive use can ask to pair again. A cached manual password remains
usable until expiry/forget even if KeePassXC is subsequently locked.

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
[examples/README.md](examples/README.md). The design is in
[design/relay.md](design/relay.md).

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

For Bash, `kp-sync completion install --alias kps` writes kp-sync's
argcomplete registration and a completion for the alias
(`alias kps='kp-sync --profile HOST'`, defined in `~/.bashrc`) into
bash-completion's per-user directory
(`~/.local/share/bash-completion/completions/`), which bash-completion
loads on demand. `--alias` is repeatable and optional; `--dry-run` shows
what would change. It needs no profile and contacts nothing. Run it
again after upgrading `argcomplete`; the alias file is
[examples/bash-completion/kps](https://github.com/juando-martin/kp-sync/blob/main/examples/bash-completion/kps) with the
alias name filled in.

By hand, the same files are
`register-python-argcomplete kp-sync` (the helper lives next to
`kp-sync` in its environment's `bin` directory, which may not be on
`PATH`) and a copy of the example. Alternatively, add the applicable
registration command to your shell startup file:

```sh
# Bash
eval "$(register-python-argcomplete kp-sync)"

# Zsh
eval "$(register-python-argcomplete --shell zsh kp-sync)"

# Fish
register-python-argcomplete --shell fish kp-sync | source
```

The completion parser includes commands, options, service types, and names
from the active configuration.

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
