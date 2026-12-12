# Examples

Templates to copy and adapt; nothing here is installed or applied
automatically. Profiles go to `~/.config/kp-sync/config.toml` (default
profile) or `~/.config/kp-sync/NAME.toml` (`--profile NAME`). The full
key reference is "Configuration" in `design/configuration-cli.md`.
Paths do not expand environment variables: replace `1000` in
`/run/user/1000/...` with your UID (`id -u`).

## kp-sync profiles

| File | Shows |
|---|---|
| [configs/cloud-only.toml](configs/cloud-only.toml) | RAM hub and Google Drive, history in the cloud; the smallest setup |
| [configs/cloud-rcd.toml](configs/cloud-rcd.toml) | `rclone_transport = "auto"` (persistent `rclone rcd`) and credentials published by a key drive (`rclone_config`) |
| [configs/dropbox.toml](configs/dropbox.toml) | Dropbox as the cloud, and how listed hashes affect downloads |
| [configs/pendrives-only.toml](configs/pendrives-only.toml) | no cloud: runtime pendrives with history, drive directory and aliases |
| [configs/persistent-hub-folders.toml](configs/persistent-hub-folders.toml) | hub on an encrypted disk; folder copies that are shared, sometimes mounted or read-only |
| [configs/everything.toml](configs/everything.toml) | every section: two clouds, pendrives, a `command` endpoint, sessions, a relay, credentials, UI, merge and daemon settings, a custom app |
| [main-laptop.toml](main-laptop.toml) | the main-laptop layout (nested `kp/` folders, cloud and pendrives) |
| [second-laptop.toml](second-laptop.toml) | a second laptop with a persistent hub and attach-only pendrives |

Check a profile without contacting anything:
`kp-sync --profile NAME status` reads cached state only; `doctor`,
`sync` and `history` do contact the configured endpoints.

## udevmon actions

These are udevmon drop-ins (udevmon 0.7.0 or later; `kp-sync
drive-setup`, `drive-retire` and `doctor` need 0.9.0): copy one to
`~/.config/udevmon/config.d/50-kp-sync.toml`, replace `HOST`, the path of
`kp-sync` (`command -v kp-sync`: udevmon's daemon does not search
`~/.local/bin`) and the drive identities, then run `udevmon check`.
kp-sync's file never touches your `config.toml`. udevmon refuses group-
or world-writable configuration files. `kp-sync drive-setup` writes the
same entries for you.

| File | Shows |
|---|---|
| [udevmon/main-laptop.toml](udevmon/main-laptop.toml) | `drive-sync --mode main` (drive starts and ends the session); drives tagged `rclone` also need udevmon's `rclone-config` drop-in, whose `order` (10/90) runs it around kp-sync's actions |
| [udevmon/second-laptop.toml](udevmon/second-laptop.toml) | `drive-sync --mode secondary` for a profile named after the host (`HOST`): drives are only attached and detached |
| [bash-completion/kps](bash-completion/kps) | Bash completion for an alias such as `kps` (`kp-sync --profile HOST`); install next to the generated `kp-sync` completion (see the README) |

The `rclone-config` helper and its drop-in (`udevmon.toml.example`, to
`config.d/rclone-config.toml`) live in udevmon's `contrib/rclone-config/`.

## Other files

- [keepass](keepass): `~/bin/keepass` wrapper around `kp-sync run`.
- [kp-sync-gui.desktop](kp-sync-gui.desktop): a menu entry for
  `kp-sync gui`, copied by hand to `~/.local/share/applications/` with
  the profile filled in; nothing installs it for you.

## Setting up another machine

The steps used for `beta` and `alpha`; each needs the owner's approval
on that machine, and nothing here moves or overwrites a database.
After step 1, `kp-sync setup HOST` does steps 2 to 6 for you (`--dry-run`
first to see the plan; `--drive MOUNT=NAME` per plugged key drive,
`--alias kps`): it writes the profile from your answers and runs the
same commands, stopping at the first that fails. udevmon itself (step 3)
and the `alias` line stay yours to install.

1. Install a release from PyPI with its own release tool (see
   "Updating a machine from PyPI" below; on the development machine
   `tools/releases.py install vX.Y.Z --profile HOST` from a checkout
   does the same with a Git tag). It installs missing dependencies such
   as `linux-keyctl` first and explains the activation commands when no
   units exist yet. Link `~/.local/bin/kp-sync` to the environment's
   `kp-sync`. The graphical window (`kp-sync gui`) is optional: use
   `--extra gui` with the release tool (or install `kp-sync[gui]`) when
   that machine should run it; its Machines page (or the Profile menu's
   **New profile for an existing database...**) can also do step 2 and
   `setup` for you (**Join existing database...**).
2. Write `~/.config/kp-sync/HOST.toml` (mode 0600) from
   [second-laptop.toml](second-laptop.toml) or
   [main-laptop.toml](main-laptop.toml); check it with
   `kp-sync --profile HOST status` (cached, contacts nothing).
3. Install udevmon 0.9.0 or later from PyPI as its own tool
   (`pipx install --system-site-packages udevmon`, so it uses the
   system's PyGObject from `python3-gi`), then plug each key drive and run
   `kp-sync --profile HOST drive-setup MOUNT NAME` (`--dry-run` first;
   `--rclone` for a drive carrying cloud credentials): it registers the
   drive and this profile's actions in kp-sync's drop-in as one
   `udevmon apply` (`--dry-run` shows udevmon's diff) and syncs it.
   It needs a running udevmon (step 6) to attach the drive; without one
   it saves the configuration and says so. By hand instead: copy the
   matching udevmon example to
   `~/.config/udevmon/config.d/50-kp-sync.toml` with `--profile HOST`
   and the full path of `kp-sync`, keeping only its actions, and add
   each key drive from the plugged
   drive (`udevmon devices add NAME --from-mountpoint MOUNT --tag keepass
   --file 50-kp-sync`); check with `udevmon check` and
   `udevmon explain mounted`.
   To stop using a key drive (lost, given away, or for a test cycle),
   run `kp-sync --profile HOST drive-retire NAME` to preview, then again
   with `--confirm SERIAL:FS_UUID`; the drive need not be plugged in.
   `drive-setup` enrols it again.
4. Close the application and disable any older startup, then
   `kp-sync --profile HOST service install daemon --desktop` and
   `service enable daemon --now`. Install refuses group-writable
   directories and an executable systemd cannot start, listing every
   problem first.
5. `kp-sync --profile HOST sync --dry-run --no-daemon --ui none`, then a
   real sync; an older hub is merged or, when dominated, backed up and
   replaced, never silently overwritten.
6. Start udevmon (`udevmon service install --now`; if it was running,
   `udevmon reload`, then `udevmon trigger NAME` for a drive that is
   already plugged in), add `alias kps='kp-sync --profile HOST'` to
   `~/.bashrc` and run `kp-sync completion install --alias kps`.
   `kp-sync --profile HOST doctor` then checks udevmon too: its version
   and daemon, the configuration, that each drive action runs this
   kp-sync and that its last run succeeded.

## Updating a machine from PyPI

Upgrade udevmon first when the release needs a newer one (see
CHANGES.md): `PY -m pip install --upgrade udevmon` (or `pipx upgrade
udevmon`), `udevmon check`, then restart its service with the key
drives unplugged (`systemctl --user restart udevmon`; an older daemon
still running makes `udevmon trigger` exit 7). kp-sync's `drive-setup`,
`drive-retire` and `doctor`'s udevmon checks need udevmon 0.9.0 (since
the release CHANGES.md names); the drive actions themselves still work
with 0.7.0.

From 0.10.0 on, with KeePassXC closed and the key drives unplugged, this
is the whole update (`--check` first shows what would refuse it, and
`upgrade X.Y.Z` installs a given release, also an earlier one from
0.10.0 on):

```sh
kp-sync --profile HOST upgrade
kp-sync --profile HOST status         # unchanged; 0 pending
```

To run the release's tests on the machine first, or to update from or
to an earlier release, use the release tool.
No checkout is needed: each release's source package on PyPI carries
its release tool, which takes the release from PyPI again (checking its
SHA-256 against PyPI's), tests it, installs missing dependencies first,
installs kp-sync without touching other packages, refreshes the units
and restarts the daemon. With `PY` the environment's Python (for
example `~/.venvs/tools/bin/python`), `X.Y.Z` the release and `HOST` the
profile:

```sh
d=$(mktemp -d -p "$XDG_RUNTIME_DIR")
PY -m pip download -q --no-deps --no-binary :all: --dest "$d" kp-sync==X.Y.Z
tar -xzf "$d"/kp_sync-X.Y.Z.tar.gz -C "$d"
PY "$d"/kp_sync-X.Y.Z/tools/releases.py test --pypi X.Y.Z --profile HOST \
    --report "$d"/test-report.md      # expect PASS; read the report
# Add --extra gui to either command when installing or testing the GUI.
PY "$d"/kp_sync-X.Y.Z/tools/releases.py install --pypi X.Y.Z --profile HOST
kp-sync --version                     # expect kp-sync X.Y.Z
kp-sync --profile HOST status         # unchanged; 0 pending
rm -rf "$d"
```

The test must leave the daemon alone: its report fails on a restart or
a failed unit, while an on-demand daemon that exited when idle during
the suite is reported as such and passes. Quit KeePassXC before
`install`; it restarts the daemon. Without the
release tool, `PY -m pip install kp-sync==X.Y.Z` followed by
`kp-sync --profile HOST post-install` has the same effect, without the
tests and checks. Rolling back is the same procedure with
the previous version.

## Migration from kp-access

The release that ships the relay removes kp-sync's kp-access glue: the
`access-op` command and the `access-owner` service. Its `post-install`
(which `upgrade` runs after installing) refuses while an `access-owner`
unit runs, so stop the owner first (step 1), and for one
release an `[access_owners]` table is ignored with a warning (`doctor`
reports it, and a kp-access `file-op-cmd` that still runs kp-sync).

1. With the old release, stop the owner:
   `kp-sync --profile HOST service stop access-owner NAME`.
2. Upgrade as above.
3. Copy kp-access's `users.ini` (the same format) to
   `~/.config/kp-sync/relay/users` (directory 0700, file 0600), or set
   `users_file`.
4. Replace `[access_owners.NAME]` with `[relays.NAME]`, translating
   kp-access's options (owner or `--remote-` forms): `--server-host` →
   `host`, `--https-bind`/`--http-bind` → `listen_address`,
   `--https-port` → `https_port`, `--http-port` → `http_port`,
   `--allowed-hosts` → `allowed_hosts`, `--key-dest-dir` → `key_dir`,
   `--key-name` → `key_name`, `--key-wait-secs` → `key_wait`,
   `--approve-timeout-secs` → `approve_timeout`,
   `--reapprove-window-secs` → `reapprove_window`,
   `--challenge-basic-auth` → `challenge_basic_auth`,
   `--max-put-body-bytes` → `max_put_bytes`, `--remote-python` →
   `remote_python`. `--path-name` stays `[access].db_path`. Then import
   kp-access's certificate and key, so Windows keeps trusting the same
   certificate: `kp-sync --profile HOST relay cert NAME --import CERT
   KEY` (or the window's Relays page).
5. `kp-sync --profile HOST relay check NAME` (contacts the
   intermediary), then `kp-sync --profile HOST service start relay NAME`;
   open the database from Windows as before. If KeePass remembered other
   credentials for that URL, remove it from KeePass's recent files and
   open it again with the user and password in the Open URL dialog's
   fields (not in the URL); `challenge_basic_auth` is now on by default.
6. Uninstall kp-access from the intermediary and the laptop.

## Starting a new database or adopting an existing one

The command line never creates a database. Create it with KeePassXC, or
with the window's **New database** wizard (Machines page, or the
Profile menu's **New profile with a new database...**; **Create it
here...**, which
also creates the cloud folder and runs the steps below), put it in one
place, and the first sync records that copy as the first version of the
history, publishes the history and fills the other places.

**A new database** (for example a second one beside `pass.kdbx`):

1. Create it in KeePassXC (Database → New database), with a password and,
   if wanted, a key file. Prefer the GUI to `keepassxc-cli db-create`,
   which writes KDBX 3.1 on KeePassXC 2.6.
2. Give it its own profile and its own places: never the cloud folder,
   history folder or drive folder of another database. For example
   profile `beta-work` with `remote = "GoogleDrive:kp-work"`,
   `[drives] directory = "kp-work"` and its own `hub` and `key_file`
   (`key_file = false` for a database its password alone opens; `db_name`
   if the file is not `pass.kdbx`). The GUI's **New database** wizard
   can also create a new key file at a path you choose.
3. Create the cloud folder (`rclone mkdir GoogleDrive:kp-work`):
   synchronization never creates it, so a mistyped `remote` is reported
   instead of starting a second history (the New database wizard creates
   it only after checking that it is missing or empty). Put the file in one place: the hub path on
   a laptop with a persistent hub, or the new cloud folder
   (`rclone copyto work.kdbx GoogleDrive:kp-work/pass.kdbx`).
4. `kp-sync --profile beta-work sync` on a terminal: with no history and
   one copy, it asks whether to record that copy as the first version,
   naming the history folders it found empty (answer no if the database
   already has a history, for example under another folder name); empty
   places, the new cloud folder included, are then filled as they are
   reached. It does this only while
   the cloud is reachable (a profile without a cloud needs a writable key
   drive plugged in); without a terminal the question waits for
   `kp-sync resolve`.
5. Continue with "Setting up another machine" (units, `drive-setup`,
   alias).

**An existing database:**

- *One copy:* as above from step 2.
- *Several copies that may differ* (for example kept in step by an older
  script): identical copies simply become the first version, but with no
  history yet every entry that differs between copies is a conflict to
  review. To avoid that, let the first sync see only the copy you trust
  most (other drives unplugged, the old file not in the new cloud
  folder), then add the others one at a time: each is compared with the
  current version and is either backed up and overwritten (nothing newer
  in it) or contributes only its newer entries; old deletions are never
  undone.
- All copies need the same password and key file; a copy with another
  password is asked for separately when it is read.

**The same database on another machine** needs nothing new: point the
machine's profile at the same cloud folder and history (`remote`,
`[baseline] dir`) and follow "Setting up another machine".
