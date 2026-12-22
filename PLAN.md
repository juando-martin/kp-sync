# Implementation plan

The authoritative behavior is indexed by [DESIGN.md](DESIGN.md).
This file records current scope and acceptance, not a chronological log.
Superseded descriptions and detailed past reports remain in Git history.
Keep only current status, unfinished work and lessons with continuing value.

## Current status

Release `v0.15.0` (2026-12-15) is current, on PyPI; the laptops
(`alpha`, the main one, and `beta`) update with `kp-sync upgrade`.
0.13.0 completed the Qt window (PLAN 23); 0.14.0 replaced kp-access
with the relay (PLAN 25); 0.15.0 released items 37-43. On `main`,
unreleased: the fixes of the module reviews (every module, 2026-12-22;
REVIEW.md) and rescue copies written only after confirmation
(Lifecycle, "Unsynced hub"). Phases 0-6, 8 and 9 of "Implementation phases" in
`design/development.md` are implemented, with the later post-release
work: maintenance commands (`cleanup`, `repair-history`, `service`),
cold offline pendrive startup, session record retirement, readable
status and drive aliases, rclone credentials separated from drive
attachment (`drive-sync`, the provider's private copy), the optional
`rclone rcd` transport, and the proposals released below. Phase 7
(old-script retirement on `alpha`) needs the owner's approval.

| Area | Acceptance |
|---|---|
| Core, merge, cloud and shared history | Synthetic regression and isolated cloud/exFAT acceptance passed |
| Main laptop (`alpha`) daemon and desktop integration | Deployed; save propagation, physical drive cycles, launch, progress/Hide and the offline launch warning accepted |
| Second laptop (`beta`, the owner's first) | Deployed (profile `beta`, persistent ZFS-encrypted hub); menu/login launch, edit propagation and the key drives accepted |
| Key drives: setup, fill, decommissioning | Live `kp-test` cycles, also through udevmon with `udisksctl` plug/unplug; with udevmon 0.9 (PLAN 13) and a stick without a serial (PLAN 14) through a private udevmon |
| SSH sessions | Read-only refusal, read-write propagation/deletion, cleanup and confined self-test passed with test data |
| Restore | Test-profile restore preservation passed (then through the kp-access bridge) |
| Relay (replaced kp-access) | Test-profile acceptance and Windows KeePass open/save/reopen on `alpha` from a development build (PLAN 25 P5); in production on `alpha` since 0.14.0. Production restore and the old kp-access owner's final END cleanup were never observed |
| Named SSH and relay services | Fake-backed tests; a relay runs as a `service start relay` unit in production on `alpha`; no live named SSH service acceptance claimed |
| Optional KeePassXC provider | Deployed; owner approved live pairing/lookup without remembering access; full provider-driven merge acceptance not verified. Own client (0.10.0, PLAN 22) tested against a fake KeePassXC only; no real pairing with it yet |
| Engine desktop notices (0.5.1) | Unit-tested; not yet seen live |
| Upgrades (`upgrade`, `post-install`, 0.10.0) | Synthetic tests and live checks with transient units; production laptops updated with it, to 0.14.0 |
| Qt dialogs (PLAN 23 G1-G1d, 0.11.0) | Offscreen tests with mutation checks; G1's owner gate passed on a real display with test data; the Qt waiting window not yet seen on a real display |
| Login entries, icon, relay autostart (PLAN 38, 39; 0.15.0) | Live `kp-test` trial on `beta` (2026-12-15): entries validated, tray start, relay started at login and its five-minute notice, removal; seen on the session bus, the tray icon not yet seen by eye |
| Documentation/API | Strict HTML, offline safety, loopback preview, responsive navigation and source packaging validated |

## Proposed improvements

Collected with the owner from 2026-11-05. An open item is not approved
for implementation until its design decisions are recorded in the
owning `design/` chapter and the owner agrees. Numbers stay stable,
since design chapters refer to them; released items keep one line.

Order of work (owner, 2026-12-01): one implementation item at a time.
21, then 22, released together; then the module reviews (REVIEW.md);
then 18; later 2, 4, 12 and the lineage marker (end of 17). New ideas
join this list as one line and wait their turn. Added 2026-12-15
(owner): 37-43.

1. **Cloud staleness warnings.** Released in 0.4.0 (`cloud_contact.py`,
   the launch dialog, `cloud_warning_hours`; Lifecycle).
2. **`kp-sync diff [OLD] [NEW]`.** List the entries and groups added,
   removed and modified between two history versions (default: the
   last two), passwords and protected fields masked, to see what a
   merge or a phone sync changed and to choose a `restore`. Reuses the
   conflict review's masking and comparison code. Medium.
3. **`kp-sync setup HOST`.** Released in 0.7.0
   (`setup_host.py`; contract in the commands table): writes the
   host-named profile, then runs the existing commands in order (units,
   first sync, key drives, completion, `doctor`), with one confirmation,
   `--dry-run`, and a resumable stop at the first failure. Live
   (2026-11-12, a temporary synthetic profile with a local rclone
   remote, no desktop entries, no drive step): profile written, real
   units installed, enabled and started, preview and sync run, stop at a
   pending decision with the `resolve` hint, reruns keeping the profile,
   `doctor`; shared unit files unchanged afterwards. A green first sync
   was not reached: see REVIEW F13.
4. **`kp-sync profile rename OLD NEW`.** Automate the `beta`/`alpha`
   renames: refuse while anything is in flight, move the units and the
   configuration, update the integrations (found by `doctor`'s
   integration check, including kp-access's `db-path`), and run the
   first sync. Rare. Medium.
5. **`kp-sync completion install`.** Released in 0.5.1
   (`completion.py`).
6. **Pendrive integrity check.** Released in 0.4.0 (history bases
   checked once per attachment; Baseline store).
7. **Pendrive setup (`kp-sync drive-setup`).** Released in 0.4.0; it
   fills an empty drive since 0.5.0.
8. **Debugging a running daemon for one request.** Released in
    0.7.0; live-tested 2026-11-12 with `kp-test` (relayed lines,
    `[rN]` tags, no lines for plain requests, fallback against a 0.6.0
    daemon). Rules in Logging, architecture chapter: a client's
    `--debug` sends `"debug": true`; the daemon writes that request's
    `DEBUG:` lines to the journal tagged `[rN]` and relays them to a
    waiting client's terminal; older daemons refuse the field and the
    client retries without it. Medium.
9. **Idle sync while offline.** Released in 0.5.1 (`idle.py`, `sync
   --idle`; "Idle sync while offline" in Lifecycle).
10. **`kp-sync drive-retire DRIVE`.** Released in 0.5.0
    (`drive_retire.py`; "Decommissioned key drives" in History). Erasing
    a drive stays a separate proposal (per filesystem and medium; revoke
    a credentials drive's rclone token).
11. **Cloud reach check and late offline warning.** Released in 0.5.0
    (`reach.py`; "Cloud reach check" in Endpoints, launch steps in
    Lifecycle).
12. **Configurable reach-check servers.** The rclone type → server
    table of the cloud reach check is hard-coded in `reach.py`
    (`FIXED_SERVERS`, `WRAPPERS`, the `s3`/`webdav`/`sftp`/`ftp` rules).
    A profile table such as `[reach.types] mega = "g.api.mega.co.nz:443"`
    would add or correct types without a release; per-endpoint
    `reach_check = "HOST:PORT"` already overrides one endpoint. A stale
    built-in host hides that cloud on every run until `doctor` flags it,
    so entries should stay few and long-standing. Small; only if a
    provider moves or a new remote type is needed.
13. **kp-sync on udevmon 0.9's interface.** Released in 0.7.0
    (`udevmon.py`, `drive_setup.py`, `drive_retire.py`,
    `udevmon_checks` in `integration.py`; rules in "How kp-sync uses
    udevmon" under Integration points and the commands table). Tests:
    a fake udevmon with real 0.9.0 output shapes (`tests/udevmon_fake.py`),
    contract tests running the installed udevmon against a private
    configuration (`tests/test_udevmon.py`; CI installs udevmon for
    them), mutation checks on the identity cross-check, the `dropin`
    filters, the trigger exit mapping, the program comparison and the
    daemon-version check. Live (2026-11-11, private `udevmon run`, a
    stick whose serial contains `:` and so is refused): `drive-setup`
    refusal with nothing written; real `trigger` exits 1, 3, 4 and 6 with
    their messages; `doctor`'s checks (programs, daemon, results, a
    program left to `PATH`); production udevmon files unchanged. Then,
    with an owner-approved production key drive and kp-test folders
    only: dry run with udevmon's diff, a real setup (one `apply`, the
    trigger's attach filled the empty drive with database and history),
    a second run with nothing to change, `doctor` all OK. Not seen live:
    a re-plug and a `drive-retire`/re-setup cycle (skipped on the
    production drive).

14. **Drives whose serial contains `:` and other characters.**
    Released in 0.7.0 (`drive_identity`,
    `raw_drive_identity` and `has_no_serial` in `drives.py`; rules in
    "Serials kp-sync cannot write as they are", architecture chapter).
    Tests: the encoding table (also against the state and configuration
    grammar, which 0.5.0 and 0.6.0 share; both releases were checked
    against an encoded identity), a raw udevmon id through `drive-sync`
    (request and pending marker), `drive-setup` matching udevmon's raw
    device and warning, `drive-retire` resolving such a device; mutation
    checks on each. Live (2026-11-11, `kp-test` through a private
    udevmon, a stick reporting serial `_VENDOR_USB-0:0`): dry run,
    setup with the warning (udevmon keeps the raw match, kp-sync the
    encoded identity), attach filling the stick, a `udisksctl` re-plug
    (down and up with the same identity), `drive-retire --keep-device`
    (marker published, record gone from `status`), re-setup (re-enrolled,
    device enabled, attached) and `doctor`, all as designed. It also
    showed REVIEW F12.

15. **First version from a lone copy (was REVIEW F13).** Released in
    0.7.0; live 2026-11-12 (a temporary profile: the question
    named the empty history folder, the copy became the first version,
    then `kp-sync setup` ran green once the cloud file was copied by
    hand, fixed by item 16); approved 2026-11-12 (rules in "Unknown
    copies", history chapter): with no
    history anywhere, identical copies become the first version only
    when every cloud history store was reached and found empty (or,
    without a cloud store, an attached drive's), after opening them
    with the password and the user's confirmation. Small to medium.

16. **Filling an empty cloud folder (was REVIEW F14).** Released in
    0.7.0; approved
    2026-11-20 with options (a) automatic fill, (b) no root folder
    created, (c) refill with a notice (rules marked "PLAN 16" in step 2
    of the sync algorithm and "Save" in the baseline store, history
    chapter; `doctor` row in the commands table). A writable rclone
    endpoint with the generated listing whose root listing succeeded
    without a database file is an install target when its history store
    was read in this run and is empty or shares the current version's
    lineage (current taken without that store and its own record); a
    missing root folder is unreachable, reported with the `rclone mkdir`
    hint, and neither the database nor publication creates it. Synthetic
    tests cover the fake's empty folder, missing folder (exits 3 and 4,
    the rcd's missing error), an unrelated store, racing creators before
    and after the install (restart, duplicate objects), a failed upload
    still absent or leaving a file, readonly and custom-probe endpoints,
    `--dry-run`, refill with its notice and `doctor`; mutation checks on
    the root test, the lineage test, the still-absent pre-write check,
    the failed-install check and the history store's root check.
    PLAN 17 closes the publication gap for stores carrying a database
    record; a refused store without one (written only by releases
    before PLAN 17) still receives this history's publication.
    Live 2026-11-20 with real rclone 1.75.2 on a local remote (a
    temporary synthetic profile in runtime storage, `--no-daemon`): a
    new empty folder received the hub's first version and history; a
    database deleted by hand was refilled with the notice, `doctor`
    warning before; a mistyped folder was refused with the `rclone
    mkdir` hint, nothing created, the first version pending (exit 3),
    `doctor` failing; after `rclone mkdir` the next sync filled it.
    The same on Google Drive (temporary `kp-tests-p16`, removed
    afterwards): a missing folder exits 3 there too and was refused,
    nothing created; after `rclone mkdir` the hub's first version was
    installed (summary `installed`), then refilled after a deletion by
    hand. Not yet seen: duplicate names on Drive and the PLAN 15 path
    through `kp-sync setup`.

17. **Database identity from the root group UUID.** Released in 0.7.0
    (0.7.1: syncs while another database's endpoint is left out);
    approved 2026-11-20 (rules in
    "Database identity" in the baseline store, history chapter). The
    history records the root group UUID of its database (nothing is
    written into the database), learned at the first commit verified
    with the password or set by the first version. Without a password:
    another database's history store is left out (not merged, no
    publication, no database, its endpoint skipped and reported), and
    two histories of one database closer than `keep_days` stop the run
    at load. With the password (every merge and each commit's
    verification, no extra opens): a copy of another database is never
    merged or overwritten; an endpoint's copy is remembered by its bytes
    (`foreign-copies.json`) and skipped with a pending decision, the hub
    stops the run. `status` and `history` show the record. Not helped:
    F12, and everything decided without the password (stale/changed/
    diverged, races). Synthetic tests (`tests/test_database_identity.py`)
    cover the record, learn-on-commit, an old store dropping it, the
    first version, a store and copies (cloud changed, unknown drive,
    hub) of another database, two histories and a pruned-old one;
    mutation checks on the merge comparison, store exclusion, split
    detection and its retention gap, the commit check, the remembered
    copy and the first-version record. pykeepass-created fixtures share
    one template root UUID; `create_database(..., another_database=True)`
    makes another database. `doctor --history` (opt-in, it contacts
    the stores) reads each store read-only and reports its record,
    another database's store and two histories of one database. Root
    group UUID kept (2026-11-21, the cloud file's revisions): one edit
    each from KeePassXC 2.6.6, 2.7.10 and the one phone app that saves
    the database. Live 2026-11-20 with kp-test's
    credentials, a private runtime and `--no-daemon`, the key drive
    kp-test's key drive (registered as the daemon would) and temporary Google
    Drive folders: a database adopted from the drive filled a new cloud
    folder (PLAN 16's drive case) and its first version recorded the
    root UUID in both stores; a cloud copy replaced by another database
    was kept, skipped with a pending decision and not reopened, then
    synced again once restored; a `remote`/`[baseline] dir` pointing at
    another database's history left that folder untouched; a twin
    history of the same database on the drive stopped the run at load;
    a hub or unknown drive copy of another database was kept and left
    pending. All temporary folders removed, kp-test's files unchanged.
    Separate, later idea: a lineage marker in `Meta/CustomData` (a write
    ID per version kp-sync builds, giving the foreign descent check a
    known base); needs the password on every write and a manual test of
    which apps keep CustomData first.

18. **Loop-device acceptance harness.** Proposed, not approved. An
    opt-in harness (like the session harness) that creates small exFAT
    and vfat images, attaches them with `udisksctl loop-setup` (allowed
    for the active session without a password) and tests on a real
    filesystem what fakes cover today: displace-then-install without
    `RENAME_EXCHANGE`, a full drive, a read-only drive, several drives.
    A loop device has no serial, so udevmon and `drive_identity` refuse
    it: the udevmon chain stays on real sticks, and the harness needs a
    test-only way to reach the drive endpoint (to be designed, without
    weakening the identity check in the product). An emulated USB stick
    (`dummy_hcd` and the mass-storage gadget, root) would cover the
    whole chain; its feasibility is unchecked. Small to medium.

19. **Stable host identity.** Approved 2026-12-01; guard first.
    Problem: a hub's record is `hub:HOST`, and `host` defaults to the
    hostname, which can change or be shared. Synthetic tests: renamed
    with unsynced edits, the hub is unknown (pending, kept); two
    machines with one name stop at load as "two histories", or, with no
    database record and no password, the second one's save replaces the
    first one's in the cloud (the first hub stays, diverged). Until
    then each profile sets `host`. In this order:
    - *Guard*: implemented, 0.8.0 (`hub-version.json`, rule in
      "Copy records", history chapter; `tests/test_host_identity.py`).
      Not the approved comparison with the runtime cache: each run saves
      the merged history there first, so that would detect it only once.
      Not detected: the first run after a reboot with a persistent hub.
      With a database record, two machines with one name can still stop
      at load as "two histories" (the message now names `host`).
    - *Identity, alias, migration*: implemented, 0.8.0 ("Hub
      identity", history chapter; `host_identity.py`). Migration adopts
      through `hub-version.json`, not the cached `hub:HOST` record: the
      cache holds other machines' records too. Code review and live
      check done (2026-12-01): update with and without unsynced edits,
      changed name, shared alias, cloned machine ID, a kill while
      saving. Not live: daemon, pendrive, KeePassXC pairing. Two
      machines with one machine ID may merge more than needed: their
      shared record pins only one version.

20. **Record the database explicitly.** Implemented, 0.8.1: `kp-sync
    history --record-database` (`record_database.py`; rule in "Database
    identity", history chapter). Opens this machine's hub, not the
    current version as first proposed: a hub that is a known version
    belongs both to the user and to the history, without a download.
    Code review and live check done (2026-12-01; not live: daemon,
    KeePassXC lookup).

21. **`kp-sync upgrade` and `post-install`.** Approved 2026-12-01;
    released in 0.10.0 (`upgrade.py`; rules in
    "Upgrading an installation", configuration/commands chapter).
    Synthetic tests with mutation checks. Live (2026-12-01, a throwaway
    uv environment with real pip and locks, a stand-in for PyPI and no
    units): refusals, upgrade, hand-over, rollback and SIGHUP while pip
    installs; then with a real daemon under a transient systemd unit:
    asked, refusing on its lease, stopped and upgraded; then with
    transient socket, path, timer and service units: upgrade,
    `post-install` alone, a failing hand-over and SIGHUP. Not live: the
    installed production units, real PyPI, pipx. Code reviewed four
    times (36 findings, fixed), then once more with 22 before 0.10.0
    (2026-12-02, 7 findings, 6 in `upgrade.py`/the release tool, fixed
    on `review-0.10.0`; those fixes not reviewed, not run live).
    Post-release fix: `upgrade` asks the daemon's status with
    `refresh`, so it rediscovers applications first and an exited one
    no longer refuses; its leases stay authoritative (D-Bus-only
    detection, the running daemon's rules).

22. **Own KeePassXC client on PyNaCl.** Approved 2026-12-01;
    released in 0.10.0
    (`keepassxc_client.py`; rules in "Own protocol client",
    interaction chapter). Replaces `keepassxc-proxy-client` 0.1.7; the
    `keepassxc` extra is PyNaCl. Tested against a fake KeePassXC server
    with real NaCl in KeePassXC's message format, with mutation checks.
    Reviewed once (2026-12-02): it required an `action` inside
    encrypted replies, which KeePassXC never sends, so every lookup
    would have failed; fixed, and the fake now follows KeePassXC's
    source (2.6.6 `BrowserAction.cpp`, 2.7.10 `BrowserMessageBuilder.cpp`:
    action only outside; `hash` in all four replies used). Not live: no
    pairing with a real KeePassXC yet.

23. **Qt GUI client.** Proposed 2026-12-02; phase order approved the
    same day, G0 and G1 next, before the module reviews. Architecture
    and toolkit chosen by the owner (a PySide6 client using the daemon
    socket and the in-process commands; KeePassXC's look); the Qt
    conflict review replaces the tkinter one. Route, decisions and
    phases G0-G6 in [GUI-PLAN.md](GUI-PLAN.md). Large.
    G0 and G1 merged 2026-12-02. G0 (unattended): the
    [GUI chapter](design/gui.md), with restart-when-idle instead of a
    `reload` request and the G3-G5 feature order; owner gate (reading
    the chapter) open. G1 (unattended): `kp_sync/gui/` (protocol,
    style, the hidden `gui-dialog` helper, the Qt review window), the
    optional `[ui].gui = "qt"` backend (`ui/qt.py`) and the `gui` extra;
    zenity stays the default, the progress dialog stays zenity (now
    also shown with `qt`). Tested offscreen (`tests/test_gui.py`: real
    helper subprocess, a real daemon server in-process), 13 safety
    mutations killed with an unmutated control. Owner gate passed
    2026-12-02 on a real display (a synthetic conflict on the test
    profile, with entry titles in the rows). G1b (default
    `[ui].gui = "auto"`, qt with PySide6) and G1d (the Qt waiting
    window) released in 0.11.0.
    G2 done on `gui-g2-groundwork` (from `main`): restart when idle,
    validated configuration writing, daemon events, `--json` outputs.
    G2 and G3 merged 2026-12-02 (0.12.0): the groundwork and
    `kp-sync gui` (pages, tray, actions, Qt rescue question). G1c
    merged (owner, 2026-12-02): the tkinter review removed. G4 merged
    2026-12-02 (0.12.0): new key drive wizard and retire dialog,
    SSH sessions page (add/remove named sessions with a login check,
    start/stop, `end-session`, `retire-session --json`), new database
    wizard (on `setup`), "set up another
    machine" steps. Live-tested on a throwaway drive with kp-test and
    private udevmon: drive wizard, Safely remove, retire, and session
    record retirement; it found the rescue's flat-lsblk bug (fixed) and
    a udevmon `apply` bug (reported to udevmon). G4's session self-test
    is implemented with an exact `doctor --self-test --json` command, a
    No-default authorization and a dialog that cannot close in flight.
    The new database wizard was run live on 2026-12-08. Closing
    the window now quits (keeping it in the tray is an option). Daemon
    page (state, start/stop/restart, turn on/off, journal); the GUI no
    longer wakes a stopped daemon through its socket. Owner
    (2026-12-03): the GUI should cover everything the CLI does, except
    the kp-access service, which is to be replaced. 0.12.0 released
    2026-12-03 (G4 rest, G6.1/G6.2, preview docs). Owner (2026-12-04):
    no interim releases; the next one when everything planned is done
    (the rest of the GUI route and PLAN 25). GUI-PLAN.md "Releases".
    G6.1 keeps optional extras during upgrades: `upgrade --check` and
    the confirmation name them, with GUI dependencies and PyNaCl
    detected from installed distributions and the configured KeePassXC
    source kept as before. G6.2 lets release testing and installation
    select `gui`; release tests discover every `tests.test_gui*`
    module, run them offscreen and report the tested extras. The window
    is documented as a preview in CHANGES, the man page, README and
    the examples; the CLI remains the reference for missing features.
    G5.4 adds `upgrade --check --json` and an on-demand Upgrade page;
    deployment is enabled only without refusals and with a valid optional
    checksum, then confirmed and run in an applying dialog.
    G5.5 adds confirmed unit install/removal without desktop entries and
    a detailed per-request daemon sync that captures only DEBUG lines.
    G5.6 adds private local KeePassXC pairing status, a result-only
    lookup test and confirmed local disconnect without exposing or
    caching the returned password.
    G5.7 adds validated Settings forms and endpoint/application/alias
    table editing while preserving comments and excluded access keys;
    daemon restart remains explicit and idle-only.
    G5.8 adds detached named-profile switching and a previewed
    join-existing-database setup that never opens KeePassXC or replaces
    profile/desktop state.
    G5.1 adds an on-demand Doctor page with opt-in history reads, an
    errors-first table and confirmed safe unit repairs only. G5.2 adds
    on-demand History with version/backup/file previews and confirmed
    Merge/Replace restore through the daemon's GUI interaction path;
    differences wait for PLAN 2. G5.3 adds scoped cleanup and
    missing-base repair previews, explicit shared-writer pause and
    No-default apply confirmations.

24. **Release tool: an idle daemon exit is not a test failure.**
    Approved and implemented 2026-12-02, not released
    (`_daemon_change` in `tools/releases.py`). `releases.py test`
    reported FAIL when an on-demand daemon exited on `idle_exit` during
    the suite (seen on `beta` with 0.10.0). Now active → inactive with
    the same start and a clean `Result` passes ("exited when idle"); a
    restart, a failed or reset unit, a daemon started meanwhile or an
    unreadable state still fails. Tested with 6 mutations killed. Not
    run live yet (the next release's `test`).
25. **Replace kp-access with the relay.** Done 2026-12-11 (merged
    to `main`; not yet released). Decided 2026-12-03 and
    2026-12-09 (kp-access deprecated and removed in the release that
    ships the relay; no kp-access code used). Design:
    [relay chapter](design/relay.md). Phases, each on its own branch:
    - P0 design text in the chapters: done (2026-12-09).
    - P1 `remote_bootstrap.py` (sending a program to
      `python3 -c 'eval(input())'`) with its tests and one real
      `ssh localhost` test (`tests/sshd_harness.py`, an isolated sshd):
      done 2026-12-09, 3 mutations killed.
    - P2 the relay program (`relay/remote.py`, Python 3.7 stdlib),
      tested locally without ssh: config errors, PROXY and byte-exact
      copy, allow-list with injected DNS, key placement, renewal,
      expiry, removal on every exit path, sweep and adoption, the
      SIGKILL cleaner, supersede and the key-directory lock, 3.7 syntax
      and attribute allow-lists. Mutation checks: skip the allow-list,
      skip forward confirmation, skip removal on EOF. Done 2026-12-10
      (`relay/remote.py`, `relay/hosts.py`, 40 tests, part of them also
      under the oldest installed Python 3; 3 mutations killed). Not
      covered: the old cleaner leaving a replaced key (inode reuse
      makes it untestable; the design accepts an early removal).
    - P3 the laptop HTTP server (`http.py`, `auth.py`, `users.py`,
      `daemon_ops.py`, `DaemonRefused`) against the relay program and
      a fake daemon socket: every response rule, approval, rate limits,
      HTTP rules, key ordering. Mutation checks: credentials over HTTP,
      body before key, credentialed approval cached, PUT credential
      check dropped, error reply mapped to 502, back-off skipped. Done
      2026-12-10 (`relay/http.py`, `auth.py`, `users.py`,
      `daemon_ops.py`; 35 tests, one through the real relay program;
      7 mutations killed). The interrupted-save completion is in
      `RelayState.complete_interrupted_save`; P4 schedules it and adds
      the start-time recovery.
    - P4 channel, service, commands, `[relays.NAME]`, `doctor`, the
      upgrade refusal; fake ssh, and one isolated-sshd end-to-end GET.
      Done 2026-12-10 (`relay/channel.py`, `service.py`, `commands.py`,
      `settings.py`, `doctor.py`; 20 tests, one over a real ssh -R
      unix-socket forward; 7 mutations killed). `upgrade` checks a held
      `relay.lock` rather than systemd units.
    - P5 live acceptance on `kp-test` and the test host, then the real
      Windows KeePass with the owner (open, save, reopen; which KeePass
      settings save). Needs the owner's approval each time.
      Part one done 2026-12-10 with `ssh localhost` as the intermediary
      and KeePass 2.62 under mono: open with a remembered key source,
      two saves merged and committed, reopen, approval/denial/cooldown,
      cut saves (window, stop, crash then start-time recovery), plain
      HTTP refusals, kill -9 cleanup on the intermediary. Fixed: `relay
      check` hung on a real ssh; the interrupted-save notice blocked.
      Open: the Windows-only parts (SMB key share, Windows certificate
      store/TLS, KeePass for Windows' save settings), the test host,
      and `service start relay` as a unit (needs an installed release).
      Owner, 2026-12-10: the Windows check is deferred to a test on
      `alpha` from a development build (no release); P6 and P7 go ahead
      on the branch, which is merged and released only after it passes.
      Windows run 1 (2026-12-10, KeePass 2.61.1, development build on
      `alpha`): open passed (TLS, intermediary, SMB key share) but only
      through the approval dialog; the save failed: credentials in the
      URL are ignored by .NET (401 unanswered), and the dialog's
      credentials were stale ones KeePass remembered for that URL.
      Fixed: `challenge_basic_auth` on by default, 401s logged,
      `key_wait` 180, BEGIN waits for the previous relay's cleanup;
      Windows setup notes in README and the migration steps. Run 2
      (2026-12-11, `5bf1556`): open with the dialog's credentials (no
      approval), save committed, reopen, restart right after a stop and
      key file removal passed. KeePass reads the file twice per open, so
      without credentials it opens only with `reapprove_window`
      (documented; owner chose that over a built-in short reuse). The
      cleanup-pending refusal is logged as INFO. Cut save not run on
      Windows (covered by part one). P5 done.
    - P6 remove the kp-access glue. Done 2026-12-10 on the branch:
      `access_op.py`, the `access-op` command and the `access-owner`
      resource removed; `[access_owners]` ignored with a warning;
      `doctor` reports it and a kp-access `file-op-cmd` running kp-sync;
      `upgrade`/`post-install` refuse while a `kp-sync-access-owner-*`
      unit runs; migration notes in `examples/README.md`; the relay's
      daemon requests checked against the bridge's recorded fields;
      `relay users --relay NAME`.
    - P7 rename the access core's code names only; the persisted and
      wire names stay. Done 2026-12-10 on the branch: those names in
      `access_names.py`, pinned by a test; wording and the status/GUI
      label say "relay"; debug-line forwarding renamed ("forward"); the
      modules keep their names (relay chapter, "Decisions"). Checked on
      `kp-test` (2026-12-10, `ssh localhost`): a GET and a save adding
      an entry, committed to every copy, then END cleanup and the
      lifecycle's retirement published.
26. **Databases without a key file, or with a new one.** Done
    2026-12-08 (`key_file = false`, `setup --no-key-file`,
    `kp_sync/keyfile.py`, wizards' key file field; password-only rerun
    of the cloud sync suite). Approved 2026-12-07: both, a created key file at a path the user chooses
    (interaction chapter, "Credentials"; GUI chapter). Owner (live
    check): the New database wizard cannot continue
    without a key file. Allow a password-only database (the profile
    then needs an explicit "no key file" instead of today's default
    path) and/or offer to create a key file. Decisions first: the
    profile syntax and the engine/verify/session paths that pass a key
    file; where a created key file may be written (today kp-sync never
    writes a key file to permanent storage) and its format (KeePassXC's
    XML v2). Medium.
27. **A tray icon of its own.** Done 2026-12-07
    (`gui/style.py` `sync_icon`; GUI chapter). Owner (live check): the
    tray icon is mistaken for KeePassXC's (seen with an older
    KeePassXC). Derive it from KeePassXC's installed icon at run time,
    as now, and paint two arrows pointing inwards over it for
    synchronization (no icon files bundled, so no licence question);
    the status colours still apply. Small.
28. **Create the new database in the window.** Done 2026-12-08
    (`gui/commands.py` `create_database_here`, `NewPasswordDialog`;
    GUI chapter, interaction chapter "Credentials"). Owner: a button in
    the New database window that creates the database with a password
    the user types, besides KeePassXC. Owner chose KDBX 4 through
    pykeepass, checked by `keepassxc-cli`, over `keepassxc-cli`'s own
    KDBX 3.1 with AES key derivation. Small.
29. **`upgrade --check --json` from a checkout.** Done 2026-12-11
    (the environment refusal is the report's first). Proposed 2026-12-08
    (live check): it exits 1 with "runs from a checkout" and no JSON;
    report that as a refusal in the usual report. Small.
30. **Restore wording.** Done 2026-12-11 (results carry `restored`;
    copies written over are `rewritten`). Proposed 2026-12-08 (live
    check): the restore
    preview prints the current version ("would restore: CURRENT"), not
    the chosen one, and the result lists the rewritten copies as
    "unchanged" (their state before the run). Name the chosen version
    and what each copy became. Small.
31. **Relay management in the window.** Done 2026-12-11 (Relays page,
    `gui/relay_setup.py`, `relay cert --import`). Proposed 2026-12-10
    (owner):
    relays, their users, certificates, check, start/stop in the window
    (today CLI only). Medium. Owner, 2026-12-11: the page also adds,
    edits and removes `[relays.NAME]`; certificates are created or
    imported from an existing pair (new `relay cert --import CERT KEY`
    in the CLI too, checking that they match); a user's password is
    typed twice or generated and shown once. After 29 and 30.
32. **Retire a machine or a cloud copy.** Done 2026-12-12 ("Retired
    machines and cloud copies" in the history chapter; `retire-copy`,
    `retire_copy.py`; Machines/Copies **Retire...**; owner: the name,
    and a returning machine is recorded again without enrolment).
    Not yet seen live. Proposed 2026-12-10 (owner):
    remove a machine's hub or a copy from history, from the CLI and the
    window (today only sessions and drives retire). Changes shared
    history and unknown-copy checks: design first. Large.
33. **Resizable panes.** Done 2026-12-11 (`Page.pane()`; positions
    remembered in `gui.ini`). Proposed 2026-12-10 (owner): every page with
    more than one pane gets a splitter, as History has. Small.
34. **Edit SSH sessions in the window.** Done 2026-12-11
    (`session_setup.edit_session`; **Unconfined** in the window).
    Proposed 2026-12-10 (owner):
    add, edit and remove `[ssh_sessions.NAME]` (today start/stop only).
    With 35. Medium.
35. **Settings records as forms.** Done 2026-12-11 (`gui/forms.py`,
    `RecordForm`). Proposed 2026-12-10 (owner): the
    endpoint, application and alias dialogs show fields and choices per
    type instead of JSON text. Medium.
36. **A Help menu.** Done 2026-12-11 (`gui/about.py`; Documentation,
    About kp-sync, About Qt). Proposed 2026-12-11 (owner): the window gets a
    Help menu with at least an About entry; owner asked for 33-36
    together. Small.
37. **Say when a sync waits for the owner.** Done 2026-12-15
    (`Controller._answer_wait`; interaction chapter, "Notifications and
    progress"). From alpha's first relay save (owner, 2026-12-15): the
    laptop's sync waited minutes on a password window nobody saw. A
    daemon sync's question still open after a minute is notified once
    (a normal notification, logged INFO in the daemon's journal), and
    `status` and the `sync` events report `waiting`, shown by the tray as
    a decision waiting and listed by the activity page. It applies to
    every daemon question, not only relay syncs: a question answered
    within the minute notifies nothing. Small.
38. **A desktop entry for the window, with kp-sync's own icon.** Done
    2026-12-15 (`kp_sync.desktop_entries`, `gui/icons/kp-sync.svg`,
    `gui --tray`, `service install|uninstall gui`, the Profile menu's
    tick boxes, `doctor`'s `gui:entry`, `post-install` refresh).
    Proposed 2026-12-15 (owner), reopening G6.1's "stays manual"
    (2026-12-07). Today `examples/kp-sync-gui.desktop` is copied by hand,
    uses KeePassXC's icon and needs a profile edited into `Exec`. Wanted:
    a proper entry and icon (an SVG shipped in the package, installed to
    `~/.local/share/icons/hicolor/`; the tray's badge may reuse it)
    installed by a command and from the window. Needs design first,
    mainly which profile it opens:
    - one entry per profile (`kp-sync-gui-PROFILE.desktop`, named
      "KeePass sync (PROFILE)"), written by e.g. `kp-sync --profile P
      service install gui` and a window menu item; with one profile, as
      on each laptop today, that is the obvious default;
    - or a default-profile setting (e.g. `~/.config/kp-sync/
      default-profile`, also used by commands without `--profile`), and
      one entry that opens it, its Profile menu switching to others;
    - optionally an autostart entry so the tray starts with the desktop
      session (G6.1's other half), and removal of all of it.
    Startup profile (owner approved the proposal, 2026-12-15): no global
    default.
    Each profile's window has **Start with the desktop session**; ticking
    it writes that profile's entry in the user's own
    `~/.config/autostart/`, so the choice is per user and per profile
    (none ticked: nothing starts; several: one tray each, or one tray
    with a profile switcher, decided in the design).
    Never `--desktop`'s KeePassXC entries; the shared templates stay as
    they are. Medium. Design written 2026-12-15 (GUI chapter, "Desktop
    entries and icon": own SVG icon, per-profile menu and autostart
    entries, `gui --tray`, `service install gui [--autostart]`, Profile
    menu checkboxes, one tray per ticked profile). Owner approved the design
    2026-12-15.
39. **Start a relay at login when its profile says so.** Done
    2026-12-15 (`kp_sync.desktop_entries`, `relay autostart`,
    `service install|uninstall relays`, `doctor`'s `relay:autostart`, the
    form's checkbox, `channel.UNREACHABLE_NOTICE`). Approved
    2026-12-15 (owner): an option, off by default. Design written
    2026-12-15 (relay chapter, "Starting at login"): an XDG autostart
    entry per profile running `relay autostart`, kept in step with the
    profile by the Relays page, `service install relays` and `doctor`;
    a one-time notification when a relay cannot connect for 5 minutes.
    Owner approved the design 2026-12-15. A relay is a
    transient unit, so after a logout or reboot Windows cannot open the
    database until someone runs `service start relay NAME` (alpha,
    2026-12-14). New `autostart = false` in `[relays.NAME]` (a checkbox
    in the Relays page's form): only a relay with `autostart = true` is
    started when the user's desktop session starts, and stopped at
    logout as today; the others are never started by it. Design first:
    the login hook (a systemd user unit tied to the graphical session,
    or an autostart entry, shared with PLAN 38's), and what happens when
    ssh cannot reach the intermediary or needs an unlocked key at that
    moment (retry, then a notification as in PLAN 37). Small.
40. **Show who the relay refused.** Done 2026-12-15 (the runtime
    record `relay/refusals-NAME.json`, the Relays page's Recently refused
    list and **Allow this address...**). Approved 2026-12-15 (owner).
    alpha's first Windows open failed with "the underlying connection
    was closed"; only the journal said `refused ADDRESS (not in
    allowed_hosts)`.
41. **Say when history is from a newer kp-sync.** Done 2026-12-15
    (`state.NewerHistoryError` and the runtime marker
    `newer-history.json`, which a sync stopped by a newer shared history
    leaves for `status`, the window, the tray and the rescue check; the
    rescue offer stays, with the reason, since such a release cannot
    tell whether the hub is synced).
    Approved 2026-12-15 (owner). A release
    meeting a state schema it cannot read (0.13.0 and schema 4, the
    kp-test incident of 2026-12-12) showed empty lists and asked for a
    rescue drive. It should say "the history was written by a newer
    kp-sync: upgrade this machine" in `status`, the window and the
    journal, and not offer a rescue for that reason. Only future
    releases can say it, so the sooner the better. Small.
42. **Say why the cloud is missing.** Done 2026-12-15 (`status`'s
    `notes`, the CLI's Note lines and the window's Note field).
    Approved 2026-12-15 (owner). On a machine whose
    rclone configuration comes from the key drive, `status` with the
    drive unplugged shows no copies and "no known version" (alpha,
    2026-12-14), which looks like lost history. It should say the cloud
    credentials are unavailable until the drive is plugged in. Small.
43. **Test that every command is in `kp-sync(1)`.** Done 2026-12-15
    (`tests/test_man_pages.py`: commands in kp-sync(1); every
    `[table]`, endpoint and relay setting defined in bold in
    kp-sync-config(5)). Approved 2026-12-15 (owner). The
    0.14.0 documentation pass found `retire-copy` missing from the man
    page; a test comparing the CLI's commands (and relay settings, as
    in the configuration page) with the man pages would catch it.
    Small.

## Deferred and supervised work

- Old-script retirement on `alpha`: compare feature parity, then obtain
  approval before changing or removing `keepassdb_ops.sh` or
  `kp-ssh-access.sh`.
- The nonreproducible Windows dialog remains deferred by the owner.
- Provider-driven merge acceptance, production restore and final
  production owner END cleanup are not proven by a successful lookup or
  cached status.
- Deployment, further production-history changes and live endpoint
  checks require fresh authorization.
- A possible unread `gdbus monitor` stderr-pipe saturation was noted but
  never reproduced; it is not an established defect.

## Rules for every phase

- **Read first:** start at the design index and read applicable chapters.
- **Branch and commits:** use a dedicated branch for implementation work.
  Keep commits focused; merge, tag and push only when authorized.
- **Environment:** use Python from `~/.venvs/tools`; Python >=3.11 is
  supported. Do not install dependencies into the shared environment
  without approval. Black/pycodestyle were approved there; new optional
  documentation/build tooling belongs in an isolated runtime environment.
- **Tests:** use synthetic databases, fake endpoints/keyrings/UI and
  mocked service adapters. Isolate `XDG_RUNTIME_DIR` and notifications.
  Dedicated live acceptance must stay within the test-profile boundaries
  in contributor instructions; production needs fresh approval.
- **Mutation checks:** demonstrate focused regressions detect changes
  that break affected safety invariants. Restore mutations; never mutate
  live production behavior to test a safeguard.
- **Storage and commands:** follow the design's private-runtime storage
  rules and explicit exceptions; commands are argv arrays, secrets never
  enter argv/environment/logs, and diagnostics use INFO:/ERROR: prefixes.
- **Outside this repository:** ask before changing user configuration,
  launchers, hooks, SSH files, installed units or production data.
  Existing dedicated test authorization does not extend to production.
- **Design changes:** agree substantive decisions before implementation,
  record each in its owning chapter, and keep dependent contracts aligned.
- **Completion:** run targeted checks, required full acceptance and review;
  report remaining limitations and update current status without appending
  a historical narrative. Detailed past evidence belongs in Git history.

## Validation commands

From the repository root, with temporary fixtures in runtime storage:

```sh
TMPDIR="$XDG_RUNTIME_DIR" ~/.venvs/tools/bin/python tools/run_tests.py
~/.venvs/tools/bin/python -m black --check src tests examples tools docs
~/.venvs/tools/bin/python -m pycodestyle --config=.pycodestyle src tests examples tools docs
```

Use the smallest relevant test module during implementation. Documentation
changes use `tests.test_documentation` when applicable; strict builds use
`python tools/docs.py build` with an interpreter containing Sphinx.
