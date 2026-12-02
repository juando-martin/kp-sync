# GUI plan (PLAN 23)

A step-by-step plan for a Qt GUI client, written so that each phase can
be done in a session of its own with as few questions as possible. It
follows `PLAN.md`'s "Rules for every phase" and the project's
`CLAUDE.md`; where they differ, they win. Status lives in `PLAN.md`
item 23; this file holds the route and the decisions already made.
Update it as phases finish: delete what is done, keep what is left.

## Decided (owner, 2026-12-02)

- **Toolkit:** Qt through PySide6 (LGPL), as the optional `gui` extra.
  The CLI, the daemon and the engine never import Qt.
- **Architecture:** the GUI is one more client. Commands the daemon
  serves (`sync`, `status`, `resolve`, `run`, drive events, leases) go
  over the control socket as the CLI sends them; commands that run in
  the calling process today (`setup`, `drive-setup`, `drive-retire`,
  `session`, `service`, `doctor`, `history`, `restore`, `cleanup`,
  `repair-history`, `upgrade`, `forget`, `keepassxc-disconnect`) are
  called the same way, under the same locks. The daemon gains only
  what a client needs (events), never GUI logic; configuration
  changes take effect by restarting an idle daemon (decided in G0).
- **Look:** like KeePassXC: Fusion style with a light/dark palette
  following KeePassXC's own setting, its layout (category list on the
  left, a page per category, toolbar, form dialogs), its icons.
- **Conflict review:** the tkinter window is to be replaced by a Qt
  one, and the zenity/kdialog questions by Qt dialogs, for one look.
- **Scope:** everything the CLI does, plus wizards for a new database,
  a new key drive and SSH sessions (feature list below).
- **Order (owner, 2026-12-02):** this plan's phases as written, G0 and
  G1 before the module reviews in REVIEW.md (they touch neither the
  daemon nor the engine); the reviews follow. `tomlkit` is approved as
  a `gui` extra dependency. G1 may be built on G0's branch while G0 is
  unmerged. Icons from the installed KeePassXC at run time.

## Decided in G0 (2026-12-02, unattended; owner gate pending)

Recorded with reasons in [design/gui.md](design/gui.md):
- **No `reload` request:** after a validated configuration write the
  GUI restarts an idle daemon (`service restart daemon`) on request,
  or leaves the change for its next start. G2 item 4 is therefore
  that rule, not a protocol change.
- **Feature order:** G3 daily use (tray, status, copies, machines,
  pending decisions, activity, password cache, drives list, Qt
  progress and rescue prompt); G4 wizards (profile and database, key
  drives, SSH sessions, another machine); G5 the rest. The table is in
  the chapter's "Pages, wizards and what they call".

## Rules for these phases

1. One phase at a time, on its own branch from `main` (`gui-gN-…`),
   or from the previous phase's branch while that one is unmerged.
   Never merge, push or tag; the owner merges.
2. Read first: `DESIGN.md`, the interaction chapter (user interaction,
   credentials), the lifecycle chapter (daemon, leases), the commands
   chapter, `design/development.md` (testing), and the code the phase
   touches. From G0 on, the GUI chapter.
3. Safety rules that a GUI must keep (from `CLAUDE.md` and the design):
   - No password crosses the daemon socket. The GUI asks for it and
     writes the kernel keyring itself, as the terminal client does.
     Never in argv, the environment, logs or Qt settings files.
   - Protected values are hidden by default; showing one is an explicit
     action per window, reset when the window closes.
   - Every decision keeps its safe answer: closing a window, a timeout
     or a crash of the GUI means defer, overwrite nothing.
   - No action bypasses a safety rule: no deleting pending decisions or
     recovery files, no resetting history, no forced upgrade, no
     skipping unknown-copy checks. Where the CLI refuses, the GUI shows
     the reasons and what to do.
   - Pages never contact real endpoints by themselves (`doctor`,
     `history`, cloud refresh): only on a button press.
   - State stays where it is today (runtime directory, configured
     stores). The GUI's own settings (window size, last page) may go
     under `$XDG_CONFIG_HOME/kp-sync/gui.ini`; nothing secret there.
4. Tests: `unittest`, Qt with `QT_QPA_PLATFORM=offscreen` (set by the
   test module, never a real display), driven with `QTest`; real
   collaborators (a real daemon server in a thread, as
   `tests/test_upgrade.py` does), not signature-less mocks. Qt tests
   skip when PySide6 is missing, like the other optional tests. Each
   safety behavior gets a test that fails without it, checked by a
   mutation run with an unmutated control (copy under runtime storage,
   `stdin=DEVNULL`, a timeout per mutation).
5. Before each commit: Black, pycodestyle, the full suite
   (`tools/run_tests.py`; keep its output in a file if anything
   fails), the forbidden-terms scan. Keep the GUI chapter, `PLAN.md`
   item 23 and this file current.
6. Live checks only with the developer's test profile and temporary
   synthetic profiles (local notes name them), never a production
   profile, unit or desktop entry. No window on the real desktop in an
   unattended session: render pages offscreen and save screenshots
   (`QWidget.grab()`) as PNG under the runtime directory for the owner.
7. Nothing is installed without the owner (see Prerequisites). Missing
   tools: say which, skip what depends on them, go on with the rest.
8. An unattended session ends with a report (Git-ignored, at most
   about 80 lines): what was done, each choice made under "Open
   decisions" below, what was tested and how, what was not, the final
   commit of each branch. When a decision is not listed and cannot
   wait, choose the smallest safe behavior and report it.

## Prerequisites (owner)

- PySide6 for development: `PySide6-Essentials` in the development
  environment (done on the development machine, 6.12.1), or the
  distribution's `python3-pyside6.qtwidgets` and friends (then the
  environment must see system site-packages). G0 and G2 need neither.
- `tomlkit` (comment-preserving TOML writing) for the `gui` extra:
  approved; installed on the development machine (0.13.2).
- Plan order: approved. Still the owner's: each "Owner gate".

## Phases

### G0. Design chapter (done, merged)

`design/gui.md` written and indexed. Owner gate: the owner reads the
chapter.

### G1. Qt dialogs and conflict review (done, merged)

Built as the chapter's "Dialog helper protocol" and "Conflict review
window" say; `[ui].gui = "qt"` is optional, zenity the default.
Owner gate passed 2026-12-02: the owner ran the review on a real
display with a synthetic conflict on the test profile (password,
review, defer and apply; titled rows), everything fine. Left for later
phases: KeePassXC 2.7 installs only its application icon on disk, so
action icons fall back to the theme's or Qt's own. Rows name entries
by title, short ID and group path (merge labels, owner 2026-12-02).

G1b and G1d (released in 0.11.0): the default `[ui].gui` is `auto`,
`qt` when PySide6 is installed and zenity otherwise, the Tk review
staying only as the fallback without PySide6; the waiting window is
the helper's Qt `progress` window with `qt`. G1c (owner decision): remove `_TkReviewMixin`
once the Qt review has been used for real; without PySide6 the review
then defers (the TTY review and `resolve` remain).

### G2. Groundwork for the main window (no Qt)

Each item is small, separately useful, and its own commit:
1. Done on branch `gui-g2-groundwork` ("JSON output" in the commands
   chapter; cleanup and repair-history already printed JSON):
   `--json` output for the in-process commands the GUI will show
   (`status --json` exists; add `history`, `doctor`,
   `cleanup`/`repair-history` previews, `drive-setup`/`drive-retire`
   previews; sessions are listed by `status`). Stable keys, documented
   in the commands chapter; no secrets.
2. Done on branch `gui-g2-groundwork` ("Events" in the lifecycle
   chapter; an added request, not a new version, since the protocol
   has no minor version and an old daemon refuses it clearly). Planned
   as: daemon events, a `subscribe` request on the control socket (new
   protocol minor version, the 1 MiB line limit kept) streaming sync
   start/progress/result, lease changes and pending-decision changes;
   events carry no database content. The client side is a reusable
   generator in `daemon/client.py`.
3. Done on branch `gui-g2-groundwork`: configuration writing,
   `config_edit.py` using `tomlkit` (only in the
   `gui` extra; imported lazily), preserving comments; every write
   validated by loading the result with `load_config` before an atomic
   replace; a refusal leaves the file unchanged.
4. Done on branch `gui-g2-groundwork` (first, being the smallest):
   `daemon_restart.py`, the restart-when-idle rule of the chapter's
   "Configuration changes and the running daemon"; the daemon's
   `status` gains `syncing`. No `reload` request.

### G3. Main window and tray

`kp-sync gui`: tray icon with state (synced, syncing, unsynced hub,
decision waiting, offline, error) and menu (Sync now, Open KeePassXC
through `kp-sync run`, Safely remove drive, Open window, Quit GUI).
Pages: Status; Copies (every physical copy, its version, last seen,
classification); Machines (hubs from the shared history); Pending
decisions (resolve, using G1's dialogs); Activity (events from G2).
(The Qt progress window came early, in G1d.) Desktop entry `kp-sync-gui.desktop`, installed only on request
(never by tests for the test profile; see the local notes on
`--desktop`).

Progress (branch `gui-g3-main-window`, from G2's): `kp-sync gui` with
one instance per profile, the window (category list, toolbar,
`gui.ini`), the Qt-free snapshot model, the Status, Copies, Machines,
Drives (Safely remove = daemon `eject`, confirmed), Pending decisions
(Resolve now), Password (cached or not, Forget) and Activity pages
(daemon events), Sync now, Open KeePassXC, the tray icon with its
state and menu, the Qt shutdown rescue question (zenity as its
fallback), and the menu entry template `examples/kp-sync-gui.desktop`
(copied by hand; nothing installs it). Left: the owner's look on a
real display (owner gate).

### G4. Wizards

- New profile and database: profile values, hub, key file, cloud
  remote; database creation by KeePassXC (open it and wait for the
  file; decided in G0: no password handling of ours);
  first sync; `history --record-database`. Built on `setup`.
- New key drive: insert, pick from the plugged-in drives, role, show
  the udevmon drop-in that will be written, run `drive-setup`, first
  sync. Retire as preview → confirm.
- SSH sessions: hosts and targets, start/stop, live status and expiry;
  the ssh login itself through an askpass helper or a terminal, never
  a password field of ours.

### G5. Administration and recovery

History graph and restore browser (needs PLAN 2's diff), doctor with
safe local fixes, services, journal viewer, maintenance previews,
upgrade with live refusal reasons, credentials (cache, KeePassXC
pairing), sessions and kp-access leases, settings forms, profile
switching, the "set up another machine" helper.

### G6. Packaging and release

`gui` extra (`PySide6-Essentials`, `tomlkit`), console entry unchanged
(`kp-sync gui`), man pages, README, examples, the release tool's
`test` and `install` covering the extra, `upgrade` keeping it when
installed.

## Open decisions (defaults for unattended work)

| Decision | Default until the owner decides |
|---|---|
| Icons | Decided: run time from the installed KeePassXC, falling back to Qt's standard icons; bundling only after a per-file licence check |
| Review payload with secret values to the helper | On its stdin pipe, as passwords come back on stdout today |
| `[ui].gui` default | Done in G1b: `auto` (qt with PySide6, else zenity) |
| Event stream framing | Done: same JSON lines, `type: "event"`, on a separate connection |
| GUI settings file | `$XDG_CONFIG_HOME/kp-sync/gui.ini`, non-secret only |
| Translations | English only; strings wrapped for Qt Linguist |
