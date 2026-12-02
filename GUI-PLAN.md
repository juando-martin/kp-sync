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
- **Conflict review:** the Qt window replaced the tkinter one (G1c);
  the zenity/kdialog questions stay for those backends.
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
`qt` when PySide6 is installed and zenity otherwise; the waiting
window is the helper's Qt `progress` window with `qt`. G1c (owner,
2026-12-02, on branch `gui-g1c-drop-tk`): the tkinter review is gone;
zenity, kdialog and custom commands review in the Qt window, and
without PySide6 the review defers (the TTY review and `resolve`
remain).

### G2. Groundwork for the main window (done, merged)

`daemon_restart.py` (restart when idle; `status` has `syncing`),
`config_edit.py` (validated, comment-preserving writes), the daemon's
`subscribe` events, `--json` for `history`, `doctor` and the drive
previews. Details in the GUI, lifecycle and commands chapters.

### G3. Main window and tray (done, merged)

`kp-sync gui`: one window per profile; Status, Copies, Machines,
Drives (Safely remove = `eject`, confirmed), Pending decisions
(Resolve now), Password (Forget) and Activity pages; tray with state
and menu; Sync now, Open KeePassXC; the Qt shutdown rescue question;
`examples/kp-sync-gui.desktop` (copied by hand). Merged by the owner
2026-12-02. Details in the GUI chapter's "Process model".

### Releases (owner, 2026-12-03)

Three releases, each from a clean `main`:

- **0.12.0:** what is on `main` now, the rest of G4, G6.1 and G6.2,
  documentation for the window as a preview. Its route is below.
- **0.13.0:** G5 items 1-5 (doctor, history and restore, maintenance,
  upgrade, units and debug).
- **0.14.0:** G5 items 6-8 (credentials, settings, profiles), then the
  rest of G6; the window is no longer a preview.

### Route to 0.12.0

Work in this order, one branch each (`rel12-...`), merged into local
`main` with the owner's approval, never pushed. Run the checks of
"Rules for these phases" before each commit.

1. **Session self-test** (G4 item 1 below).
2. **Upgrade keeps the extras** (G6 item 1 below). `upgrade --check`
   (and the `upgrade` confirmation) names the extras it will install.
3. **Release tool and the `gui` extra** (G6 item 2 below). Also: the
   CI `qt` job runs every `tests.test_gui*` module (G6 item 6).
4. **Preview documentation.** CHANGES (Unreleased) opens its GUI
   items with one line: the window is a preview, the CLI stays the
   reference for what it does not do yet; the man page's `gui`
   section says the same and lists the pages that exist; README gets
   a short "Graphical window (preview)" paragraph with
   `pip install 'kp-sync[gui]'` and the menu entry template;
   `examples/README.md`'s "Setting up another machine" mentions the
   extra as optional. `python tools/docs.py build` must stay clean.
5. **Live session with the owner** (G4 item 2 below). Prepare a
   checklist file (Git-ignored, in the runtime directory) with each
   step and the command to verify it; run it only with the owner at
   the display; record the results in the local notes. Fix what it
   finds on a branch, then repeat only the failed steps.
6. **Release candidate (owner gates).** With the owner's go:
   `python tools/releases.py release 0.12.0 "GUI preview, rescue fix"
   --full-tests` on clean `main` (it bumps, writes the CHANGES
   section, commits and tags), then `python tools/releases.py test
   v0.12.0 --report FILE` and, with `--extra gui`, a second report.
   Stop there and report. Pushing `main` and the tag (which publishes
   to PyPI), installing on either laptop (`kp-sync upgrade` or
   `releases.py install`) and the second laptop's steps are each the
   owner's call, asked for separately. Upgrade udevmon before kp-sync
   where it is due.

Not in 0.12.0: anything from G5, the desktop entry decision (G6.3),
the accessibility pass (G6.5).

### How to build what is left

Read "Rules for these phases" above and the GUI chapter first. The
code already has a pattern for every kind of work below; follow it.

- **Layout.** `gui/commands.py` (no Qt) runs kp-sync's own CLI as a
  subprocess: `commands.run(config, *arguments)` builds `python -m
  kp_sync [--profile P] ...`, stdin `DEVNULL`, `--` before positional
  values, JSON parsed from stdout only; `Outcome` and `CommandError`.
  Other Qt-free logic gets its own module (as `gui/session_setup.py`).
  Qt dialogs and wizards live in `gui/wizards.py`, pages in
  `gui/app.py`. A page takes a provider object (`Wizards` in
  `wizards.py`, one method per action) so tests pass a fake.
- **Threads.** Anything that runs a command, reads files or contacts
  something runs in a `Task` (`wizards.py`), one at a time per kind;
  the window thread only shows results. A question that must sit
  between two steps (as **Restart now**) splits the work into two
  Tasks.
- **Daemon.** Never connect to the control socket unless
  `model.daemon_running(run_directory)` (its lock): with socket
  activation a connection starts it. Starting it is only ever a button
  (Daemon page) or an action that needs it (Sync now, Open KeePassXC).
- **Configuration.** Write with `config_edit.edit_config` (validated,
  comments kept, refused as a whole), then `daemon_after_change` /
  `restart_daemon` from `session_setup.py`: **Restart now** for an idle
  daemon (Later the default), never a forced restart. Read the profile
  afresh (`Wizards.current_config()`), not the config the window
  started with.
- **Dialogs.** Confirmations default to No. A dialog applying a change
  sets `applying = True` (its Close is disabled and `reject` ignored)
  and is kept in its page's `dialogs` list; `MainWindow.all_dialogs`
  must list every page's dialogs, so closing the window or Quit brings
  a busy one forward instead of killing it (extend `all_dialogs` when a
  new page opens dialogs). Close, Escape, timeout or crash = defer.
- **Passwords.** The window never asks for the database password
  except through the existing credential path (G1 helper, keyring).
  None in argv, environment, logs, `gui.ini` or JSON shown on screen.
- **Endpoints.** Anything that contacts the cloud, drives, ssh or PyPI
  runs only on a button press, never on the 10-second refresh.
- **Tests.** `tests/test_gui_*.py`; Qt cases derive from
  `tests.test_gui.QtCase` (offscreen) and skip without PySide6;
  Qt-free logic is tested without Qt. Each safety behavior gets a test
  that fails without it, shown by a mutation run (copy the tree under
  runtime storage, apply one replacement, run the named test modules
  with a timeout and `stdin=DEVNULL`, expect a failure, not a timeout;
  an unmutated control must pass). Add new test modules to the `qt`
  job in `.github/workflows/ci.yml`.
- **Each change also updates:** the GUI chapter (and any other chapter
  owning a new CLI contract), the man page, CHANGES (Unreleased), this
  file (delete what is done), PLAN item 23, and `docs/internals.rst`
  for a new module.
- **Live checks:** only the test profile and temporary synthetic
  profiles (local notes). `service install daemon` for any profile
  rewrites the shared unit templates: hash them before, compare after.
  A window on the real desktop only with the owner present.

### G4. Wizards: what is left

Done and merged: new database, new key drive and retire, the SSH
sessions page (add/remove, check login, start/stop, end, old records),
"Set up another machine", the Daemon page, closing that quits.

1. **Session self-test** (SSH sessions page): a **Self-test...**
   button runs `doctor --self-test --json` (it authorizes a
   five-minute key in `~/.ssh/authorized_keys` for a confined
   localhost SFTP round trip and removes it). Ask first (No default,
   say what it writes), run in a Task, show the checks as a list
   (name, level, message; the self-test check first). The dialog is
   `applying` while it runs. Tests: a fake runner returning the JSON;
   argv exactly `doctor --self-test --json`; no run when refused.
2. **Live verification with the owner** (none can be done unattended):
   the new database wizard with KeePassXC on the display; the Daemon
   page on the test profile with its socket unit enabled (Start, Stop,
   Turn off/on, and that the open window no longer starts a stopped
   daemon: watch `systemctl --user is-active` for a minute); closing
   versus keeping in the tray on a real desktop; **Check login**
   against a real host.

### G5. Administration and recovery

Owner (2026-12-03): the window covers everything the CLI does, except
the kp-access service and its owners (`service ... access-owner`,
`access-op`, `[access]`, `[access_owners]`, kp-access leases), which
are to be replaced. `session TARGET` (ad hoc, may need typing) stays in
the terminal. Work items, in this order; each is one branch.

1. **Doctor page.** **Check** runs `doctor --json`; a **Also read the
   history stores** box adds `--history` (contacts the cloud and
   drives; off by default). Table: check, level, message; errors first.
   Fixes: a per-check button only where the fix is a local kp-sync
   command the user could run (`service install daemon` for missing or
   stale units, `completion install`, `drive-setup` for the udevmon
   check), each confirmed with the exact command shown. Write the
   check-to-fix table into the GUI chapter first; checks are named in
   `integration.doctor` (`host`, `integrations`, `pending-state`,
   `rclone`, `udevmon`, `key-file`, `keyring-possession`,
   `socket-protocol`, `encrypted-hub`, `encrypted-swap`,
   `autostart-entry`, `desktop-override`, `keepassxc-reload`). Checks
   with no safe fix show their message only.
2. **History and restore.** A History page with **Read history**
   (`history --json`; contacts stores): versions (time, host, short
   hash, parents; a simple lane drawing of the DAG, newest on top) and
   the runtime backups. Selecting a version or a backup offers
   **Preview** (`restore --version SHA --dry-run`, or `--backup NAME`)
   and **Restore...** with Merge (default) or Replace (a second
   confirmation, No default, saying that current content not in the old
   version is dropped). Restore goes through the daemon as the CLI does;
   run it with `--ui gui` (the subprocess has no terminal) so a
   password or merge question appears through the G1 helper, and check
   that closing that question defers. **Restore from a
   file...** uses `--file PATH` with a file chooser. Differences
   between versions need PLAN item 2 (`kp-sync diff --json`, masked):
   ask the owner to schedule PLAN 2 before this item, or ship the page
   without a diff column and add it when PLAN 2 lands.
3. **Maintenance.** `cleanup` and `repair-history` previews first need
   `--json` (CLI change: the preview's items, store, sizes, and why
   each is obsolete or missing; document in the commands chapter).
   The page shows the preview per scope (each store, `--runtime`);
   **Apply** needs a ticked, unticked-by-default box "Other machines'
   kp-sync is paused" when the preview says shared writers matter
   (`--confirm-writers-paused`), then a No-default confirmation.
4. **Upgrade.** `upgrade --check` needs `--json` (current version,
   newest, the refusal reasons; CLI change). The page shows them;
   **Upgrade...** is enabled only with no refusals, asks (No default;
   this is a production deployment: units refreshed, daemon
   restarted), runs `upgrade --yes`, then offers to restart the window
   (the running process still has the old code). Never `--sha256`
   guessing; an optional field takes one from the user.
5. **Services and debug.** The Daemon page gains **Install units** /
   **Remove units** (`service install|uninstall daemon`, without
   `--desktop`; the desktop entries are a separate, explained box
   because they replace KeePassXC's entries). **Sync now with
   details** sends the daemon `sync` with `"debug": true` and shows
   the DEBUG lines it streams back (as `kp-sync --debug sync` prints
   them) in a closable window.
6. **Credentials.** The Password page adds KeePassXC pairing: state
   (paired or not, from the pairing metadata under
   `$XDG_STATE_HOME/kp-sync/`, never a secret), **Test lookup** (needs
   a CLI or in-process entry point that pairs if needed and reports
   only whether a matching entry was found and whether it opens this
   database; design it in the interaction chapter first; it must
   never display or cache the password itself), **Disconnect**
   (`keepassxc-disconnect`, confirmed). Shown only with
   `[credentials.keepassxc]` configured.
7. **Settings.** One form per configuration section with scalar keys
   (`ui`, `credentials.cache_timeout`, `daemon`, `sync`, `launch`,
   `verify`, `merge`, `backups`, `baseline`, `drives`, `sessions`),
   field types and allowed values from `config.py`'s tables, unknown
   keys left as they are, written as in "Configuration". Tables of
   tables (`endpoints`, `apps`, `[drives.aliases]`) get add/edit/remove
   dialogs after the scalar forms. Never `[access]` or
   `[access_owners]`. The key file is a path chooser; nothing secret
   is stored in a profile.
8. **Profiles.** A **Profile** menu lists `~/.config/kp-sync/*.toml`;
   choosing one starts `python -m kp_sync --profile NAME gui` detached
   (new session, stdio `DEVNULL`); its own instance lock handles a
   second start. **Join an existing database...**: a wizard for this
   machine with a database that already exists elsewhere (`setup HOST
   --remote ... --dry-run`, then `--yes`; no KeePassXC step), next to
   the new database wizard. Renaming waits for PLAN item 4.
9. **Large-deletion confirmation listing entries:** waits for an owner
   decision (it needs an engine field); not started without one.

### G6. Packaging and release

1. **Upgrade keeps the extras.** `upgrade._install_args` installs
   `[keepassxc]` only when configured. Make it add every extra whose
   distributions are installed now (`gui` when `PySide6-Essentials` or
   `PySide6` and `tomlkit` are; `keepassxc` as now or when PyNaCl is),
   so a release that raises a GUI minimum installs it; never add one
   that is not installed. Tests on `_install_args` and `_planned`.
2. **Release tool.** `tools/releases.py test` and `install` gain
   `--extra gui` (install `.[gui]`; `test` then runs the GUI test
   modules offscreen); the report says which extras were tested.
3. **Desktop entry.** Today `examples/kp-sync-gui.desktop` is copied
   by hand. Owner decision: whether `setup` or `service install daemon
   --desktop` installs it (and an autostart for the tray). Default:
   stays manual.
4. **Documentation.** The man page's GUI section complete for every
   page; README (what the window does, `pip install 'kp-sync[gui]'`);
   `examples/README.md` ("Setting up another machine" mentions the
   extra); `docs/` builds clean (`tools/docs.py build`).
5. **Accessibility pass:** every control has an accessible name;
   keyboard-only use of each page and wizard (tab order, default
   buttons); a test walks each page's focus chain.
6. **CI:** the `qt` job runs every `tests.test_gui*` module.
7. Then the release (owner): `tools/releases.py release X.Y.Z`, push
   only when asked.

## Open decisions (defaults for unattended work)

| Decision | Default until the owner decides |
|---|---|
| Icons | Decided: run time from the installed KeePassXC, falling back to Qt's standard icons; bundling only after a per-file licence check |
| Review payload with secret values to the helper | On its stdin pipe, as passwords come back on stdout today |
| `[ui].gui` default | Done in G1b: `auto` (qt with PySide6, else zenity) |
| Event stream framing | Done: same JSON lines, `type: "event"`, on a separate connection |
| GUI settings file | `$XDG_CONFIG_HOME/kp-sync/gui.ini`, non-secret only |
| Translations | English only; strings wrapped for Qt Linguist |
| Doctor fixes (G5.1) | Only local kp-sync commands, each confirmed with the command shown |
| PLAN 2 before History (G5.2) | Owner to schedule; else the page ships without a diff |
| KeePassXC test lookup entry point (G5.6) | Designed in the interaction chapter first |
| Desktop entry and tray autostart (G6.3) | Manual copy, no autostart |
| Large-deletion listing (G5.9) | Not started without a decision |
