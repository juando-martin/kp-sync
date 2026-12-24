# Daemon and runtime lifecycle

[Design index](../DESIGN.md)

## Daemon and leases

`kp-sync` runs only while something needs the database. One daemon per
user and profile (`kp-sync daemon`, the systemd user service
`kp-sync.service`) does all syncing on that machine; every other `kp-sync`
command is a short client that sends it a request over a Unix socket.

- **Activation**: `kp-sync.socket` listens on
  `$XDG_RUNTIME_DIR/kp-sync/control.sock` (socket 0600, directory 0700) and
  starts the service on the first request. A daemon started without
  activation binds its own socket under a temporary name, sets its mode
  and listens before renaming it into place, so a client never finds it
  unready. The daemon checks the peer's
  uid (`SO_PEERCRED`) and rejects anyone else. Requests and replies are
  JSON lines with a protocol version and a small fixed set of requests
  (`sync`, `attach`, `detach`, `run`, `up`, `down`, `eject`, `lease`,
  `release`, `status`, `resolve`, `restore`, `access-op`, `ui-reply`,
  `subscribe`).
  Any request may carry `"debug": true` (a client's `--debug`; see
  Logging in the architecture chapter); a waiting client then also
  receives `{"type": "log", "message": "DEBUG: ..."}` lines before its
  reply.
  Each message is bounded to 1 MiB; unexpected fields, non-finite
  JSON numbers and invalid argument shapes are rejected. A client of
  another version is refused with a
  clear error.
- **Events**: `subscribe` (for the GUI; no other field, waiting, no UI)
  never starts a daemon (the client does not activate one) and is
  answered `{"type": "accepted"}`, then with
  `{"type": "event", "event": KIND, ...}` lines on the same connection:
  first the current state, then each change, checked every half second.
  Kinds: `sync` (`syncing`, while a sync is queued, holds or waits for
  the sync slot; `waiting`, while one of its questions has been open
  longer than a minute; `runs` started; `last`: `run`, `action` or `failed`,
  `dry_run`), `leases` (`leases`: `name` and `kind` of each) and
  `decisions` (`count` of pending decisions, `null` while the file is
  invalid). Events carry no database content, paths, decision details
  or questions; a client reads `status` for detail. The subscriber
  sends nothing more (anything it sends ends the stream), holds no
  lease, so the daemon still exits when idle, and its stream ends when
  the daemon stops. At most four subscribers at once, so requests keep
  their places. It is an added request, not a new protocol version: a
  daemon that predates it answers "unknown daemon request".
  `daemon.client.Client.subscribe` returns the client side, an iterable
  `Subscription` whose `close` (from any thread) ends it. `status`
  also carries `syncing` and `waiting`, and accepts `"refresh": true` (the daemon
  looks for applications before answering, for `upgrade`; an older
  daemon answers "unknown request field"). A failed discovery is logged
  and the leases of the last poll are reported; a stopping daemon does
  not look. Dropping an exited application's lease queues its
  post-sync before the answer, which then has `syncing` true.
  Discoveries are numbered, so an older one never replaces
  the leases of a newer one. No secret ever crosses the socket (a password typed in a
  client's terminal goes straight into the keyring, see Credentials).
- **Thin daemon**: the daemon only queues requests, tracks leases and
  triggers, and owns the UI; every decision about copies is made by the
  sync engine, the same code `--no-daemon` runs. Time, systemd and D-Bus
  are reached through small interfaces, so the daemon is tested with a
  fake clock and fakes of both. `kp-sync daemon --debug`
  runs it in a terminal for debugging (after stopping the service).
  Without systemd, a client that finds no socket starts the daemon itself
  with `setsid`. `--no-daemon` runs the engine in-process (tests,
  debugging), guarded by the `lock` flock so it never runs beside a daemon
  sync. With several profiles on one machine, each has its own instance
  (`kp-sync@PROFILE.service`), socket and run directory: the default
  profile uses `$XDG_RUNTIME_DIR/kp-sync/` and the runtime hub
  `$XDG_RUNTIME_DIR/pass.kdbx`; any other profile uses
  `$XDG_RUNTIME_DIR/kp-sync-PROFILE/` and `$XDG_RUNTIME_DIR/PROFILE/pass.kdbx`
  unless it sets `hub`. Every path below is relative to the profile's run
  directory.
- **Leases**: the daemon keeps working while at least one lease is held.
  A lease is held by:
  - an application started through the wrapper (`kp-sync run`), for the
    life of its systemd unit (see "Applications");
  - an application started without the wrapper, found through D-Bus or
    by process name (see "Applications");
  - an attached pendrive, from `attach` to `detach`, so the drive is kept
    current and can be removed at any moment. A drive that goes without
    an event (udevmon stopped, a provider that no longer watches it) is
    found by the drive check, every `poll_interval` and after each sync,
    and handled as the event that never came, through the same steps.
    Its record says how it arrived, and the check undoes that: `down`
    after `up`, `detach` after `attach`, whether the mode came from the
    profile or `--mode`. A record without it (written before this rule)
    is only detached. The real event is ignored if it still comes, and
    the check's if the real one came first or the drive is back. When
    the system cannot say what is mounted, or lists something at the
    drive's mount point without a serial number or UUID, the drive is not
    gone. Only this
    check removes a record; a sync of the daemon leaves stale ones;
  - an sshfs session, for the life of the `kp-sync session` client;
  - a relay ([relay chapter](relay.md)), from
    `BEGIN` to `END`, renewed by every operation
    and expiring after `access_lease_ttl` (default 1 h) without
    operations; expiry only stops it from keeping the daemon running
    (`staging/` stays until `END`, and the next operation takes the lease
    again);
  - pending decisions, while there is a display to ask on.
  Connection-bound leases (sshfs sessions, waiting clients) end when the
  client's connection closes, so a crashed client cannot pin the daemon.
  A session client that cannot take its lease again (the daemon does not
  start) reports it once and keeps trying; it never ends the ssh session.
  Named leases (drives, the relay's access) are kept in `leases.json` and survive
  a daemon restart. Application leases need no client: on start the
  daemon looks for active `kp-sync-app-*` units and for the KeePassXC
  D-Bus name and takes their leases again, so `kp-sync run` returns once
  the application is started.
- **Named access services**: `kp-sync service start|stop|status` manages
  `[ssh_sessions.NAME]` and `[relays.NAME]` entries as transient systemd
  user services. A named SSH service runs the normal session owner without
  an attached terminal; it retains the SSH connection and lease until
  stopped, then revokes the key and runs the normal post-sync; lifecycle
  messages and errors go to the journal. These units survive terminal
  closure, but are not enabled to survive logout or reboot. They do not
  replace or modify the daemon's installed units. A relay has its own stop
  timeout and ordering after the daemon unit (relay chapter,
  "Lifecycle"). The removed `access-owner` resource (kp-access) is
  refused; upgrades refuse while one of its units still runs.
- **Daemon service controls**: `kp-sync service start|stop|restart|status
  daemon` addresses the installed default/profile unit directly through
  systemd. It does not send its lifecycle request through daemon IPC.
  Start/restart verify socket readiness, and status does not activate it.
  Stop preserves the existing graceful final-sync/recovery behavior and
  leaves socket/path/timer activation enabled. These commands do not install
  units or authorize production operations during implementation testing.
  Files-only install, activation enable/disable and profile-scoped uninstall
  are separate
  actions, with systemctl-like `--now` semantics. Their file-preservation,
  desktop scope and reactivation limits are owned by the
  [command contract](configuration-cli.md#explicit-maintenance-commands).
- **Life cycle**:
  1. First application or relay access lease: sync (the **pre-sync**). A
     remote session instead stages the current local hub and takes its lease
     without a pre-sync, so startup does not wait on the cloud. Staging holds
     the engine flock while copying the hub and recording the session's
     exact snapshot hash if it is already in the local version DAG. The first
     remote save then has known ancestry even before the first poll.
     An uncommitted/unknown snapshot is not invented as a committed version;
     it retains the normal unknown-copy review safeguards. A wrapper
     waits for pre-sync up to
     `prestart_timeout` (default 20 s) when a hub is available; if the cloud is slow or
     unreachable, the application starts on the hub as it is. When the
     pre-sync finished without reaching the cloud, a warning dialog
     (zenity/kdialog; a notification with a custom command or without a
     display) says so and how long it has been since the cloud was last
     reached, shown beside the application without delaying it; with
     `confirm_without_cloud` the same text is a question asked before
     launching (no launch on "no"). A pre-sync still running at the
     timeout gives no warning when the application starts. *Since 0.5.0:* when that pre-sync later finishes
     without reaching the cloud, the same warning dialog is shown then,
     beside the running application, in both modes (it can no longer be
     a question; the application is open). The cloud reach check
     (endpoints chapter) makes a clearly offline pre-sync finish within
     `prestart_timeout`, so the warning, or the `confirm_without_cloud`
     question, normally comes before launch. While
     the cloud stays unreachable, each daemon sync (including the hourly
     idle sync) notifies, at most once per `cloud_warning_hours`, when
     the hub holds changes not yet synchronized and the cloud has not
     been reached for that long. If the hub is absent
     at that timeout, the launch request waits for the same pre-sync to
     finish, then launches only if the hub exists. It does not abandon the
     launch merely because downloading the first copy takes longer than
     the fast-start timeout. A pre-sync that fails is like one that cannot
     reach the cloud: the application starts on an existing hub, with a
     notification that names the failure. If no copy could be
     reached and the hub does not exist, the application is not started
     on it: the user is told that no copy of the database is available
     (insert a pendrive or check the cloud), so KeePassXC is never left to
     create an empty database at the hub's path.
     Configured writable pendrives retain history for cold offline startup
     under the [baseline store contract](history-and-sync.md#baseline-store).
     A drive lacking history is not automatically trusted to bypass pending
     unknown-copy decisions, even when it is the only reachable database.
  2. While leases are held: watch the hub's directory and sync after each
     save, sync when a drive is attached or a session uploads, and poll
     the endpoints every `poll_interval` to bring in cloud edits (phones).
  3. A lease ends: sync (the **post-sync**), so whatever that client
     changed is promoted at once.
  4. No lease left: after `idle_exit` (default 2 min, which avoids a
     restart for a quick relaunch) the daemon exits. While it is not
     running nothing is synced, apart from the triggers below.
- **Triggers without a lease**: any request (`sync`, `attach`, `status`,
  ...) starts the daemon through the socket. With `hub_path_unit`
  (default true) a systemd path unit (`kp-sync-hub.path`,
  `PathChanged=` on the hub file itself, not its directory, which in
  `$XDG_RUNTIME_DIR` or `~/data/` changes all the time; systemd also
  watches the parent for renames, so rename-saves are caught; the path
  is written as it is, with only `%` doubled, because systemd undoes no
  escapes there) starts it
  when the hub is saved by a program it did not know
  about; that save is synced, as a foreign change if a sync had rewritten
  the hub while that program might have had it open. With `idle_sync`, a
  systemd timer (`kp-sync-sync.timer`, at login and every
  `idle_sync_interval`, default 1 h) asks for one sync without holding a
  lease. It is on by default for a persistent hub (so the second laptop
  has the latest content when it later goes offline) and off for a hub in
  `$XDG_RUNTIME_DIR`, which usually does not exist when nothing uses it.
  *Idle sync while offline* (since 0.5.1; PLAN "Proposed improvements"
  9). The timer runs `kp-sync sync --idle`. Before contacting the
  daemon (so an offline run neither starts it nor queues its startup
  sync), an idle run checks every enabled `rclone` endpoint locally:
  its provider credentials must be published (`rclone_config`) and its
  cloud reach check must pass. When every cloud fails and an idle sync
  ran within the last eight `idle_sync_interval`s (`idle-sync.json` in
  the run directory, written by each idle sync that ran), the run is
  skipped with one `INFO` line and exit status 0. A cloud the check
  cannot judge (`reach_check = false`, no derivable server) counts as
  reachable, so the sync runs; so does a profile without a cloud. One
  idle sync still runs every eight intervals while offline, so daemon
  syncs keep checking `cloud_warning_hours`; when the cloud comes back,
  the next hourly check passes and the normal interval resumes at
  once. An idle sync that ran exits 0 even with unreachable copies
  (pending decisions still exit 3), so the timer's unit does not fail
  every hour offline. Syncs triggered by saves, drives, sessions,
  applications or the user never use `--idle`.
- **Serialisation**: the daemon runs one sync at a time. Triggers that
  arrive during a sync are coalesced into one more run afterwards, so
  nothing is lost and no caller is told "busy". Waiting for the user never
  blocks other syncs (see "User interaction"). A background request
  (`ui = none`) that is joined by a client with a UI takes that UI, so the
  waiting client's questions are asked rather than deferred. `down`
  keeps the hub while any sync is in flight, including one paused at a
  question with the sync slot released.
  Hub and session file-change detection is deferred while the sync slot
  is held: a completed run records the committed hash, not an arbitrary
  end-of-run file snapshot, so its own writes do not trigger another run
  but a later save still does. Explicit and drive triggers remain queued.
  When a question releases the slot, file-change detection remains active.
  The session client owns its normal post-sync; dropping its connection
  lease or removing an already-cleaned session record does not request
  another sync. Crashed owners are handled by the dead-session worker,
  which revokes access, post-syncs and retains the staged copy on failure.
  After successful cleanup, private retirement progress is written before
  staged files are removed. The daemon retries cleanup after a crash, then
  commits the session tombstone and clears progress only after verifying it
  in runtime history. That cleanup runs in a worker, since it can wait
  for `access-op.lock` and the cloud, and is tried again ten seconds after
  a failure; the daemon does not exit while it runs. Pending or failed
  sync/cleanup leaves the staged data
  and recovery record intact. The access `END` uses the same ordering while
  holding `access-op.lock`; access lifecycles have unique history identities
  so cleanup never tombstones a reusable identity.
- **Stop**: on `systemctl --user stop`, logout or shutdown the daemon runs
  a final sync with `--ui none` within the unit's `TimeoutStopSec`
  (default 90 s). While a lease is held it takes a logind *delay*
  inhibitor for shutdown and sleep, released after the final sync (or
  after logind's `InhibitDelayMaxSec`), so shutdown and suspend wait for
  it. Logout cannot be delayed this way.
  It is held as long as a lease is, not only while a sync is due, since
  KeePassXC may save as the screen is locked for the suspend. When logind
  announces a suspend or shutdown (`PrepareForSleep`,
  `PrepareForShutdown`, read with `gdbus monitor`), the daemon lets go
  once no sync was due or running for two seconds (`SETTLE`); a sync that
  waits for an answer does not count. It takes the inhibitor again when
  the system is back. Without `gdbus`, logind's limit ends the wait (5 s
  by default, 30 s on some systems). logind refuses the inhibitor
  while it is suspending, waking up or shutting down; that is no error,
  and it is asked again every five seconds. No unanswered question holds
  the stop (see "one desktop question at a time" in the interaction
  chapter).
  *Order.* When the user's systemd stops, KeePassXC must save before the
  final sync, and the provider must withdraw the credentials after it.
  Each user of something is ordered `After=` its provider, so it stops
  first: application units after the profile's daemon, the daemon after
  `boundvault.target` (nothing without boundvault). An application
  outside kp-sync's units has no such order: `close()` waits up to 5 s
  (`APPLICATION_WAIT`) for the known ones, only when systemd itself is
  stopping, since an upgrade restarts the daemon under an open
  KeePassXC. A stopping daemon starts no application: systemd would
  hold that start until the daemon had stopped. The stop limits now add
  up (90 s each for the application and the daemon) beyond the user
  manager's own; the application's limit waits for a measurement of how
  long KeePassXC takes to close.
- **Unsynced hub (rescue)**: where the hub lives in `$XDG_RUNTIME_DIR`,
  logout wipes it. As soon as a save cannot be promoted to any other copy,
  the daemon notifies "pass.kdbx is not synced anywhere else: insert a
  pendrive to save it" (with a *Save to pendrive* action), and `status`
  shows it. Any KEYDRIVE drive attached then is synced normally. Other
  removable drives are written only after the user confirms, with that
  action or in the question at stop (owner, 2026-12-22: a borrowed stick
  must not receive the database unasked, and kp-sync never deletes a
  rescue file). The answer is acted on at once, not at the next sync: the
  writable removable drives mounted then, or the first ones mounted
  within `rescue_wait`, each receive a rescue file
  `pass.rescue-HOST-TIME.kdbx` (encrypted like any copy; the key file is
  never written next to it). At stop, if the hub is still the
  only copy of its content and a display is available, the same offer is
  shown as a dialog (Qt with the Qt dialogs, else zenity; see the GUI
  chapter) that waits up to `rescue_wait` (default 60 s, within
  `TimeoutStopSec`) for a drive. The check follows every run, failed ones
  too. A session's staged copy is no other copy: it is in the same
  runtime storage. A notification, drive or listing that fails is logged
  and never stops the offer, the other drives or the run. A rescue file
  is brought back with `kp-sync restore --merge --file`, or by attaching
  the drive. Nothing is written to the machine's own disk.
- **Crash**: the service has `Restart=on-failure`; named leases and
  pending decisions are reloaded from the run dir. Clients holding a
  connection-bound lease (a `kp-sync session` client, a waiting client)
  reconnect through the socket and take their lease again; until they
  do, a session whose owner process is alive counts as a lease.
  A profile the daemon cannot load is not a crash: it logs the error
  and exits with status 78 (`EX_CONFIG`), which the unit's
  `RestartPreventExitStatus=78` keeps from restarting it every two
  seconds; the next request through the socket tries again. A client
  waiting for a reply checks every two seconds that a daemon is there
  to answer: when it twice finds no process holding `daemon.lock`
  while systemd reports the service failed, inactive or restarting
  after a failure (`auto-restart`), with no daemon holding the lock in
  between, it stops waiting with an error naming the service's journal
  (both sources, since a daemon in another PID namespace is missing
  from the lock table and a private daemon has no unit). systemd would
  otherwise hold the connection without end, for instance for a daemon
  that crashes at start and is restarted every two seconds.
- **Periodic tick failures**: each refresh step is isolated and logged.
  Transient adapter failures (drive discovery, application/session refresh,
  hub watch or inhibitor update) back off exponentially up to
  `poll_interval` (60 s when polling is disabled) and preserve the last known
  leases; after five consecutive failures of one step, the daemon exits so
  systemd can restart it. Two conditions a restart cannot cure are not
  such failures: without a free inotify watch (a per-user limit) hub
  saves are found by the hub's hash, and an inhibitor that exits by
  itself (no logind) is reported and tried again after a minute. A malformed
  `pending.json` is different: keep the daemon serving status and other
  requests, hold a pending lease, notify the user, and refuse sync requests
  until the file is repaired. Never overwrite or discard corrupt pending
  state; `doctor` reports it.

## Runtime state (all under `$XDG_RUNTIME_DIR/kp-sync/`)

For a non-default profile, read the profile's run directory instead (see
"Daemon and leases").

```
bases/         <sha256>.kdbx, one file per version kept in the history
state.json     schema version; versions (sha, parents, generation, host,
               time, content hash, size); copies (key, version held, file
               hashes as seen there: SHA-256 and whatever the remote offers,
               e.g. MD5; record generation; last sync time and host);
               terminal retirement markers keyed by exact session identity
drives/        <identity>.json per attached pendrive (mount point, identity,
               attach time)
backups/       timestamped copies taken before any overwrite (pruned to N)
sessions/      <id>.json per active session (host, mode, pids of the owning
               client and of its ssh), <id>.key (its ssh key pair) and
               <id>/, the directory exported to that session, holding only
               the database and the key file (its public key is a line in
               ~/.ssh/authorized_keys, see "Remote hosts")
session-retirements/
               private cleanup progress, removed only after runtime history
               retains the corresponding terminal marker
diagnostics/   isolated doctor SFTP exports and short-lived session keys;
               never discovered as database endpoints or daemon leases
rclone/        `<endpoint>.conf`: private copy of the externally provided
               rclone config, removed under the draining rules in
               "Integration points" (approved, not yet implemented); the
               external file itself is never touched
relay/         `http.sock`, the relay laptop server's socket (the ssh
               forward's local end; no TCP listener on the laptop)
relay.lock     held by a running relay laptop server (one per profile)
staging/       the relay's ops dir (access operations); holds only the
               database, its temporary upload names and nothing else
tmp/           fetched copies during a run (removed afterwards)
control.sock   the daemon's socket (0600)
daemon.stopping  written by a daemon as it begins to stop (before its
               final sync, lock still held), removed by the next one: a
               client then reads files instead of connecting, since a
               connection queued on systemd's socket would start a new
               daemon once this one exits
leases.json    named leases (drives, relay access) for a daemon restart
lock           flock held during a sync; keeps `--no-daemon` runs and the
               daemon apart
pending.json   decisions waiting for the user (see "User interaction")
choices.json   conflict choices already made, reused if a merge is redone
inflight.json  locally staged candidate versions awaiting consistent promotion
foreign-copies.json  copies found to be another database (PLAN 17), by
               identity: their SHA-256 and root group UUIDs
hub-version.json  the version this machine's hub held at its last local
               sync (see "Copy records" in the history chapter)
log            current-boot log (also sent to the journal / stderr)
```

Directories are 0700, files 0600. All writes of `state.json` and copies are
atomic (write to a temporary file in the same directory, fsync, rename).

`bases/` and `state.json` here are a working cache of the baseline store
(below). Everything else, including backups, is lost on reboot (also on a
machine with a persistent hub: only the hub itself is persistent there). The durable
backups are Google Drive's version history and the base files still kept in
the baseline store (each is a complete earlier version). `kp-sync` never
deletes or trashes remote versions of the database.
