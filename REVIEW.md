# Continuing review lessons

This is a compact checklist of lessons that remain useful during changes,
not a chronology or a fresh code-review report. Detailed findings, fixes,
benchmarks and past validation are preserved in Git history. Authoritative
rules live in the chapters indexed by DESIGN; current work is in PLAN.

## History and synchronization

- Identical bytes can be committed independently by different hosts.
  Reconcile their metadata deterministically and union ancestry.
- A recovery marker needs a retry/resolution path, not just a pending
  message. Partial promotion must not fabricate a shared committed version.
- A remote metadata cache is safe only after a fresh checksum/size match;
  timestamps alone do not establish content identity. Reducing cloud
  round trips must not remove pre-write checks or download verification.
- A graph is valid only as a whole: a rule that merges one field per
  record (earliest generation, union of parents) must restore the
  ordering between records, or every later load fails on all machines.
- "Another copy" must mean one that survives logout: hub and session
  records name files in this machine's runtime storage.
- A last-resort path (rescue, shutdown offer) logs its own failures and
  goes on; one bad drive or helper must not cancel it.
- A decision that names a command must not block that command.
- A hash that skips part of a file (the KDBX header) cannot prove that a
  file is unchanged.
- Expiry by age alone empties an idle history: always keep the last
  synchronization's records.
- Session identity is disposable; a historical record is not proof that
  a staged copy still exists. Retirement needs shared markers and reliable
  cleanup evidence, not local deletion or absence-based inference.

## Lifecycle and concurrency

- Daemon-local serialization does not protect preparation in a separate
  hook process. Rapid reinsertion requires the shared keydisk lock and
  pending-up reservation through daemon acknowledgement.
- Releasing locks for user interaction requires observation revalidation.
  Cleanup must also account for in-flight work paused at a question.
- Runs paused at questions can meet at the same question. Share an
  answer between runs only when it holds for every run (the review
  opener, a password each run re-checks); a confirmation whose text
  names no copy (entry or size drop) is always asked of each run.
- A waiting client needs a way out: systemd holds a connection to a
  daemon that never starts. "Restarting after a failure"
  (`auto-restart`) is gone too, not starting.
- Own-write filtering must use committed hashes without swallowing late
  saves or explicit triggers. Session completion must not duplicate sync.
- Keep staged/recovery data after incomplete synchronization, cleanup or
  key revocation. Never clear pending state merely to unblock a test.

## Credentials and formats

- Validate new passwords before caching; keep profile and alternate-copy
  slots distinct. Browser passwords are operation-only.
- Encrypted protocol tests must follow the actual server format, not a
  fake peer repeating client assumptions. KeePassXC increments response
  nonces little-endian; response actions belong to the outer envelope.
  Exercise real optional-library helpers as well as injected fakes.
- Equivalent XML defaults materialized by KeePassXC are not edits.
  Normalize only proven equivalents; preserve genuine-change timestamp
  checks, custom data and settings. Merge CustomData per key.
- No-password KDBX validation cannot authenticate keyed block HMACs.
  Structural checks still reject truncation and trailing data.
- Structural KDBX fixtures are not databases PyKeePass can decrypt.
  Never reuse live staging for synthetic fixtures.
- A page's result shown once can go stale: what it names must be
  checked again when the page is entered (Back and Next change its
  inputs), and a wizard's busy state shared by pages must be counted,
  not a flag one page's late result clears for another.
- An optional value must stay `None` down to the library: `str(None)`
  became a key file named "None", whose failure passed for an
  unreadable copy and accepted any password. Run whole suites again for
  the optional case (`PasswordOnlyCloudSyncTest`).
- pykeepass's `create_database` copies a fixed template: randomize the
  root group UUID (the database identity), and save to a stream (with a
  path it writes `NAME.tmp` with the default mode first).

## Integration and validation

- Synthetic configuration alone does not isolate process environment,
  keyrings, desktop notifications or runtime paths. Patch/inject all of
  them before constructing controllers and clients.
- Real disk topology needs tree traversal and correct serial inheritance;
  do not infer identity from a mount path shared by several drives.
- New default application launches must name the configured hub;
  process discovery must not match arbitrary command-line arguments.
- Check external command exit status: quiet output is not success.
  A successful cached status is neither a fresh probe nor end-to-end
  acceptance. A pairing success is not a provider-driven merge test.
- Unexpected worker/shutdown errors need explicit diagnostics and safe
  retention, not silent thread exits or success-shaped cleanup.
- A mock without the real signature hides a wrong call, also from
  mutation checks: use `autospec`, and run the main path once against
  the real collaborator (a running daemon) before calling it tested.
- GUI: apply exactly what was previewed or confirmed (keep it, drop a
  result that arrives after the choice changed), address records by
  identity in the file as it is now, not by row, and touch widgets only
  on the GUI thread (a `Task`'s `done` to a bound method). A GUI
  command never gets a kill timeout when killing it would leave a half
  done change (upgrade, setup, restore).
- Check what an outside program really does before relying on it, with
  its source or a synthetic live probe: systemd sends unit signals only
  while someone has subscribed, KeePassXC reads its file every 30
  seconds, and `busctl` does not print the D-Bus error name. The fakes
  had confirmed all three assumptions.
- A directory of records that other processes edit is read while it
  changes: a record that goes between listing and reading is no error,
  and a stale one is removed only if it is still what was read.
- Mutation-test affected safety checks. Keep deployment authorization
  distinct from code/test completion.

## Remaining caveats

The latest graphical client's display environment wins for daemon dialogs;
concurrent graphical sessions are not independently routed.
Displaced-file recovery backups intentionally are not ordinary rotated
backups; they remain tied to recovery markers in runtime storage.
`HistoryMaxItems=0` and `HistoryMaxSize=0` mean no entry history, matching
KeePass semantics.

Remaining acceptance gaps belong in PLAN.

## Open findings

Add a code-review finding here (most important first, with
**Confirmed** if reproduced or traced end to end, **Plausible** if it
needs a timing window or an uncommon configuration) and remove it when
it is fixed (the commit records how) or rejected (record why in the
owning design chapter if it is a design decision). Durable lessons go in
the sections above.

The last review (`beta`, 2026-11-03, at `v0.2.0`) produced F1–F11,
all fixed in 0.2.1 and 0.3.0. It read closely the file and drive
endpoints, the engine's observation, write and commit path, baseline
publication, `cleanup.py`, `services.py`, short status hashes, the
kp-access bridge and operations, session `authorized_keys` editing and
`sftp-serve`, credential caching, the rclone endpoint, `drive_sync.py`,
`rclone_credentials.py` and daemon activation controls, and found
nothing further there. Not yet reviewed in detail: the rest of
`daemon/server.py`, `sessions/session.py`, `config.py`,
`integration.py`, the UI modules, and everything added since 0.3.0
(`drive_setup.py`, `drive_retire.py`, `reach.py`, `idle.py`,
`completion.py`).

`merge.py` was reviewed on 2026-12-01 (at 0.8.1).

None open.

### Reviews of changes

The next one starts after the merge of the last entry's branch.

- 2026-12-26, `5eb78dc..5bff900` (everything since the review of
  `1c1087b..5eb78dc` on 2026-12-22, with the fixes of that one), in four
  parts: data, daemon, key file and boundvault, windows and `doctor`. 43
  findings, 17 accepted and fixed on `review-2026-12-26`. The fixes were
  reviewed too (`5bff900..27385b2`): seven findings, all fixed. Left as is: an old file of unknown bytes with a new time
  wins while the key file is away (accepted limit in the history
  chapter); `foreign_check` other than `always` also turns off the
  comparison of old files; a history store that is the only one and
  cannot be written fails the run; a second `down` for a drive acts
  again, since it may be typed by hand.

### Module reviews (whole modules, not diffs)

- 2026-12-22, at `1c1087b`: `state.py`, `history.py`, `classify.py`,
  `verify.py`, with their callers in `engine.py` read only as far as
  needed. Five findings, all fixed in `Review fixes: history merging,
  expiry, the current version and damaged copies`.
- 2026-12-22, at `a78555f`: `kdbx.py`, `content.py`, `repair.py`,
  `pending.py`, `lock.py`, `backups.py`, `daemon/rescue.py`. Findings
  fixed in `Review fixes: rescue, encryption settings, repair and
  backups`; nothing found in `lock.py`. The owner then decided that a
  rescue copy needs confirmation (`Rescue: write to a removable drive
  only once the user confirms`).
- 2026-12-22, at `829f631`: `daemon/` `apps.py`, `client.py`, `dbus.py`,
  `protocol.py`, `systemd.py`, `triggers.py`, `leases.py`, `inhibit.py`.
  Findings fixed in `Review fixes: following applications, leases and
  the daemon's helpers`; nothing found in `protocol.py` or `leases.py`.
- 2026-12-22, at `6233937`: `sessions/records.py`,
  `sessions/diagnostic.py`, `keepassxc.py`, `keepassxc_client.py`,
  `drives.py`. Findings fixed in `Review fixes: drive and session
  records, Test lookup`; nothing found in `keepassxc_client.py`.
- 2026-12-22, at `8e33226`: `cli.py`, `history_command.py`, `log.py`,
  `paths.py`, `tools/releases.py`. Findings fixed in `Review fixes:
  command line, history listing and the release tool`; nothing found in
  `log.py` or `paths.py`.
- 2026-12-22, at `f5a7282`: `drive_retire.py`, `drive_setup.py`,
  `rclone_rcd.py`, `reach.py`, `cloud_contact.py`, `setup_host.py`,
  `udevmon.py`, `idle.py`, `completion.py`. Findings fixed in `Review
  fixes: drive setup, the rcd transport and the cloud reach check`;
  nothing found in `udevmon.py` or `idle.py`.
- 2026-12-22, at `2f1eff6`: `engine.py`, `baseline.py`,
  `endpoints/rclone.py`. Findings fixed in `Review fixes: the engine,
  history publication and rclone listings`, among them the finding left
  open for this review (`_use_own_hub_version`).
- 2026-12-22, at `5415e3a`: `daemon/server.py`, `sessions/session.py`.
  Findings fixed in `Review fixes: the daemon's server and the session
  client`. Left as is: `restore`, `run` and the relay's requests hold the
  lifecycle gate while they wait, also for an answer, so other lifecycle
  requests (a drive's `attach`, a launch) wait with them; a relay GET
  refused for an incomplete pre-sync is served when asked again, since
  the first one took the lease.
- 2026-12-22, at `159c29d`: `integration.py`, `config.py`, `ui/`. Findings
  fixed in `Review fixes: configuration, installed units and dialogs`.
  Left as is: `service uninstall daemon` refuses units written with an
  earlier `idle_sync_interval` or `hub` as modified (reinstall first);
  the progress window comes back after a question even if it was hidden;
  kdialog could not be tried (not installed).
- 2026-12-22, at `b48627a`: `credentials.py`, `access_ops.py`,
  `sessions/authkeys.py`, `sessions/sftp_serve.py`,
  `remote_bootstrap.py`. Findings fixed in `Review fixes: access
  operations, session keys and cached passwords`; nothing found in
  `sftp_serve.py` or `remote_bootstrap.py`. Left as is: a writable
  session or an authenticated relay user can fill the runtime
  directory's memory.
- 2026-12-22, at `fee4bec`: `relay/`, all modules. Findings fixed in
  `Review fixes: the relay's stalled clients, password limits and exits`;
  nothing found in `hosts.py`, `refusals.py` or `daemon_ops.py`. Left as
  is: a key file already at `key_dir/key_name` is taken for a leftover
  and removed or replaced (design, "Key file"); a flood of failed logins
  also locks out valid users for its duration; whoever may connect can
  hold the 16 places for as long as the laptop's read timeout (30 s).
- 2026-12-22, at `47553c1`: `gui/` except `app.py` (covered by the
  reviews below), `desktop_entries.py`, `retire_copy.py`,
  `config_edit.py`, `endpoints/base.py`. Findings fixed in `Review
  fixes: the window's settings, limits and late results`; nothing found
  in `endpoints/base.py`. Left as is: a process name containing a comma
  is split by the applications form. This was the last group.

### 2026-12-22 review of `1c1087b..5eb78dc` (`/code-review high`)

The module-review fixes themselves: four findings, all fixed in `Review
fixes: an earlier hub's record, refused hubs and ssh displays`. Two were
made by those fixes: a launch went on after a refusal of an unencrypted
hub, taken for a failed pre-sync, and a display of an ended ssh login
was kept over a later one. The next review starts after that commit.

### 2026-12-04 reviews of the unmerged G5 stack (`/code-review high`)

The 20 GUI findings (0.13.0 and 0.14.0) were fixed in `GUI: fix the
0.13.0 review findings` and `GUI: fix the 0.14.0 review findings`; four
of the upgrade fix's own five in its last commit, the fifth (`--debug`
blaming `debug` when an older daemon refuses `refresh`) separately.

### 2026-12-05 review of those fix commits (`/code-review high`)

All nine findings are fixed: the queued post-sync answered as not
syncing; Settings' alias removal and overwrite of records edited
elsewhere; a pairing reported that disconnect could not remove; and in
`GUI: fix the minor G5 review findings`, a dropped table reload, a
blocked store counted twice, an empty window name, the Default profile
checked for a `--config` window and Join's Preview re-enabled with a
required field empty.

### 2026-12-08 review of `98510f6..3385290` (`/code-review high`)

Everything since the previous review: its fix commits, the flaky-test
and status fixes, PLAN 26/27, G6.2/G6.3, the live-check findings and
PLAN 28. All ten findings are fixed, in `GUI: a database made in the
window gets its own identity` (every created database shared a root
UUID), `Daemon: share only safe answers between runs` (a safety
confirmation could be answered for another run; also per-question
answers and the launch question taking turns), `GUI: creation messages
that stay, and no unseen database`, `Small review fixes: key file
folder, socket name, logged systemctl` and the CLAUDE.md update. Those
fix commits were reviewed on 2026-12-08 too (`3385290..c720dd5`):
seven findings, all fixed in `GUI: creation results that hold across
Back and setup`; the next review starts after that commit.

### 2026-12-12 review of `c720dd5..4bf4d48` (`/code-review high`)

The relay, PLAN 29–36, PLAN 32 and the small items: eight findings,
seven fixed in `Review fixes: other profiles' relays, stale form and
relay values, retire timeout`, the eighth (a checkout client reaching
the release's already-listening daemon) in `Client: a checkout refuses
the release's running daemon`; the next review starts after that
commit.

### 2026-12-15 review of `0a4898d..b02b80e` (`/code-review high`)

PLAN 37 and 41: three findings, all fixed in `Review fixes: a newer
shared history reaches status and the rescue`. PLAN 41 handled only a
newer runtime `state.json` (a downgrade); the usual case, a newer cloud
or drive history, reached only the journal, so `status` and the rescue
notification said nothing (now the `newer-history.json` marker); and a
`create_ui` patch lacked `autospec`. The next review starts after that
commit.

