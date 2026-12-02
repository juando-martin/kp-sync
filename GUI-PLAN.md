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
  what a client needs (events, reload), never GUI logic.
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

### G0. Design chapter (documents only)

Write `design/gui.md` and add it to `DESIGN.md`'s chapter index, task
reading guide and safety references; link it from the interaction
chapter's user-interaction section. Content: the decisions above, the
process model (below), the review protocol (G1), the event stream and
reload (G2), page and wizard list with what each calls, the safety
rules above, testing. Add PLAN 23's status. Owner gate: the owner reads
the chapter before G1 merges.

Process model to write down:
- `kp-sync gui` starts the main window and tray icon in the user's
  session (one instance per profile, a lock in the runtime directory;
  a second start raises the first).
- `kp-sync gui-dialog` (hidden) is a short helper the daemon runs for
  one question, like zenity today: one JSON request on stdin, one JSON
  answer on stdout, exit. The daemon never imports Qt.

### G1. Qt dialogs and conflict review (replaces tkinter)

Smallest useful step; no daemon change.
1. `src/kp_sync/gui/` package: `style.py` (Fusion, palette, KeePassXC
   icons), `dialog.py` (the helper), `review.py` (the review widget).
2. The helper implements today's custom-command protocol (`confirm`,
   `choose`, `password`, `file_path`) plus `warn` and `review`.
   `review` receives the conflicts list the engine builds today (`id`,
   `label`, `base`, `hub`, `other`, `secret`, …; see `merge.py`) and
   answers `{id: "hub"|"other"|"base"}` or `null` (defer).
3. Review window, parity first: one row per conflicting field, grouped
   by entry/group label; base / hub / other side by side; a choice per
   field (radio buttons, keyboard usable), "apply" and "defer"; values
   of `secret` rows shown as dots until a "show protected values"
   toggle; a choice for all rows of one side; closing, Escape or the
   timeout defers. Default choice "hub", as the Tk window has.
4. New `[ui].gui = "qt"` backend (`ui/factory.py`, `config.py`):
   `QtUI` runs `kp-sync gui-dialog` through `_run_dialog` (secrets on
   stdin/stdout pipes only; the request is never logged). If PySide6 is
   missing, `UIUnavailable` with "install the gui extra"; then the
   usual safe deferral.
5. The progress dialog stays zenity in G1 (`ui/progress.py`); a Qt one
   comes with the tray in G3.
6. Tests: protocol round trips through the real helper subprocess
   (offscreen); review widget: masking by default, toggle, per-field
   and per-side choices, defer on close/Escape/timeout, invalid input
   rejected; `QtUI` against the helper; the daemon's `gui` path with
   `[ui].gui = "qt"` (a real daemon server, the helper stubbed by a
   test command speaking the protocol). Mutations: unmasked default,
   close-means-apply, timeout ignored, a choice outside hub/other/base.
7. Docs: the GUI chapter, the user-interaction section, `kp-sync.1`
   / `kp-sync-config.5` (`[ui].gui = "qt"`), CHANGES "Unreleased".
Owner gate: the owner tries the review once with test data (a
synthetic conflict on the test profile) before G1b.

G1b (after the gate): `qt` becomes the default `[ui].gui` when PySide6
is importable, zenity otherwise; the Tk review stays only as the
fallback without PySide6. G1c (owner decision): remove `_TkReviewMixin`
once the Qt review has been used for real; without PySide6 the review
then defers (the TTY review and `resolve` remain).

### G2. Groundwork for the main window (no Qt)

Each item is small, separately useful, and its own commit:
1. `--json` output for the in-process commands the GUI will show
   (`status --json` exists; add `history`, `doctor`,
   `cleanup`/`repair-history` previews, `drive-setup`/`drive-retire`
   previews; sessions are listed by `status`). Stable keys, documented
   in the commands chapter; no secrets.
2. Daemon events: a `subscribe` request on the control socket (new
   protocol minor version, the 1 MiB line limit kept) streaming sync
   start/progress/result, lease changes and pending-decision changes;
   events carry no database content. The client side is a reusable
   generator in `daemon/client.py`.
3. Configuration writing: `config_edit.py` using `tomlkit` (only in the
   `gui` extra; imported lazily), preserving comments; every write
   validated by loading the result with `load_config` before an atomic
   replace; a refusal leaves the file unchanged.
4. A `reload` request so a running daemon takes a changed
   configuration (or a documented rule that the GUI restarts it with
   `service restart` when idle, if reload proves unsafe: decide in G0).

### G3. Main window and tray

`kp-sync gui`: tray icon with state (synced, syncing, unsynced hub,
decision waiting, offline, error) and menu (Sync now, Open KeePassXC
through `kp-sync run`, Safely remove drive, Open window, Quit GUI).
Pages: Status; Copies (every physical copy, its version, last seen,
classification); Machines (hubs from the shared history); Pending
decisions (resolve, using G1's dialogs); Activity (events from G2).
A Qt progress window replaces the zenity one when the GUI backend is
`qt`. Desktop entry `kp-sync-gui.desktop`, installed only on request
(never by tests for the test profile; see the local notes on
`--desktop`).

### G4. Wizards

- New profile and database: profile values, hub, key file, cloud
  remote; database creation by KeePassXC (open it and wait for the
  file, or `keepassxc-cli` with the password on stdin: decide in G0);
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
| `[ui].gui` default | `zenity` until G1b |
| Database creation in G4 | Open KeePassXC; no password handling of ours |
| Event stream framing | Same JSON lines, `type: "event"`, on a separate connection |
| GUI settings file | `$XDG_CONFIG_HOME/kp-sync/gui.ini`, non-secret only |
| Translations | English only; strings wrapped for Qt Linguist |

## Feature list (for G0 to order)

Tray icon; status; copies; machines; history graph; activity timeline;
restore browser; large-deletion confirmation listing entries; unknown
and foreign copies explained; hub rescue prompt; drives (list, check,
retire, safe-to-unplug); SSH sessions (list, end, revoke, self-test,
retire); kp-access leases and uploads; password cache; KeePassXC
pairing and test lookup; cloud reachability; doctor; services; journal
viewer with per-request debug; maintenance; upgrade; profiles; settings;
"set up another machine"; translations; keyboard and screen reader use.
