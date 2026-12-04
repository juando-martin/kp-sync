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
- Session identity is disposable; a historical record is not proof that
  a staged copy still exists. Retirement needs shared markers and reliable
  cleanup evidence, not local deletion or absence-based inference.

## Lifecycle and concurrency

- Daemon-local serialization does not protect preparation in a separate
  hook process. Rapid reinsertion requires the shared keydisk lock and
  pending-up reservation through daemon acknowledgement.
- Releasing locks for user interaction requires observation revalidation.
  Cleanup must also account for in-flight work paused at a question.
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

### 2026-12-04 reviews of the unmerged G5 stack (`/code-review high`)

Checked against the code at `fix-upgrade-stale-app` (the stack's tip).
Fix in the stack's own branches, bottom up, then rebase the rest.

0.13.0 (`main...gui-g5-services-debug`):

- **Confirmed** Maintenance cleanup of a shared store always fails: rows
  are keyed by `store.name` (the identity, `cloud:REMOTE`), but
  `cleanup --store` matches `endpoint.name` (`gui/commands.py`
  `cleanup_apply`, `cleanup.py`). The test uses a hand-written key.
- **Confirmed** `RestoreDialog.applied` says "Restore finished." for any
  exit code (1 error, 3 pending, 4 missing); only exceptions count.
- **Confirmed** `_json(..., accept=(0, 1))` drops `outcome.output` when a
  command fails before printing JSON: the page shows "gave no readable
  answer" (offline `upgrade --check`, unknown store, lock timeout).
  `design/configuration-cli.md` wrongly says `upgrade --check --json`
  "exits 1 only for a refusal".
- **Plausible** Upgrade and restore run under the 600 s `TIMEOUT`;
  `subprocess.run` then SIGKILLs the child, so `upgrade` cannot restart
  the units it stopped (slow pip), and a restore waiting on a question
  is reported failed while the daemon may still commit it.
- **Plausible** The Upgrade page confirms the checked version but runs
  `upgrade --yes` without it: a release published meanwhile is
  installed unconfirmed.
- **Confirmed** (nit) `MaintenanceApplyDialog` says "Maintenance
  finished." when `report["errors"]` is not empty.
- **Confirmed** (nit) One "writers paused" checkbox enables both cleanup
  and repair apply; either preview or selection unticks both.
- **Plausible** (nit) Restart window (`execve`) ignores
  `MainWindow.busy_dialog()`, orphaning a running apply.
- **Confirmed** (nit) History keeps the last preview after the selection
  or mode changes; Restore applies the new choice.
- (nit) The debug-sync test uses a hand-written client fake, not
  `autospec` plus a socket-level run of the relay path.

0.14.0 (`gui-g5-services-debug...gui-g5-profiles`):

- **Confirmed** `SettingsPage.save_record` runs in a `Task` worker thread
  and calls `fill_tables()`: Qt widgets touched off the GUI thread.
- **Confirmed** Record edits are addressed by row index captured when the
  modeless window opens; a Remove meanwhile makes the save delete or
  overwrite another app/endpoint. Address by the original name/record.
- **Confirmed** `commands.profiles()` lists `config.toml` as profile
  "config"; `--profile config` then runs a second profile (own hub,
  keyring key, units) on the default profile's file. Show the default
  profile as its own entry; the test expects the wrong one.
- **Confirmed** A failed Remove leaves the row out of `self.tables`
  (`saved` does not reload); the next table save writes the removal.
- **Plausible** Join: a preview finishing after a field edit sets
  `ready` again; Set up then applies answers never previewed.
- **Confirmed** Join never checks the cloud folder (design/gui.md wants
  an existing `REMOTE:PATH`); reuse `cloud_folder_state` and require
  `used`.
- **Confirmed** (nit) After a partial `setup` failure Join refuses with
  "exists already" and offers no way to finish.
- **Confirmed** (nit) `all_dialogs()` includes the embedded Settings
  page; closing while it saves `show()`s it over the current page.
- **Confirmed** (nit) `pairing_status` ignores the pre-PLAN 19
  host-named association directory that `_private_directory` migrates;
  Disconnect is disabled unless `[credentials.keepassxc]` is set.
- **Confirmed** (nit) `settings.save_table` assigns plain dicts, so
  tomlkit drops comments in `[[endpoints]]`, `apps` and aliases, against
  the page's promise.

Upgrade fix (`67ab572...fix-upgrade-stale-app`): four findings fixed in
the commit after `6538fb2`. Open:

- (nit) With `--debug`, an older daemon refusing `refresh` makes
  `Client.request` blame the `debug` field (a false "predates
  per-request debugging" line and a third connection) before
  `read_status` falls back.
