# Configuration and command contracts

[Design index](../DESIGN.md)

## Configuration (TOML)

Searched at `~/.config/kp-sync/config.toml` (overridable with `--config` or
`--profile`). Profiles are always under `~/.config/kp-sync/`, never
`$XDG_CONFIG_HOME`: the daemon runs as a systemd user unit, which
normally does not inherit it, so honouring it would let a client started
from a shell and its daemon read different profiles. A configuration
elsewhere is selected with `--config PATH` (which `drive-setup` then
writes into udevmon's actions). Without that file kp-sync uses built-in defaults, unless
named profiles (`*.toml`) exist beside it: then it stops and asks for
`--profile`, since defaults reach no endpoint and the omission is a
mistake. Keys:

- `hub` (default `$XDG_RUNTIME_DIR/pass.kdbx`), `hub_persistent` (default
  false), `require_encrypted` (default true when `hub_persistent`),
  `host` (default the hostname; only this machine's readable alias, see
  "Hub identity" in the history chapter; `setup` writes it), `db_name`
  (default `pass.kdbx`), `key_file` (default `~/data/Personal/pass.keyx`;
  `key_file = false` for a database opened with its password alone,
  PLAN 26: nothing asks for, checks, stages or offers a key file then,
  and a copy whose own key file differs is still handled as below).
  `hub`, `key_file` and an endpoint's `path` and `rclone_config` are
  absolute or start with `~`; a relative one is refused, since each
  process would take it from its own directory.
- `[[endpoints]]`: a list, one table per endpoint: `name`, `type` (`file`,
  `rclone`, `command`), type-specific keys (`path` or `source = "runtime"`
  and `identity` for `file`, at most one enabled `source = "runtime"`
  endpoint; `remote`, `rclone_config` (the provider-owned file, only read; kp-sync
  passes rclone its own private copy), `download`, `upload`,
  `probe` for `rclone`, whose availability is the `probe` itself run with
  `timeout`, not a ping that may be blocked (`reach_check`
  only shortens a clearly offline run; see below); `fetch`, `store`, `probe` and
  `probe_is_content_hash` for `command`), and the common `enabled`, `readonly`, `optional`,
  `on_unavailable`, `timeout`, `foreign_writers` (default true for
  `rclone` and for read-write sessions, false otherwise: other programs
  may write this copy, so its changes get the "Foreign changes" check).
  Enabled endpoints have different identities (given or default), none
  starting with `hub:` or `session:`, and none is the hub's own path. Commands are argument lists with
  `{file}` / `{remote}` placeholders, never shell strings.
  `probe_is_content_hash` (default false, requires `probe`) declares
  that the `command` probe prints a content hash of the copy. A custom
  probe must then change whenever the content changes: an unchanged
  output is taken as the recorded version without downloading it (see
  "Sync algorithm", step 2). Without it, the copy is fetched every run.
  `rclone` endpoints do not accept it; their listing qualifies by
  itself when it includes a content hash of at least 64 bits (see
  "Sync algorithm", step 2).
  `rclone_transport` (`rclone` only): `"auto"` (default) uses the
  daemon's persistent `rclone rcd` when this rclone supports it (1.61+)
  and commands otherwise; `"cli"` always runs rclone commands (see "Optional rcd
  transport" in the endpoints chapter).
  `reach_check` and `reach_timeout` (`rclone` only; since
  0.5.0): before a run's first rclone call, a check of at most
  `reach_timeout` seconds (default 3, at most `timeout`) asks
  NetworkManager about a captive portal and opens a TCP connection to the cloud's server; a failure skips the endpoint
  for that run as unreachable, a success decides nothing.
  `reach_check` is `"auto"` (default: the server derived from the
  remote's type and non-secret rclone config keys, or the proxy),
  `false` (no check) or `"HOST:PORT"` for custom endpoints, proxies the
  environment does not show, or blocked checks (see "Cloud reach
  check" in the endpoints chapter).
- `[sessions]`: `enabled`, `mount_dir` (remote default `~/kp`),
  `tunnel_port` (default 2222; the remote end of the reverse tunnel, so
  one session per remote host at a time: a port already in use there
  fails the session with a clear error), `default_mode` (`ro`), `session_key_ttl`
  (default 24 h, the `expiry-time` of a session's `authorized_keys` line).
- `[ssh_sessions.NAME]`: named managed session settings: required `target`
  (`[USER@]HOST[:PATH]`), optional `mode` (`ro` or `rw`, defaults to
  `sessions.default_mode`), `mount_dir` (defaults to `sessions.mount_dir`),
  and `unconfined` (default false). Manage it with
  `kp-sync service start|stop|status ssh-session NAME`.
- `[access_owners.NAME]`: obsolete (kp-access was replaced by the
  relay). For one release it is accepted, whatever it holds, and ignored
  with an `INFO:` warning naming the migration at every load (an unknown
  table would stop the daemon, sync and `post-install`), and `doctor`
  reports it; the release after makes it unknown (relay chapter,
  "Migration from kp-access").
- `[relays.NAME]`: a relay to a Windows KeePass through an intermediary
  ([relay chapter](relay.md)). `host` (ssh destination, required),
  `autostart` (default false: start it when the desktop session starts,
  relay chapter "Starting at login"),
  `remote_python` (default `python3`), `listen_address` (default
  `0.0.0.0`), `https_port` (default 8443), `http_port` (default 0 = off;
  no credentials over it), `allowed_hosts` (required: `*`, addresses,
  CIDR networks, IPv4 octet globs, `*.SUFFIX` for one label, `**.SUFFIX`
  for one or more, exact host names), `key_dir` and `key_name` (required
  with a key file; the profile's key file at most 512 KiB), `key_wait`
  (180 s after the last delivery), `approve_timeout` (30),
  `reapprove_window` (0; the reported peer can be forged, see the relay
  chapter), `anonymous_get` (`ask` or `deny`), `challenge_basic_auth`
  (true; HTTPS GET only), `challenge_window` (10), `max_put_bytes`
  (64 MiB), `tls_cert`/`tls_key` (default
  `~/.config/kp-sync/relay/NAME.crt`/`.key`, required with HTTPS) and
  `users_file` (default `~/.config/kp-sync/relay/users`, read only with
  HTTPS). Ports are 0 or 1024–65535, at least one non-zero and distinct;
  HTTP only with `anonymous_get = "deny"` is rejected as serving
  nothing; `[access].db_path` is required. Several relays may be
  configured; one runs at a time per profile. Manage it with
  `kp-sync service start|stop|status relay NAME`.
- `[access]`: `staging_dir`, `db_path` (the URL path as seen by
  the relay's clients, normalized and absolute). A directory component is preferred
  because it narrows the server's file-operation scope. A legacy root-level
  path such as `/pass.kdbx` is also supported: `kp-sync` independently
  restricts operations to that exact database name and its temporary siblings.
- `[credentials]`: `cache_timeout` (default 15 min; at least 1 s, since
  the kernel takes 0 as "never expires"). `dialog_timeout`,
  `session_key_ttl`, `access_lease_ttl` and `idle_sync_interval` are at
  least 1 s too.
- `[credentials.keepassxc]`: required `url` opts into browser-protocol
  password retrieval from an unlocked KeePassXC database. The URL is a
  local lookup identifier, never fetched. No enable flag or password is
  stored in configuration. See "Credentials".
- `[ui]`: `mode` (`auto`, `tty`, `gui`, `none`; default `auto`), `gui`
  (`auto` default: `qt` when PySide6, the optional `gui` extra, is
  installed, else `zenity`; or `zenity`, `kdialog`, `qt`, or a custom
  command), `ask_first` (default
  true), `dialog_timeout` (default 10 min), `notify` (default true),
  `progress` (default true). `gui` may be a backend name, a custom command
  executable string, or a non-empty argument array; commands are never run
  through a shell. See "User interaction".
- `[baseline]`: `stores` (endpoint names in priority order, default
  `["cloud", "pendrive"]`; explicit names are checked as described in
  "Baseline store"), `dir` (default `kp-sync`), `keep_days` (default
  180; also the gap under which two histories of one database stop the
  run, see "Database identity").
- `[drives]`: `notify_stale` (default true: notify when an attached drive
  held an outdated copy and was updated); `directory` (default `.`, the
  relative database directory on runtime-discovered drives); `mode`,
  what a key drive does on this machine: `main` (its arrival starts the
  application, the last one's departure ends it and removes a runtime
  hub) or `secondary` (it is only attached and detached), by default
  `secondary` with `hub_persistent` and `main` without. The database
  is `<mountpoint>/<directory>/<db_name>`; absolute paths, parent traversal
  and paths resolving outside the drive are rejected. This does not move
  the drive baseline store (`<mountpoint>/<baseline.dir>`) or emergency
  rescue files at the drive root.
  A nested layout can use `hub = "/run/user/UID/kp/pass.kdbx"`,
  `[drives] directory = "kp"` and a cloud endpoint with
  `remote = "GoogleDrive:kp"`. Cloud history is relative to that remote
  root (`GoogleDrive:kp/kp-sync` with the default `baseline.dir`).
  `[drives.aliases]` is an optional per-profile mapping from the complete
  `SERIAL:FS_UUID` physical identity (in its encoded form, as `status`
  shows it; see "Serials kp-sync cannot write as they are" in the
  architecture chapter) to a human-readable display name:

  ```toml
  [drives.aliases]
  "1111222233334444:AB12-CD34" = "Daily backup"
  "5555666677778888:AB12-CD34" = "Spare backup"
  ```

  Aliases are display-only: they do not change endpoint identity, history,
  authorization, mount matching or drive selection. Do not key them by
  mount path or filesystem label. Validate identity keys and require
  non-empty names without terminal control characters. Unconfigured
  drives take the name described in "Status presentation", else retain
  their technical identity. Duplicate aliases are allowed;
  always show the technical identity on a secondary line to disambiguate.
  Labels are local profile configuration, not shared-history metadata.
  Aliases are validated as complete drive identities and non-empty display
  strings without terminal control characters. Configuration does not
  migrate databases, old copies or history.
- `[backups]`: `keep`.
- `[verify]`: `max_entry_drop` (default 10 %) and `min_entry_drop`
  (default 5 entries): a candidate that loses more than both, relative to
  the version it diverged from, needs confirmation; `foreign_check` (`always`, default: every foreign
  change is checked, which needs the password; `merge-only`: checked only
  when another copy also changed, so a lone phone edit is promoted without
  password, accepting the risk of a stale-cache save).
- `[merge]`: `engine` (`kp-sync` 3-way, default; or `keepassxc` for
  `keepassxc-cli merge`, newest wins, no review; with KeePassXC 2.6.6 it
  did not apply a deletion recorded in the other copy, so deleted entries
  can come back), `review` (`interactive`,
  `auto-hub`, `auto-other`, `defer`).
- `[daemon]`: `debounce` (default 2 s), `poll_interval` (default 15 min;
  how often endpoints are probed while a lease is held, mainly to notice
  cloud edits from phones; 0 disables), `idle_exit` (default 2 min),
  `prestart_timeout` (default 20 s),
  `access_lease_ttl` (default 1 h), `hub_path_unit` (default true),
  `idle_sync` (default true for a persistent hub, false otherwise),
  `idle_sync_interval` (default 1 h), `rescue_wait` (default 60 s),
  `cloud_warning_hours` (default 24; 0 disables): notify when the hub has
  changes not yet synchronized and the cloud has not been reached for
  that long, at most once per that period (see Lifecycle).
- `[sync]`: `lock_timeout` (default 60 s, for `--no-daemon` runs),
  `max_restarts` (default 3).
- `[launch]`: `default_app` (`keepassxc`), `confirm_without_cloud`
  (default false: when the pre-sync cannot reach the cloud, a warning
  dialog appears beside the application; true: ask before launching),
  `quit_on_last_drive` (default true on the main laptop).
- `[apps.NAME]`: `command` (argument list), `process` (process names to
  track), `reloads` (reloads the file by itself when changed on disk),
  `single_instance`, `discover` (default true: follow an instance started
  outside kp-sync, see "Applications started another way").
  `keepassxc` and `keepass-legacy` are predefined; a table with their
  name changes only the keys it sets.

Example for a second laptop:

```toml
hub = "~/data/pass.kdbx"
hub_persistent = true
key_file = "~/data/pass.keyx"

[[endpoints]]
name = "cloud"
type = "rclone"
remote = "GoogleDrive"

[[endpoints]]
name = "pendrive"
type = "file"
source = "runtime"
```

## Commands

| Command | Purpose |
|---|---|
| `kp-sync --version` | print the package version and exit without loading configuration or contacting the daemon/endpoints |
| `kp-sync daemon` | the daemon (started by `kp-sync.service`) |
| `kp-sync run [--app NAME] [-- ARGS ...]` | pre-sync, start the application (or raise it if running) and hold a lease for its life; used by `~/bin/keepass`, the menu entry and autostart |
| `kp-sync up [--drive-id ID] [MOUNTPOINT]` | `attach` (if a mount point is given), then `run` the default application; idempotent (udevmon on the main laptop) |
| `kp-sync attach [--drive-id SERIAL:FS_UUID] MOUNTPOINT` | register the drive (identity looked up with `lsblk` if not given), take its lease and sync the hub, the cloud and it (udevmon on other machines) |
| `kp-sync drive-setup [--rclone] [--key-file] [--bundle NAME]... [--action NAME] [--udevmon \| --seal-only] [--dry-run [--json]] MOUNTPOINT NAME` | prepare a plugged key drive. With boundvault installed and no `drive-sync` actions of the profile in udevmon: list, seal and serve it, and offer to write `rclone_config`, or `key_file` for an encrypted key file that the drive opens (`--key-file` adds the bundle for it) ("Key drives through boundvault" under Integration points). `--seal-only` only lists and seals it, for other computers. Otherwise, or with `--udevmon`, through udevmon (udevmon 0.9.0+; rules in "How kp-sync uses udevmon" under Integration points): check it is mounted, writable and the profile has a runtime pendrive endpoint, and that `udevmon devices identify` and `lsblk` agree on its identity; register it as udevmon device `NAME` (tags: the profile's key-drive tag, plus `rclone` with `--rclone`) with `devices add --from-mountpoint ... --file 50-kp-sync`, or reuse the device already matching its identity (enabling an ignored or disabled one, adding missing tags); add this profile's `drive-sync` actions to that drop-in if missing (`secondary` for a persistent hub, else `main`; `notify_on_failure`), naming kp-sync by its absolute path, and give that path to its existing actions in the drop-in that udevmon cannot resolve. The key-drive tag selects one profile's actions: a profile keeps the tag its actions already use, otherwise the first profile in the drop-in gets `keepass` and later ones `keepass-PROFILE` (their actions named `keepass-up-PROFILE` and so on), so one profile's drives never run another profile's actions. All changes go to udevmon as one `udevmon apply`, then `trigger NAME --wait --json`, with one message per exit status and the failing action's output; a failed trigger leaves the applied configuration in place, says so and exits 1. A decommissioned identity is re-enrolled before `apply`. The resulting attach fills an empty drive through the engine's checked install (`RENAME_NOREPLACE`) or merges an existing database like any copy; the command writes no database and edits udevmon only through its own commands. `--dry-run` prints the plan and udevmon's `apply --dry-run` diff and changes nothing |
| `kp-sync drive-sync up\|down [--mode main\|secondary] --drive-id ID [--reason R] [MOUNTPOINT]` | implemented: the udevmon drive action; validates identity, keeps the pending-up marker and submits `up`/`down` (`main`) or `attach`/`detach` (`secondary`) with `--no-wait`; `--profile` is required, and without `--mode` the profile's `[drives] mode` applies; never touches rclone credentials (see Integration points). On a profile with a persistent hub the daemon logs a warning for `up`/`down`, which start and quit applications; such machines normally use `secondary` |
| `kp-sync detach [--drive-id ID] [MOUNTPOINT]` | release the drive's lease (the drive is usually gone already) and warn if it missed a due sync |
| `kp-sync sync [--dry-run] [--idle]` | ask the daemon for a sync (the algorithm below) and wait for its result. `--idle` (since 0.5.1) is the timer's idle sync: skipped without starting the daemon while every cloud is clearly unreachable and an idle sync ran within eight intervals, and unreachable copies are not an error (see "Idle sync while offline" in the lifecycle chapter); it needs the daemon |
| `kp-sync resolve` | handle pending decisions now, on this terminal or on the desktop |
| `kp-sync eject [--drive-id ID] [MOUNTPOINT]` | final sync including the pendrive, then unmount it (the clean way to remove it); without an argument, the only attached drive (with none or several it fails and says so, naming the mountpoints; `detach` and `down` too); with `quit_on_last_drive` and no other drive attached, also does what `down` does |
| `kp-sync down [--drive-id ID]` | `detach`; when no drive is left and `quit_on_last_drive` is set (default on the main laptop, as today), quit the applications started by `up` (their leases end, which runs the post-sync), then remove the hub and the run-dir files, including kp-sync's private rclone copy (only after that post-sync, since the cloud needs it; the externally provided config is never removed, see Integration points). A persistent hub is never touched. A hub whose content is not on at least one other copy (reachable now or confirmed by the last commit) is never deleted: it, `pending.json` and the copies a pending merge needs are kept (0600, tmpfs) and the user is warned |
| `kp-sync session [-w] [USER@]HOST[:PATH]` | stage the current local hub DB and key file without a cloud pre-sync, create a per-session key, open ssh (without agent forwarding) with a reverse tunnel, and have the remote mount the staged directory with sshfs through a confined SFTP server (see "Remote hosts"); hold a lease for the session; normal daemon polling continues while it is open; its end runs the post-sync and removes the session key and its `authorized_keys` line |
| `kp-sync upgrade [VERSION] [--check] [--check --json] [--yes] [--sha256 HEX]`, `kp-sync post-install` | install a release from PyPI, then refresh the units and restart the daemon (see "Upgrading an installation") |
| `kp-sync service start\|stop\|status ssh-session\|relay NAME` | manage a named SSH session or relay as a transient systemd user service (the `access-owner` type was removed with kp-access); see Configuration and the [relay chapter](relay.md) for the relay's unit properties |
| `kp-sync relay users add\|remove\|list [USER] [--relay NAME \| --file PATH]` | manage a relay users file (format of kp-access's `users.ini`): `--file`, relay NAME's `users_file`, the one all relays share, or the default without relays (relays with different files need a choice); `add` replaces an existing user's password, and the relay reads the file at each check, so changes apply without a restart; `add` asks the password twice on the terminal, never in argv; written 0600 atomically in a 0700 directory |
| `kp-sync relay cert NAME (--hostname H [--days 825] \| --import CERT KEY) [--force]` | a self-signed P-256 certificate and key (0600) for the relay's `tls_cert`/`tls_key` through `openssl`, `subjectAltName` DNS or IP; or, with `--import`, copies of an existing PEM certificate and unencrypted key (kp-access's, say, so Windows keeps trusting it): both must load together as one TLS identity (Python's `ssl`, so a key that does not match is refused), they are written 0600 atomically and the source files are left alone; never overwrites without `--force` |
| `kp-sync relay check NAME` | explicit remote probe of the relay's host (contacts it; never part of plain `doctor`): unix-socket forwarding allowed, Python version, `shred`, `/proc`, `key_dir` and its lock, `/tmp`, and whether each port can be bound; a table, exit 1 on failure |
| `kp-sync relay-serve NAME` | the relay's foreground laptop server; what the `relay` service runs, not for direct use |
| `kp-sync sftp-serve ID` | forced command of a session key: `sftp-server` confined to `sessions/<id>/` (see "Remote hosts"); not for direct use |
| `kp-sync restore [--merge \| --replace] (--version SHA \| --backup NAME \| --file PATH) [--dry-run]` | bring back old content (see "Restoring an old version"); `--merge` is the default |
| `kp-sync history [--record-database \| --json]` | show the history's recorded database (root group UUID, or "not recorded yet") and any store holding another database's history, then list the versions kept in the history (date, host, parents, entry count when the password is cached) and the backups of this boot. `--record-database` instead opens this machine's hub with the password (KeePassXC's when configured) and records its root group UUID in the history ("Database identity", history chapter); exit status 3 when some store does not have the record yet (also when already recorded) |
| `kp-sync forget` | revoke the profile's cached passwords (main and per-copy) |
| `kp-sync keepassxc-disconnect` | remove this machine/profile's local browser pairing without contacting KeePassXC; remote revocation is performed in KeePassXC |
| `kp-sync status [--json]` | the history's recorded database (root group UUID, when and by which host; JSON field `database`), notes on why it shows less than expected (`notes`, PLAN 42: nothing cached because the runtime history and hub were cleared, as when the key drive is removed; an rclone endpoint whose provider-published configuration is absent with no private copy, normally the key drive unplugged), the last run stopped by a newer history (`newer_history`, PLAN 41), cached endpoints/states, persistent copy history with how far behind it is, separately identified live/unfinished/historical-unknown sessions, leases and pending decisions; retired sessions are omitted; read directly from the run dir when the daemon is not running. The only local check: when this machine's hub no longer matches the version recorded for it, it is shown as "saved since the last sync" (unsynchronized changes, or a plain re-save), so offline edits are visible without contacting anything. It also says when each cloud was last reached from this machine (`cloud-contact.json` in the run dir, written after every run that observed it; lost at reboot, when the cloud copy's last synchronization from shared history is shown instead) |
| `kp-sync gui` | the main window ([GUI chapter](gui.md), `gui` extra): pages with the cached state `status` shows, read again periodically; never starts the daemon or contacts an endpoint by itself; one window per profile |
| `kp-sync retire-session [--identity ID] [--confirm ID \| --json]` | preview legacy session identities read-only (`--json`: `candidates` with `identity`, `eligible`, `reason`, and `shared_stores`), or retire one identity after exact confirmation and runtime revalidation; shared publication outcomes are reported separately |
| `kp-sync end-session ID` | end a running session now: a live owner (start time checked) gets `SIGTERM` and closes ssh, withdraws the key and post-syncs as a service stop makes it; with the owner gone the recorded ssh is stopped and the key line withdrawn here, keeping the record for the daemon's recovery |
| `kp-sync drive-retire [--keep-device] [--last-history-drive] [--drop-bundle NAME]... [--keep-bundle NAME]... [--action NAME] [--confirm SERIAL:FS_UUID \| --json] DRIVE` | (with boundvault also "Retiring" under "Key drives through boundvault") since 0.5.0 (rules in "Decommissioned key drives" under Baseline store): decommission a key drive whether or not it is present. `DRIVE` is a udevmon device name, a `[drives.aliases]` name or a full `SERIAL:FS_UUID`; a udevmon name resolves only when its match has both `drive_serial` and `fs_uuid` (otherwise give the identity), and an ambiguous or conflicting name is refused. Without `--confirm` it previews the resolved identity, its record and every blocker read-only; applying needs a byte-for-byte matching `--confirm`, revalidates under the history lock, writes the shared drive marker and removes this machine's udevmon device in kp-sync's drop-in (`--keep-device` sets it to `ignore` instead, for re-setup cycles). It says when the device carries other tags (`rclone`, or ones not kp-sync's) that stop too, reports marker publication per store as `retire-session` does, and ends with the erase reminder (the profile's database and `baseline.dir` history paths, any `config/rclone/rclone.conf`; revoke a credentials drive's rclone token). Devices come from `udevmon devices list --json` (udevmon 0.9.0+; without udevmon there is no device to change); a device whose `dropin` is not `50-kp-sync` is left alone with an instruction, and the preview shows udevmon's `--dry-run` diff of the device change. On a machine where the identity is already decommissioned it only removes the local device. Exit status 0 done, 1 blocked or failed, 3 committed locally but not yet published to every shared store. `drive-setup` on a decommissioned identity re-enrols it before triggering udevmon (and enables an ignored or disabled device) |
| `kp-sync service install daemon [--desktop]` | write or refresh selected-profile units and required shared templates; reload systemd without enabling or starting; desktop entries opt-in |
| `kp-sync retire-copy [--confirm IDENTITY \| --json] COPY` | PLAN 32 (rules in "Retired machines and cloud copies" under Baseline store): remove a machine's hub record or a cloud copy's record from the shared history now instead of after `keep_days`. `COPY` is an exact identity (`hub:ID`, `hub:HOST`, `cloud:REMOTE`) or a machine's host name when exactly one hub record has it (otherwise the candidates are listed). Without `--confirm` it previews read-only: identity, kind, host, last record (date, version), which copies hold that version or a descendant, blockers, warnings and the shared stores (`--json`: `identity`, `kind`, `host`, `recorded_at`, `version`, `held_by`, `marker`, `eligible`, `blockers`, `warnings`, `shared_stores`; `eligible` is false with no blocker when it was retired already). Applying needs `--confirm` with the identity the preview showed. Exit status 0 done, 1 blocked or failed, 3 committed locally but not yet published to every shared store |
| `kp-sync key-file encrypt [--file PATH] [--unlocking-key NAME] [--dry-run] [--yes] MOUNTPOINT` | keep the profile's key file encrypted here, opened by the key drive at `MOUNTPOINT`, and use it from there; the original stays ("An encrypted key file" under Integration points). Needs boundvault and `tomlkit` |
| `kp-sync setup HOST [--hub PATH \| --runtime-hub] [--key-file PATH \| --no-key-file \| --new-key-file MOUNTPOINT --key-backup PATH [--unlocking-key NAME]] [--remote REMOTE] [--rclone-config PATH] [--drive-dir NAME] [--history-dir NAME] [--drive MOUNT=NAME]... [--alias NAME] [--no-desktop] [--dry-run] [--yes]` | PLAN 3: set up this machine for profile `HOST` by running the steps of "Setting up another machine" (`examples/README.md`) in order, each as the existing command it names, so each behaves and reports as when typed: (1) write `~/.config/kp-sync/HOST.toml` (0600, atomic) from the answers (a persistent hub with `--hub` on an encrypted disk, or the runtime hub; key file, or `key_file = false` with `--no-key-file`, or a new encrypted one, made before the profile, with `--new-key-file`, cloud remote, its `rclone_config`, drive and history folder names), or keep an existing one unchanged; (2) `service install daemon` (`--desktop` unless `--no-desktop`) and `service enable daemon --now`; (3) `sync --dry-run`, then `sync`; (4) `drive-setup MOUNT NAME` for each `--drive`; (5) `completion install --alias NAME` with `--alias`, printing the `alias` line for `~/.bashrc`; (6) `doctor`. Missing answers are asked on a terminal (defaults shown) and are an error elsewhere. It prints the whole plan first and asks once before changing anything (`--yes` skips the question, and is required without a terminal); `--dry-run` prints the plan only. It stops at the first failing step, saying which steps remain; running it again repeats the idempotent steps and keeps the profile. It never installs packages, edits `~/.bashrc` or shell files, creates, moves or overwrites a database, retires old scripts or starts an application itself (a main-mode `drive-setup` does, as plugging the drive would) |
| `kp-sync completion install [--alias NAME]... [--dry-run]` | since 0.5.1: write kp-sync's argcomplete registration (generated in-process, so the `register-python-argcomplete` helper need not be on `PATH`) and, per `--alias`, `examples/bash-completion/kps` with the alias name filled in, into bash-completion's per-user directory (`$BASH_COMPLETION_USER_DIR/completions`, else `$XDG_DATA_HOME/bash-completion/completions`). Files already identical are left alone; others are replaced atomically. Loads no configuration (no `--profile` needed) and contacts nothing; the alias itself stays the user's (`~/.bashrc`) |
| `kp-sync doctor [--history] [--self-test] [--json]` | check the installation and report what to fix: units installed and enabled, socket reachable and protocol version, menu entry override still in effect and still calling `kp-sync run` (a KeePassXC update may change the system entry), KeePassXC's reload option, key file readable, rclone remote and probe working (a generated probe lists the remote folder as a sync does, since PLAN 16: a database not yet in an existing remote folder is a warning that the next sync installs it only when that folder's history store is read and holds this database's history or none, a missing remote folder fails with the `rclone mkdir` hint; and that the reach check agrees with a working probe: `reach:NAME` fails, saying to set `reach_check`, when the check fails while rclone reaches the cloud; `rclone:NAME:scope` warns when the remote is a Google Drive with the scope `drive`, also by default, reading only `type` and `scope`), hub on an encrypted disk when `require_encrypted`, the hub's alias and identity (a warning without a valid `/etc/machine-id` or when another hub ID has this `host`), a key written by a client readable by the daemon (keyring possession), swap encrypted or absent (`$XDG_RUNTIME_DIR` is tmpfs, which can be swapped out), that every `kp-sync` call in udevmon's actions selects an existing profile (no `--profile` only with `config.toml`), that kp-access is gone (an ignored `[access_owners]`, or a kp-access `[owner] file-op-cmd` that runs `kp-sync`, fails with the migration), and for sessions `bwrap` (and unprivileged user namespaces), `sftp-server`, `~/.ssh/authorized_keys` editable (regular file, owned, not group/other-writable), no stale `kp-sync-session-*` lines, and the system sshd reachable on localhost. With PySide6 and a display, `gui:qt` fails when Qt cannot start and names the missing library. With udevmon 0.9.0+, the `udevmon` checks: the features kp-sync needs are installed; `status --json` shows a running daemon of the installed version (an older one still running: restart udevmon with the key drives unplugged); `check --json` has no errors, and its warnings about kp-sync's entries are shown (by source with udevmon 0.10.0, else by name); each kp-sync action's `program` exists and is this kp-sync (by real path); the last result of each kp-sync action since the daemon started succeeded (otherwise its time, status, `failure` and output lines). The action list for the profile check comes from `actions list --json`. Older udevmon: the check fails with what to upgrade and the udevmon parts of the profile check are skipped. The `boundvault` checks: see "Key drives through boundvault". Explicit `--history` also reads each history store as `history` does (the cloud and attached drives are contacted; read-only, no password, the persistent history cache unchanged): it names the database's root group UUID, fails a store that holds another database's history and two histories of one database (the load checks of "Database identity"), and warns about a store without a record yet, without history, unavailable, or configured but not attached. Explicit `--self-test` authorizes a five-minute restricted key and a confined localhost SFTP put/get round trip; removes only its own key and runtime artifacts afterwards, never uses the database/key file, and catches shell startup output that breaks SFTP |
| `kp-sync daemon [--foreground] [--debug]` | run the daemon in the terminal for debugging (the service must be stopped); it never detaches, so `--foreground` changes nothing |

### Status presentation (implemented)

Human-readable `status` uses one consolidated block per copy rather than
repeating classification and recorded-copy rows. Group persistent copies
separately from sessions. Lead with copy type, readable name and recorded
state; place version hashes and technical identities on separate secondary
lines. Human-readable status abbreviates hashes to at least 12 hexadecimal
characters, extending prefixes to distinguish versions in loaded history
and displayed status. `status --long` shows full hashes; JSON always retains
full hashes. Prefixes are display-only, not restore identifiers. This favors
narrow-terminal readability over compact wide tables.
Lead with a concise summary of recorded copies, unfinished sessions and
pending decisions, counting identities once. Historical/unknown lifecycle
does not count as established unfinished work.

Use configured endpoint names plus remote paths for cloud copies, host
names for hubs, optional drive aliases, and host/session identifiers for
SSH sessions. Missing names fall back to technical identities; do not
guess a friendly name from unavailable runtime records.

A drive's name is, in this order (`drive_names.py`): its
`[drives.aliases]` entry; its name in boundvault's source folder
(`source show --json`); the udevmon device whose match has both
`drive_serial` and `fs_uuid` (`devices list --json`); its identity.
boundvault goes before udevmon because its commands take that name, while
a drive moved to it may keep an older udevmon device. A name given to two
drives, or two names to one, is not used. Only a computer that seals has
the source folder: elsewhere boundvault knows no names, and the file
system's label is not taken for one, since it is known only while the
drive is in and is often the same on all. Both programs are asked at the
same time, for at most two seconds, only for a drive without an alias, and
without asking for a passphrase; without an answer the identity is shown.
`status --json` does not ask them: its `name` is the alias or the identity.

Distinguish cached synchronization observations from current lifecycle
evidence. Label versions as recorded, do not infer reachability from copy
history, and only claim attachment when runtime evidence supports it.
Show available last-synchronized/last-observed timestamps with readable
ages, labelled according to their actual meaning. Missing values remain
unknown; a history-record refresh is not proof of fresh endpoint contact.
Session blocks distinguish live, retained/unfinished and historical/unknown
lifecycle; retired identities are omitted as specified in Baseline store.
Show decisions and leases separately without implying they are additional
database copies.

The JSON interface retains existing machine-readable identities and fields.
Readable names and lifecycle annotations are additive; aliases must never
replace identity keys or modify synchronization semantics. Daemon-backed
and direct status must apply the same naming and presentation rules.
Presentation/aliases are separate from retirement behavior, and use the same
session lifecycle terminology in daemon-backed and direct status. Ages are
calculated from each copy's recorded synchronization time;
they are not endpoint-observation or reachability claims. JSON retains its
existing identity keys and fields, with display names, lifecycle, summary,
and timestamp/age values added.

`retire-session` without `--confirm` fetches available shared history for a
read-only preview; it may contact configured baseline stores, but it does
not persist or publish history. Applying requires `--identity` and a
byte-for-byte matching `--confirm`, then rechecks runtime evidence while
holding the access-operation and history locks. It does not remove database
copies. A successful local marker remains authoritative for later
publication if a shared store is unavailable.

Global options: `--config`, `--profile`, `--ui`, `--no-wait`,
`--no-daemon`, `--verbose` / `--debug` (message levels are defined under
Logging in the architecture chapter). The client makes a mountpoint, a
`restore --file` path and the `--config` file absolute: the daemon, the
units and udevmon run in other directories. Arguments for an application
(`run -- ARGS`) are passed as given.

### Upgrading an installation

Two commands, so that everything after the installation runs the new
release's code. Neither is ever run by the daemon, a timer or a hook.

`kp-sync upgrade [VERSION] [--check [--json]] [--yes] [--sha256 HEX]` installs a
release from PyPI (default: the newest final release whose wheel is
not yanked; a yanked `VERSION` asked for by number is installed with a
note saying so). A post-release (`X.Y.Z.postN`) counts as newer than
its final, so a default upgrade never replaces it with that final.
`--check` prints the installed and the available version and what would
refuse the upgrade, and changes nothing. With `--json` it emits one
report (`installed`, `newest`, `action`, `can_upgrade`, `refusals`,
`extras`) and exits 1 for a refusal; an environment that step 1
refuses (a checkout, say) is the report's first refusal. An error before
the report (PyPI unreachable, a lock held) also exits 1, with no JSON
and its message on stderr. `--json` is refused without
`--check`. Only `upgrade` contacts PyPI;
it sends nothing but the requests for its package. Steps:

1. **Environment.** The running kp-sync must be an ordinary installation
   in its own interpreter's environment: an editable install, a checkout
   (the imported package is not the installed distribution's) and an
   environment without pip are refused. A `VERSION` older than the first
   release with `post-install` is refused, naming the manual steps.
2. **State.** Refuse, listing every reason together: pending decisions;
   a hub saved since the last sync, or a runtime hub that is the only
   copy (checked from the files, also while a daemon runs); any lease
   (applications, drives, sessions, access); a synchronization the
   running daemon has queued or is running (its `status` `syncing`,
   such as the post-sync for an application its refresh found exited);
   a `keydisk-up-*.pending` marker; another profile's daemon running; a
   running relay (its `relay.lock` held, any profile: its access lease
   can expire while it still serves, see the [relay chapter](relay.md));
   an active `kp-sync-access-owner-*` unit of any profile (kp-access's
   removed owner, whose `access-op` command is gone: "Migration from
   kp-access"; an `upgrade` from the release before runs that release's
   checks, so for that step only the new `post-install` refuses, after
   the package was replaced, and names `systemctl --user stop UNIT`).
   A running daemon is asked;
   whether one runs is read from `/proc/locks`, because connecting would
   start one and taking its lock would make a starting one fail. The
   kernel serves that table a page per read, so a lock changing
   meanwhile can hide a held one: a lock seen once is held, and one
   not seen counts as free only after two identical readings in a row
   (or eight).
   Otherwise the cached status and the unexpired leases on disk are used,
   with a lease per session record. A running daemon's status is asked
   with `"refresh": true`: it looks for applications at once (units,
   D-Bus and processes, under the configuration it runs with) instead of
   at its next poll, so an application that has exited no longer holds a
   lease and one it found only through D-Bus still does. An older daemon
   refuses the field and is asked plainly; its leases may then hold an
   exited application until its next poll. Applications are also looked
   for directly (this profile's application units, processes, and
   KeePassXC's D-Bus name unless its `discover` is off, as the daemon
   does), which covers a stopped or older daemon, whose app leases
   existed only in its memory, and an edited configuration. Without a
   session bus (SSH, a TTY, cron) D-Bus is not asked: a KeePassXC window
   registers on the desktop's bus, which the daemon asks. A
   running unit of an application the
   profile no longer configures counts too; a unit name that starts with
   another existing profile's prefix is that profile's. There is no `--force`: the user closes
   KeePassXC and unplugs the drives. One upgrade or `post-install` runs
   at a time, of any profile (`upgrade.lock` in the default runtime
   directory; `--check` does not take it).
3. **Package.** Download the wheel to a private runtime directory and
   compare its SHA-256 with PyPI's and, if given, `--sha256` (a hash
   from another source is the only check of origin: the file and PyPI's
   hash come from one place). `pip install --dry-run` then checks that
   the dependencies resolve. Nothing has changed so far.
4. **Confirmation.** Show the versions and the packages to install, and
   ask; without a terminal, `--yes` is required. Then repeat step 2.
5. **Stop.** Stop the triggers and idle-sync clients of every profile
   with units, and this profile's daemon, without changing enablement.
   Take this profile's `daemon.lock`, `access-op.lock` and engine lock
   and the other profiles' daemon and engine locks, and repeat step 2
   from the files. The locks matter because a client that cannot start
   the socket unit starts a private daemon; while they are held, launches
   and drive events fail with an error instead of mixing two releases.
6. **Install.** `pip install` of the verified wheel with its
   dependencies, upgrading only what the release does not accept. The
   extras already in use are kept: `keepassxc` when
   `[credentials.keepassxc]` is set or PyNaCl is installed, and `gui`
   when a PySide6 distribution and tomlkit are installed. An extra is
   never added merely because a newer release offers it. `--check` and
   the confirmation name the selected extras without changing anything.
   `pip check` must run and report nothing for kp-sync. pip runs in its
   own session and SIGINT, SIGHUP and SIGTERM are deferred until it ends,
   so closing the terminal cannot leave the package half replaced. One
   that arrived stops the upgrade there; during the hand-over, which is
   not interrupted either, it is reported at the end ("interrupted,
   but finished") and the outcome stands.
7. **Hand over.** Release the locks and run the new `post-install` by
   the same path as this program, so units keep naming it, with the
   triggers of this profile that were running (hidden `--start`) and the
   still-held `upgrade.lock` (an inherited descriptor, hidden
   `--upgrade-lock`): post-install confirms it is that lock and holds it,
   never unlocking it, so no other upgrade or post-install comes in
   between. It runs in its own session, like pip, so the terminal's
   signals do not reach it. Then start the other profiles' ones.
   The release installed runs a command line written by the release
   it replaces, so `post-install` keeps accepting every hidden option
   an earlier `upgrade` passes (from 0.10.0: `--start UNIT`,
   `--upgrade-lock FD`). Options are only added; an old one may later
   be ignored, never rejected. A test parses 0.10.0's command line.

If step 5 refuses, or step 6 or 7 fails, everything that was running is
started again, the daemon included, and the message gives the version
now installed and, when that is the new one, the `post-install`
command; when neither release runs, the pip command reinstalling the
one that was running (`post-install` could not run either). A signal
during a hand-over that failed is reported as an interruption, not as
"but finished".
There is no automatic rollback; `kp-sync upgrade OLD` is the rollback.

`kp-sync post-install` needs no network of its own and is also the step
after a manual pip or pipx upgrade; it does not require a virtual
environment, only that the program the units would name is this
installation's own `kp-sync`, as its installation record lists it (not a
wrapper or another copy reporting the same version, a checkout or an
editable installation). It refuses on step 2's
leases, applications, running relays and kp-access owner units, but the daemon may be running, and neither a
pending decision's own lease nor an unfinished session (its owner dead;
the restarted daemon finds it again from its record) counts, so a
release fixing either can be installed by hand. It rewrites the units
only when this profile has them (otherwise it names `service install
daemon`), and each desktop entry only when it exists, is this profile's
and was not disabled by the user; one that cannot be rewritten safely is
reported and skipped. It registers this profile's boundvault action
again if that changed. Then, with termination signals deferred (reported
at the end as "interrupted, but finished"), it stops the active triggers
and the daemon; takes this profile's daemon, access-operation and engine
locks and checks the leases and applications again from the files, so
that one that began meanwhile refuses; clears start-limit failures; starts
the socket and hub path units (so that a changed socket takes effect and
owns the control socket); starts the daemon with the readiness check of
`service restart`; and starts the timer last, since that can synchronize
at once. The triggers started are the active, the enabled and the
`--start` ones; others stay stopped. A failure starts them, and a daemon
that was running, again. It reports the version, readiness, and other
profiles' units that need their own `post-install`. The daemon's normal
startup sync follows and contacts the endpoints. A second run changes
nothing but the restart.

Outside both: configuration, udevmon, closing applications, the tests
(`tools/releases.py test` stays) and `doctor --history`.

### Explicit maintenance commands

`cleanup` previews obsolete base files across attached configured baseline
stores and the runtime cache. `--store NAME` selects a configured endpoint;
`--runtime` selects only the local cache. Apply requires `--apply` and one
explicit scope. Shared apply additionally requires
`--confirm-writers-paused`: the operator must pause every other writer
sharing this history for the entire operation, including other profiles.
Preview reports candidate filenames/bytes, protected files and blockers;
apply reports deleted filenames and partial errors in the same JSON report.
`--json` selects this report explicitly (it remains the default).
The [baseline cleanup contract](history-and-sync.md#explicit-base-cleanup)
owns retention and concurrency rules.

`repair-history` previews retained versions whose base files are missing
from available history stores and whether each is recoverable; it prints
a JSON report and changes nothing. `--json` selects that format
explicitly. `--apply --confirm-writers-paused`
restores recoverable bases and removes versions whose base exists nowhere.
[Missing bases and repair](history-and-sync.md#missing-bases-and-repair)
owns the rules.

**JSON output** (G2 of the GUI plan; keys may be added, existing ones
keep their meaning; never a password, protected value or database
content). `status --json` as above. `history --json`
(`history_command.history_data`): `database` (`root_uuid`,
`recorded_at`, `host`, or null), `foreign` (`store`, `root_uuid`),
`versions` newest first (`sha`, `time`, `host`, `generation`,
`parents`, `entries`: null without a cached password, `problem`: null
unless the cached base is damaged) and `backups` (`name`, `sha256`,
`entries`, `problem`); a damaged file is listed, never an error, since
a race can preserve one that is no database. Not with
`--record-database`.
`doctor --json`: `ok` and `checks` (`name`, `level`: `ok`, `warning`
or `error`, `message` without the level prefix), same exit status.
`upgrade --check --json`: the check report above.
`drive-setup --dry-run --json` (`drive_setup.preview`): `device`,
`identity`, `lines`, `steps` (udevmon `apply` steps), `udevmon` (its
dry-run diff or null), `rclone`, and through boundvault `boundvault`
(`steps` of its `source apply`, `seal`, `register`, `seal_only`, `key_bundles`:
the bundles of which the drive needs one to open the profile's key file); `--json` without `--dry-run` is refused
(status 2). `drive-retire --json` (`drive_retire.retire_preview`, the
preview only; refused with `--confirm`): `identity`, `record`,
`marker`, `shared_stores`, `first_drive_marker`, `blockers` (status 1
when not empty), `device` (`name`, `udevmon_installed`, `in_drop_in`,
`change`: the udevmon arguments, or null), `device_lines` and
`boundvault` (`name`, `plugged_in`, `bundles` with `name` and `hosts`,
`lines`; null where it is not installed).
`cleanup` (`apply`, `stores`: per scope, keyed by store identity or
`runtime`, `endpoint` (the configured name `--store` takes; null for
`runtime`), `candidates`, `candidate_bytes`, `protected`, `deleted`,
`blocked`; `errors`) and
`repair-history` (`apply`, `versions`, `detached_drives`, `blocked`,
`removed`, `removed_copies`, `stores`) always print JSON.

`service start|stop|restart|status daemon` manages the default daemon unit or
the instance selected by `--profile`. It accepts no resource name, unlike
the named SSH-session and relay commands. Custom configuration paths
without a matching installed profile unit are rejected. Operations run
directly through systemd, not through the daemon being managed. Start and
restart verify control-socket readiness; status never activates the daemon.
Stop does not disable socket/path/timer activation, which may start it again.
Failures are explicit; no forced-kill fallback is added. A stop counts as
clean when systemd reports a normal exit or SIGTERM, or, once nothing
references the stopped unit (its triggers already stopped, as in
`disable --now` and `uninstall`), no exit record with `Result=success`
and an inactive unit: an unclean stop leaves the unit failed, and systemd
keeps failed units with their record. A trigger or client can start the
unit again before kp-sync looks; systemd's properties then describe the
new run (another `InvocationID`), so the result of the stopped one is read
from the journal. If the journal has none, that is reported and is no
failure. `restart` goes on; `stop` (also in `disable --now`, `uninstall`,
`upgrade` and `post-install`) stops the unit again, at most three times,
and fails if it is still started each time.

`service install daemon [--desktop]` writes or refreshes selected-profile
units and required shared templates, then reloads systemd without enabling
or starting anything. Menu/autostart entries are written only with
`--desktop`. Existing activation settings are not changed; file updates
can affect already-active units, and desktop entries affect future launches.
Units and entries name the program by the absolute path of the running
`kp-sync` (symlinks kept, so `~/.local/bin/kp-sync` stays retargetable),
because systemd resolves a bare `ExecStart` name only in fixed system
directories; files naming another `kp-sync` path are still recognized as
generated. Before writing anything, install checks every target
directory and that systemd can start that program, and reports all
problems together; `doctor` repeats the program check on the installed
daemon unit.
The old `install-units` CLI is removed rather than retained as an alias.
The Python `install_units` helper retains its existing default behavior;
the service command explicitly requests files-only and optional desktop.

`service enable daemon [--now]` requires installed units and enables the
configured socket, hub path and idle-sync timer without rewriting files.
`--now` also starts those triggers, not an unconditional daemon launch.
`service disable daemon [--now]` disables all three activation units,
including ones no longer selected in configuration. Without `--now` it
does not stop running units; with it, stop triggers first, then any idle-sync
client service, then gracefully stop/check the daemon.

`service uninstall daemon [--desktop]` disables/stops as above, removes
selected-profile generated unit files and reloads systemd. Shared templates
are conservatively retained, including when no other installed profile is
known, so other profiles and template instances are never broken.
Desktop menu/autostart entries remain unless `--desktop` is explicit.
Removal refuses unsafe, modified or other-profile files before management
begins and rechecks file contents before unlinking. Refused customization
requires manual review; uninstall does not remove drop-ins or vendor units.
Configuration, databases, runtime recovery data and named transient services
are never deleted. Partial failures are reported without claiming rollback.
Repeated disable/uninstall tolerates missing units/files.

These actions support only `daemon`, not transient SSH-session or relay units.
`service status daemon` reports daemon active state plus each trigger's
active and enabled state, without activation. Disabling is not masking or
application suspension: explicit requests, desktop/udev launchers and client
fallback startup may still start the daemon. Do not issue such requests
concurrently with disable/uninstall when a stopped daemon is required.

Exit codes: 0 consistent (or request accepted, with `--no-wait`), 1 error
(including a daemon that cannot be reached or started), 2 usage, 3
decision pending, 4 some endpoints were unreachable. When several apply,
the most important wins: 1, then 3, then 4. `status` uses 0 (in sync) and
10 (sync would change something).

Without the daemon, `status` reports the last sync's cached observations and
the runtime history, including unreachable recorded copies and pending
decisions; it does not contact endpoints. Use `sync --no-daemon --dry-run`
for fresh probes and classification without promotion or shared-state writes.
