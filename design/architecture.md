# Architecture and safety

[Design index](../DESIGN.md)

Integrated synchronisation of a KeePass database (`pass.kdbx`) between the
laptop, a pendrive, Google Drive and remote systems (sshfs sessions, Windows
via the relay). The laptop is the central place for manipulating the
database. Other personal machines (for example a second laptop keeping a
copy on its encrypted disk) run their own `kp-sync` instance against the
same cloud copy and pendrives.

Status: design only. Implementation is a later phase.

## Goals

The owner's original request (the former `info.txt`, in Git history)
described the setting these goals answer: one KeePass database, used
mostly with KeePassXC, changes rarely but can change in two places at
once (for example over sshfs and on the laptop), and the laptop is where
it is handled.

- Detect which copies of the database changed since the last sync.
- Changed in exactly one place: promote that copy to all other locations.
- Changed in several places: merge (password and key file are requested).
- Locations are configurable, with any number of endpoints (from only the
  cloud to cloud + pendrive + remote hosts); remote hosts and the pendrive are
  discovered at runtime.
- Several machines, each with its own hub, and several pendrives (all
  mounting at the same path, possibly holding outdated copies) sync safely
  with each other (see "Machines and pendrives").
- Run only on demand: a daemon starts when an application, a pendrive, a
  remote session or the relay needs the database. Applications and
  the relay pre-sync; a remote session snapshots the current local hub
  directly. The daemon watches while they run and syncs at their end, then
  exits when nothing needs it (see "Daemon and leases").
- Never write anything to a machine's permanent storage (working state,
  backups and temporary copies live in `$XDG_RUNTIME_DIR`). Exceptions: the
  sync history persists where the database itself already lives (the
  cloud and attached configured pendrives for offline use; see "Baseline
  store"), a machine may explicitly keep its hub on an encrypted disk
  (`hub_persistent`), and sshfs sessions add a restricted, expiring
  public-key line to `~/.ssh/authorized_keys` (see "Remote hosts"), and
  a relay keeps its TLS certificate and key and its users file in
  `~/.config/kp-sync/relay/` (0700/0600; never database, key-file or
  password bytes; see the [relay chapter](relay.md)).
- Replace `keepassdb_ops.sh` and `kp-ssh-access.sh` with feature parity (see
  "Feature parity") and the external `kp-access` (by the relay); reuse the kernel keyring
  through `linux-keyctl` and `udevmon` (0.7.0+ for kp-sync's drive
  actions, which need drop-ins, action `order` and `trigger`; 0.9.0+ for
  `drive-setup`, `drive-retire` and `doctor`'s udevmon checks, which use
  its JSON interface; both on PyPI);
  replace the 2-way `kdbx-merge-review` logic with a 3-way merge engine.

## Existing pieces

| Piece | Role today | Role in the new design |
|---|---|---|
| `bin-scripts/keepassdb_ops.sh` | laptop/pendrive/cloud sync (newest mtime wins), launches or raises KeePassXC (or legacy KeePass), inotify watcher, and `kp-access-file-op` mode (the `--file-op-cmd` of `kp-access`: ops dir, `GET`/`PUT`/`DELETE`/`MOVE`, `check_and_sync`) | replaced by the `kp-sync` daemon and its `run` wrapper; `~/bin/keepass` stays as a thin wrapper; the file-op mode became the daemon's access operations, used by the relay |
| `bin-scripts/kp-ssh-access.sh` | sshfs session over a reverse tunnel, ro/rw, copy back on exit (mtime check) | replaced by `kp-sync session` |
| `kp-access` | HTTP DB + SMB key file for Windows, per-request approval for `GET`; `file-ops` feature (`PUT`/`DELETE`/`MOVE`, authenticated users only, gated solely by `--file-op-cmd`) | replaced by the relay ([relay chapter](relay.md)); its glue (`kp-sync access-op`, `[access_owners]`) was removed |
| `keepass-attr` (`kdbx-merge-review`) | interactive 2-way UUID merge (every difference is a conflict, never deletes, standard fields + custom properties only) | conflict UI and entry helpers reused in `kp_sync/merge.py`; the merge itself is a new 3-way engine; the original package stays (`kdbx-url-sync` is unrelated) |
| `keyctl` | ctypes wrapper of the kernel keyring | password cache |
| `udevmon` + `kp-sync drive-sync` actions | starts/stops KeePassXC when a KEYDRIVE pendrive appears/goes (three drives, told apart by serial, all labelled `KEYDRIVE` and mounted at the same path; action `lock = "keydisk"`, `timeout = 120`) | sends `kp-sync up` / `down` on the main laptop, `kp-sync attach` / `detach` on other machines, as requests to the daemon that return at once, always passing the drive identity |

## Packaging decisions

| Component | Decision |
|---|---|
| `linux-keyctl`, `udevmon` | `linux-keyctl` is a Python dependency (the kernel keyring); `udevmon` is a separately installed tool (`pipx install udevmon`, not a dependency or extra: kp-sync only runs its commands and reads their `--json` output, never its files; see "How kp-sync uses udevmon" under Integration points), 0.7.0+ for kp-sync's drop-in (`config.d/50-kp-sync.toml`), 0.9.0+ for the commands that edit or inspect it; both are on PyPI |
| daemon | `kp-sync daemon` as a systemd user service with socket activation and a path unit on the hub; `kp-sync service install daemon --desktop` writes units and desktop entries, then `service enable daemon --now` enables/starts triggers; upgrades: "Upgrading an installation" in the configuration/commands chapter |
| merge | 3-way engine and review model in `kp_sync/merge.py` (pykeepass), reusing field diff, masking and conflict prompts of `kdbx-merge-review`; review is presented through `kp_sync/ui/`, in the Qt review window or the terminal |
| `kdbx-url-sync` | stays in `keepass-attr`, not part of this project |
| remote hosts | nothing installed beyond `sshfs` (as today); no remote helper. Locally, a restricted, expiring line per session in `~/.ssh/authorized_keys` and `bwrap` confine sessions; `sshd_config` is not changed |
| Python environment | the shared venv `~/.venvs/tools` (Python 3.13, `include-system-site-packages = false`; already holds `keyctl`); `kp-sync` is installed there with `pip install -e .` and depends on `pykeepass` (brings `lxml`), `keyctl` and `argcomplete`; TOML uses stdlib `tomllib`. Units and the menu entry call `~/.venvs/tools/bin/kp-sync` by absolute path. Optional docs/dev tools belong in a separate environment. |

## Concepts

- **Hub**: the copy on the machine running `kp-sync`; all merging happens
  there. Each machine has its own hub. The default is
  `$XDG_RUNTIME_DIR/pass.kdbx`; the deployed main-laptop profile explicitly
  uses `$XDG_RUNTIME_DIR/kp/pass.kdbx` (lost on reboot, refilled from
  endpoints). On a machine with `hub_persistent = true` it is a file on
  permanent storage (e.g. `~/data/pass.kdbx` on an encrypted disk), opened
  directly by KeePassXC and never deleted by `kp-sync`. With
  `require_encrypted = true` (default for persistent hubs) `kp-sync`
  refuses to run if that file is not on encrypted storage: a
  dm-crypt/LUKS device (checked with `lsblk`) or a ZFS dataset with native
  encryption and its key loaded (`zfs get encryption,keystatus`). Every
  device below a volume must be encrypted, and a hub that does not exist
  yet is judged by its nearest existing folder.
- **Endpoint**: any other location holding a copy. The engine knows only the
  generic endpoint interface (`fetch`, `store`, `probe`, `available`,
  `readonly`, `identity`); the number and kind of endpoints is entirely up to
  the configuration, from zero (hub only) to many. `probe` returns a cheap
  fingerprint (hash or size+mtime) without downloading, when the type allows
  it. Only a fingerprint that includes a content hash of at least 64
  bits may identify a known version without a download; size and
  modification time alone can survive a same-size rewrite, so such copies
  are downloaded every run (see "Sync algorithm", step 2). Endpoint types:
  - `file`: a path, optionally resolved at runtime. The pendrive is a `file`
    endpoint with `source = "runtime"`: each attached drive is a separate
    instance, created by `kp-sync attach` (or `up`) with its mount point
    and identity, and registered in `drives/`. Several drives can be
    attached at once (e.g. `KEYDRIVE` and `KEYDRIVE1`). The `identity` is
    `SERIAL:FS_UUID` (drive serial plus filesystem UUID, both supplied by
    udevmon as `{drive_serial}` and `{fs_uuid}`, or looked up with `lsblk` from
    the mount point). The mount path means nothing, since all drives mount
    at the same place, and the serial distinguishes sticks cloned with the
    same filesystem UUID. History is kept per identity.
    *Serials kp-sync cannot write as they are.* The
    identity is built from the raw serial and filesystem UUID by one
    function: in the serial, `:`, `/`, `\`, `%`, control characters
    and bytes that are not UTF-8 become `%XX` (uppercase hex of each byte), so a stick reporting
    `_VENDOR_USB-0:0` is `_VENDOR_USB-0%3A0:UUID`. Every other serial is
    unchanged, so existing identities stay as they are (except a serial
    containing `%`, which changes once and appears as a new, unknown
    copy). The encoded form keeps the existing `SERIAL:FS_UUID` grammar,
    so releases that predate it read such records and markers normally;
    they only cannot attach such a stick themselves. A filesystem UUID
    that is not letters, digits and `-` is still refused.
    - Raw identities come only from udevmon (`{drive_serial}:{fs_uuid}`
      in the `drive-sync` action, `devices identify`, a device's
      `match`) and `lsblk`; `drive-sync` splits a raw `--drive-id` at
      its last `:` (a filesystem UUID never contains one) and encodes
      it. Every other `--drive-id`, `drive-retire DRIVE`, `--confirm`
      and `[drives.aliases]` key takes the encoded form.
    - *No real serial.* When a stick has no USB serial, udev reports
      `VENDOR_MODEL-H:L` (vendor, model, SCSI host and LUN), the same for
      every stick of that model; that shape is the only source of `:` in
      practice. The filesystem UUID (random when the stick is formatted)
      then tells such sticks apart, but two clones of one share the whole
      identity and kp-sync sees them as one copy. Their content stays
      safe, since each copy is classified by its hash (an unexpected
      content is a changed or unknown copy, never assumed to be the
      recorded version), but its record follows whichever stick was seen
      last and a `drive-retire` covers both. `drive-setup` therefore
      warns for a serial of that shape: "this drive has no serial number;
      do not clone it, format each key drive separately".
  - `rclone`: commands are configurable (argument lists, no shell). Default
    `rclone copyto REMOTE:pass.kdbx FILE` (download) and
    `rclone copyto FILE REMOTE:pass.kdbx` (upload), as in the current script,
    which updates the file in place and so keeps Google Drive's version
    history. `probe` uses `rclone lsjson --hash REMOTE:pass.kdbx`; more than
    one object with that name (Drive allows duplicates) is an error to be
    resolved by hand. When an empty cloud folder receives the database
    (PLAN 16) is in step 2 of the sync algorithm (history chapter); a
    missing remote root folder is unreachable, never created. The
    rclone config may come from the pendrive (`$XDG_RUNTIME_DIR/rclone`)
    or from a normal path.
  - `command`: arbitrary fetch/store (and optional probe) commands.
  - `session`: a remote system with the database staged for it (sshfs
    read-only/read-write, or Windows via the relay), discovered from
    `$XDG_RUNTIME_DIR/kp-sync/sessions/`; enabled with `[sessions]`.
  Each endpoint has `enabled`, `readonly`, `optional` (absence is silent
  rather than reported) and `on_unavailable` (`skip`, `warn`, `fail`).
- **Profiles**: with one hub and N endpoints the algorithm is identical for
  any N. Example: a laptop with only a local copy and the cloud is a hub plus
  one `rclone` endpoint, with no pendrive and no sessions; commands that
  refer to an unconfigured endpoint (`up MOUNTPOINT`, `session`) report so
  instead of failing obscurely. A machine selects its set of endpoints with
  `--config FILE` or `--profile NAME` (`~/.config/kp-sync/NAME.toml`). A
  second laptop is typically a persistent hub plus the cloud plus runtime
  pendrives, with no sessions and no relay.
- **Version history** (replaces per-endpoint baselines). Every commit
  creates a **version**: the SHA-256 of the committed file, its parent
  version(s) (two or more after a merge), a `generation`, the host and the
  time. The file itself is kept as `bases/<sha>.kdbx`. Separately, every
  **copy** records the version it last held after a sync. A copy is a
  physical location, keyed independently of the machine that synced it:
  `cloud:REMOTE`, `drive:SERIAL:FS_UUID`, `hub:ID`, `session:HOST:ID`.
  History and copy records together form `state.json`, which is shared by
  all machines through the baseline store (see below).
  - The ancestor for a 3-way merge between two copies is the newest common
    ancestor of their versions in the history (like `git merge-base`),
    whichever machine created those versions. A pendrive last synced on
    the second laptop and now plugged into the main laptop is therefore
    merged correctly.
  - A copy whose bytes equal a known version that is an ancestor of the
    current version is simply out of date: it is overwritten (after a
    backup) without merge or password. This covers most outdated pendrives.
- **Endpoint states** (computed per run, for the hub too):
  - `unchanged`: its bytes are the current version.
  - `stale`: its bytes are an older known version (an ancestor of the
    current one); it is a target, never a source.
  - `diverged`: its bytes are a known version that is neither the current
    version nor one of its ancestors (another branch of the history, for
    example committed by a machine that only reached a pendrive store
    while another one committed to the cloud). It is merged with the
    current version using their merge-base, never overwritten.
  - `changed`: unknown bytes, and the copy has a record; the version in that
    record is where it diverged from. For an endpoint with
    `foreign_writers` (the cloud: phones and other KeePass apps write to
    it without `kp-sync`), that is only an assumption: the writer may have
    started from an older cached copy. See "Foreign changes" in the sync
    algorithm.
  - `new`: unknown bytes and no usable record (a drive never seen before,
    or seen so long ago that its version was pruned). It is never promoted
    as the only source; see "Unknown copies" in the sync algorithm.
  - `missing`: unreachable or absent. A committed run's summary shows a
    copy it filled (an attached drive or cloud folder without a
    database, a missing hub) as `installed` instead, and a restore the
    copies it wrote over as `rewritten`.
  The **current version** is computed from the versions held by reachable
  copies (those their records name and the known versions their bytes
  are, so a copy without a record counts too): the **heads** are those that are not an ancestor of another one.
  With one head, it is the current version. With several (branches that
  never met), the one with the highest `generation` (then the latest
  time, then the host name, so every machine picks the same) is the
  current version and the others are `diverged`, so the run merges them.
  If no reachable copy holds a known version, there is no current version
  and all differing copies are merged. A version's `generation` is one
  more than the highest of its parents.
  A missing hub (after a reboot or logout, since `$XDG_RUNTIME_DIR` is
  cleared) is only a target: it is filled from the endpoints, never
  treated as a deletion. When the hub is found missing, its `hub:ID`
  record is cleared, so a file that later appears there without being
  written by `kp-sync` (for example a new database created by KeePassXC
  on an empty path) is `new`, never `changed`, and cannot be promoted. A
  persistent hub is never missing; if its file disappears, `kp-sync`
  stops and reports instead of refilling it.

## Error handling and safety

- Missing pendrive, unreachable cloud or an absent session: skip, report,
  resync next run (no queue).
- One sync at a time: the daemon serialises syncs and coalesces triggers;
  `--no-daemon` runs take the `lock` flock.
- Temporary copies and key file copies never leave `$XDG_RUNTIME_DIR`
  (a tmpfs; with unencrypted swap it may still reach the disk, which
  `doctor` reports).
- No process of kp-sync leaves its memory in a crash report on permanent
  storage, since it can hold passwords and database contents:
  `cli.main` first makes the process not dumpable (`memory_dumps.py`,
  `PR_SET_DUMPABLE`). `RLIMIT_CORE` 0 is not enough where the kernel hands
  dumps to a program. `exec` clears it, so programs that kp-sync starts
  (`keepassxc-cli`, zenity) are not covered. Of a process like that, other
  processes of the user can read only `stat`, `status`, `comm`, `cmdline`
  and `cgroup` in `/proc`; kp-sync uses no more of its own.
  `KP_SYNC_CORE_DUMPS=1` allows the reports, to debug a crash with test
  data.
- A copy whose bytes are unknown is never promoted only because it is the
  only one that differs (today's "newest mtime wins" would let an old
  pendrive overwrite everything).
- A promotion interrupted on a filesystem without atomic exchange (crash
  or drive pulled between displacing and installing) is recovered from the
  displaced file left next to the target on the next sync that sees that
  endpoint (see step 5 of the sync algorithm).
- Removing a synchronized runtime hub during `down` also needs a race
  check: atomically displace it to a uniquely named runtime backup, then
  hash that displaced file against the synchronized content checked before
  the rename. Remove only a match. Restore a mismatch with
  `RENAME_NOREPLACE`, or retain it alongside a concurrently recreated hub
  and leave the decision pending. Never use a hash-then-unlink sequence
  that could delete a newer atomic save. Retain runtime state while any
  client, application or pending decision still needs it; delete
  only this profile's private rclone copies, never the provider's file.
- Desktop notification (`notify-send`, if available) when a decision is
  pending or an endpoint was skipped; without a display, only the log and
  `status`.
- Logging: stderr (terminal clients), the journal (daemon), plus `log` in
  the run dir. `INFO:` outcomes, warnings and `ERROR:` problems are always
  written. Routine diagnostics (rclone timings, credential-copy and rcd
  housekeeping, fallbacks such as a private daemon start) keep the
  `INFO:` prefix but are hidden when a user command writes to a terminal,
  unless `--verbose` or `--debug` is given. A message that reports a
  caught failure and its reason stays always visible, since it may be
  the only explanation of a degraded result. Writing a message never
  raises: a full log file or closed stderr must not abort the work. The daemon, `service-run`,
  `relay-serve`, `sftp-serve` and `drive-sync` (and the command a hook
  submits) never hide them, since udevmon and the journal re-log them; non-terminal callers keep them too. `--debug` or
  `KP_SYNC_DEBUG` (any value but empty, `0`, `false`, `no`, `off`) adds
  `DEBUG:` lines that explain decisions: sync lock waits, each copy's
  state with short observed/recorded hashes and how it was observed,
  restarts, the outcome, daemon requests (field names only) and sync
  queueing, and the duration/result of configured commands and the
  `keepassxc-cli` check, and the command line of every external program
  it runs (`log.logged`), configured commands included: their arguments
  are already visible in `ps` and in the configuration, and debug is
  opt-in. Dialog and notification commands show only the program and
  option names, since their text can quote database content. It
  replaces `KEEPASSDB_DEBUG`. Logging never carries passwords, stdin or
  command output, so secrets belong in files or stdin, never in
  configured arguments. A client's `--debug` also debugs its request in
  the daemon (PLAN 8): the request carries `"debug": true`, and every
  `DEBUG:` line written while the daemon works for it (its handling,
  and a sync run it starts, waits for or joins) goes to the journal
  tagged `[rN]` with the request's number, and, for a waiting client, to
  its terminal as `log` messages. A run shared by several requests is
  debugged if any of them asked, and its lines go to each of them;
  concurrent requests without `--debug` add no `DEBUG:` lines. The flag
  is a per-request context (`contextvars`) carried into the threads that
  work for the request; relaying stops when the request's reply is
  sent. A daemon from before PLAN 8 refuses the field: the client then
  repeats the request without it and prints a `DEBUG:` note that the
  daemon is not debugged. A whole daemon is still debugged by running
  `kp-sync daemon --debug` with the service stopped, or by setting
  `KP_SYNC_DEBUG=1` on its unit. `daemon --foreground` is accepted for
  compatibility and the client's fallback start: the daemon never
  detaches by itself.
- `--dry-run` on `sync` (and `status`) performs steps 1 to 3 only.

## Feature parity with the replaced scripts

- Launch KeePassXC, or raise and move to the current desktop an existing
  window (`wmctrl`); `keepass-legacy` for the old mono KeePass.
- Ask whether to launch when the cloud is unreachable
  (`confirm_without_cloud`); otherwise a warning dialog says how long
  since the cloud was last reached (see Lifecycle).
- Sync progress dialog (zenity pulsate) when a display is present.
- `kp-access-file-op` behaviour (now the daemon's access operations, used
  by the relay).
- sshfs sessions in `ro` and `rw` mode with copy back (now through `sync`).
- The inotify watcher (now the daemon, only while a lease is held).
