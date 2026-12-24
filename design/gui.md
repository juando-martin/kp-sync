# Qt GUI client

The graphical client is another way to use kp-sync, never a second
implementation of it. This chapter owns its process model, the dialog
helper protocol, how it changes configuration, its page and wizard list
and the safety rules it keeps. The route and phase status are in
`GUI-PLAN.md` and `PLAN.md` item 23; the rules it relies on stay in
their owning chapters ([user interaction](interaction.md#user-interaction),
[credentials](interaction.md#credentials),
[daemon and leases](lifecycle.md#daemon-and-leases),
[commands](configuration-cli.md#commands)).

## Decisions

- **Toolkit:** Qt through PySide6 (LGPL), as the optional `gui` extra
  (`PySide6-Essentials`, `tomlkit`). The CLI, the daemon and the engine
  never import Qt; only `kp_sync/gui/` does, and only in its own
  processes.
- **One more client.** Requests the daemon serves (`sync`, `status`,
  `resolve`, `run`, drive events, leases) go over the control socket as
  the CLI sends them. Commands that run in the calling process today
  (`setup`, `drive-setup`, `drive-retire`, `session`, `service`,
  `doctor`, `history`, `restore`, `cleanup`, `repair-history`,
  `upgrade`, `forget`, `keepassxc-disconnect`) are called the same way,
  under the same locks, with the same refusals. The daemon gains only
  what any client could use (an event stream), never GUI logic.
- **Look:** like KeePassXC: Fusion style, a light or dark palette
  following KeePassXC's own theme setting when it can be read (else the
  desktop's), a category list on the left with one page per category,
  a toolbar, form dialogs. Icons come from the installed KeePassXC at
  run time (its `icons/application/scalable/actions/*.svg` under the
  data directories), with Qt's standard icons as the fallback; no icon
  file is copied into the repository.
- **One look for questions:** with `[ui].gui = "qt"`, the daemon's
  questions and the conflict review are Qt windows shown by the dialog
  helper. The default `auto` (G1b) is `qt` when PySide6 is installed
  (found without importing Qt, at each question) and zenity otherwise
  (also when Qt then cannot start, see "Qt that cannot start" below);
  an explicit backend is kept. The other backends review in the same
  Qt window (G1c, owner 2026-12-02: the tkinter window is removed);
  without PySide6 the review defers, and `kp-sync resolve` in a
  terminal reviews there.
- **English only**, with strings wrapped for Qt Linguist (`tr()`), so a
  translation needs no code change.

## Process model

- `kp-sync gui` (G3) starts the main window and tray icon in the user's
  session: one instance per profile, held by `gui.lock` in the
  profile's runtime directory; a second start connects to the first's
  private local socket `gui.sock` beside it, which shows the window,
  and exits. Its settings (window size, last page, the positions of
  the dividers between a page's panes, whether to keep running in the
  tray; per profile) go to
  `$XDG_CONFIG_HOME/kp-sync/gui.ini`, never anything secret. Its menu
  and autostart entries are below ("Desktop entries and icon").
- Pages read `gui/model.py`'s snapshot, in a thread, one reading at a
  time: the running daemon's `status` answer, or the cached status
  `kp-sync status` reads without a daemon. A daemon runs when it holds
  `daemon.lock` (read from the kernel's lock table) and has not left
  `daemon.stopping`; only then does the GUI connect. The socket alone proves nothing: with socket activation
  systemd holds `control.sock`, and connecting would start the daemon,
  so polling it would keep a stopped daemon running. A reading
  that fails is shown as the problem, never a crash. It is read again
  every ten seconds, on **Refresh** and after each daemon event;
  nothing in it contacts an endpoint.
- A thread follows the daemon's events (`Client.subscribe`, only while
  the lock shows a daemon, for the same reason; tried again every five seconds while none runs, and
  after a stream ends or breaks). The Activity page lists their changes
  (sync started, waiting for an answer, finished or failed, leases
  started and ended, decision count), kept in memory only and bounded. The tray icon shows
  `gui/model.py`'s `tray_state`: a question waiting (a sync's window
  unanswered for a minute, PLAN 37, shown as decision waiting), syncing,
  failed (or an unreadable status), decision waiting, unsynchronized hub, cloud unreachable at
  the last run, synchronized, in that order. The icon (tray and
  window) is KeePassXC's installed one, Qt's drive icon without it,
  with a round badge in its lower right holding two arrows that point
  inwards, coloured by that state (PLAN 27): kp-sync is never shown as
  KeePassXC itself. Until the first status reading it is grey with
  the tooltip "reading the status". It is painted at run time; no icon
  file is bundled. Closing the window ends
  the GUI (its dialogs close with it), unless **Keep running in the
  tray when the window is closed** is on (Status page and tray menu,
  off by default) and the tray shows the icon: then it only hides, and
  **Quit** ends the GUI. While a dialog applies a change, closing and
  **Quit** bring that dialog forward instead, so its result is seen.
- **Sync now** (toolbar, tray menu) and **Resolve now** (Pending
  decisions page, enabled only with decisions) send `sync` and
  `resolve` as the commands do (which may start the daemon), waited
  for in a thread, one at a time: a second press while one runs does
  nothing. They ask for `ui = "gui"`, so the daemon asks its questions
  in its own dialogs (the helper or zenity) and caches a typed password
  itself; nothing secret passes through the GUI process, and it never
  answers questions over the socket (it has no terminal). The result
  or error goes to the Activity page and the status bar.
- **Open KeePassXC** (toolbar, tray) sends `run` with `interactive`
  (an open window is raised), as `kp-sync run` from a desktop does.
  **Safely remove** on the Drives page (an attached, selected drive)
  and **Safely remove drive** in the tray (only with exactly one drive
  attached; otherwise it opens the Drives page) send `eject` with the
  drive's ID after a confirmation whose default is **No**; the daemon's
  refusals (a pending decision, an unreached copy) are reported and
  nothing is unmounted.
- The Password page shows whether the profile's password is cached
  (`CredentialProvider.is_cached`: a keyring search, the key is never
  read) and **Forget cached passwords** runs `forget_all` in the GUI
  process, as `kp-sync forget` does.
- `kp-sync gui-dialog` (hidden from help) is a short helper the daemon,
  or an in-process command, runs for **one** question, as it runs zenity
  today: one JSON request on stdin, one JSON answer on stdout, exit. It
  is started as `[sys.executable, "-P", "-m", "kp_sync",
  "gui-dialog"]` (`-P`: nothing is imported from the current directory), so it
  is the same installation as its caller, and it reads no profile,
  configuration, keyring or socket. The daemon process never imports
  Qt; a crash of the helper is a failed dialog, never a failed daemon.
- The waiting window (`ui/progress.py`) keeps its rules (after two
  seconds, closed during questions and at the end, **Hide** closes only
  the window, never waited on) and is shown with the `qt` backend
  (owner, 2026-12-02: switching to `qt` must not remove the waiting
  feedback). With `qt` and PySide6 it is the helper's `progress`
  window (G1d): a busy bar, the same text, **Hide** not the default
  button, no timeout of its own. The daemon sends its own PID as
  `parent`; the window closes when its parent process is no longer
  that one, so a killed daemon leaves no window, however early it died.
  Without PySide6 it is zenity's window, as with `zenity`.
- The shutdown rescue question (`daemon/rescue.py`) is the helper's
  `confirm` window under the same rule (G3): **Yes** the default, as in
  zenity's, and the remaining `rescue_wait` as its timeout. If the
  helper fails (no PySide6, no display for Qt), zenity asks instead
  within what is left of the budget, so the offer is never lost to a
  Qt problem; closing or the timeout means no rescue, as before.

## Dialog helper protocol

The helper speaks the custom-command protocol of
[user interaction](interaction.md#user-interaction), so `QtUI` is the
custom-command backend with a fixed command plus three operations:

| `operation` | Request fields | Answer |
|---|---|---|
| `confirm` | `prompt`, `default` | `true`, `false` or `null` |
| `choose` | `prompt`, `options` | one of `options` exactly, or `null` |
| `password` | `prompt` | string or `null` |
| `file_path` | `prompt` | string or `null` |
| `warn` | `prompt` | `null` after the user closes it |
| `review` | `conflicts` | `{id: "hub"\|"other"\|"base"}` or `null` |
| `progress` | `prompt`, `parent` | `null` when hidden; normally ended by its starter |

Every request may carry `timeout` (seconds); the helper closes its
window and answers `null` when it expires, and the caller kills it a
few seconds later if it has not answered. Exit status 0 carries the
answer; 1 means cancel; 2 is an invalid request; anything else (3 when
PySide6 cannot be imported, or a crash such as Qt failing to open the
display) is an error the caller turns into `UIUnavailable`, which the
engine turns into a deferral.

- **Secrets only through pipes.** The request (prompts quote database
  content; `review` carries protected values) goes on stdin, a password
  comes back on stdout; neither is logged nor put in argv or the
  environment. The caller logs only the helper's argv.
- **`review`** receives the conflicts list the merge builds (`merge.py`:
  `id`, `label`, `base`, `hub`, `other`, `secret`, and `where` and
  `field` (the entry or group and its field, see the interaction
  chapter's labels); other fields are ignored). Its answer names every conflict exactly once with
  `hub`, `other` or `base`; anything else (a missing or unknown ID,
  another value, not an object) is rejected by `QtUI` as
  `UIUnavailable`, so a broken helper defers instead of choosing.
  `merge.py` keeps its own check as the last line.
- **Safe answer.** Closing the window, Escape, the timeout, a crash, a
  kill or unreadable output all end in `null` or `UIUnavailable`: the
  decision is deferred and nothing is overwritten, as for every
  backend.
- **Without PySide6** (`importlib.util.find_spec` in the caller) `QtUI`
  raises `UIUnavailable("... install the gui extra ...")` at each
  question, never at construction, so configuration loading and syncs
  that ask nothing are unaffected.

- **Qt that cannot start.** PySide6 can be installed where Qt aborts at
  the first window, as from Qt 6.5 without the system library
  libxcb-cursor0. When the helper ends with status 3 or a crash signal,
  or cannot be run, nothing was asked: with `auto` the question goes to
  zenity, else kdialog, if installed, as do the later ones of the same
  run. An explicit `qt` is kept and the question defers, and so does the
  conflict review, which has no other window. SIGHUP, SIGINT, SIGKILL
  and SIGTERM mean that someone ended the helper, as at logout: the
  decision defers. The waiting window is looked at each second for its
  first ten and replaced with zenity's, with `qt` too. The log line
  names the likely cause: the display, or a library. From the helper's
  stderr only the library's name is quoted. `doctor` runs the helper
  with `--check` (`gui:qt`; only with PySide6 and a display), which
  starts Qt without a request or a window, with `QT_DEBUG_PLUGINS=1` so
  that Qt names the missing library. `kp-sync gui` runs that check when
  Qt reports its fatal error (`gui/start.py`, a message handler installed
  only while the application starts), shows the cause with zenity,
  kdialog or a notification unless stderr is a terminal, and ends with
  status 1 instead of aborting; so it does when PySide6 cannot be loaded.

## Conflict review window

KeePassXC's look (it replaced the former tkinter window, G1c):

- One row per conflicting field, grouped under its entry or group
  (`where`; a conflict with only a `label` is split at its first `: `),
  named by `field`, with base, hub and other side by
  side and one radio-button group per row (`Hub`, `Other`, `Base`).
  The default choice is `hub`.
- Buttons to choose one side for every row, **Apply** and **Defer**.
  Everything is reachable by keyboard (Tab, arrows, Space); Apply is not
  the default button, so Enter never applies by accident.
- Values of `secret` rows show as dots until **Show protected values**
  is checked; the toggle is per window, starts off and is forgotten
  when the window closes. Values are shown as plain text (no rich text
  or links interpreted).
- Closing the window, Escape and the timeout defer (`null`); only Apply
  answers with the choices.

## Configuration changes and the running daemon

Decided in G0: **restart when idle, no `reload` request.**

The controller builds its working state from the configuration in its
constructor: lease store and access TTL, triggers (debounce, poll,
idle exit), the hub watch on `config.hub`, the session manager,
credential watchers, rclone transports and drive reconciliation. A
reload would have to rebuild each of them consistently while syncs,
leases and questions may be live, which is a new and hard-to-test
lifecycle path. A restart already exists and is exercised: named leases
survive in `leases.json`, application leases are rediscovered, and
connection-bound leases end with their clients by design.

So the GUI writes a validated configuration with
`config_edit.edit_config` (G2, done): the form's change is made on a
`tomlkit` document, so comments and layout survive; the result is
checked by `load_config` in memory (`contents`), as the profile it is,
so with that profile's own defaults (the hub's path); the file must
be a regular file (a symbolic link is refused, not replaced) that has
not changed since it was read (same bytes, same inode); then it is
replaced with `paths.atomic_write`, keeping its mode. Any refusal,
including an exception from the form's change, leaves the file as it
was. Then it calls `daemon_restart.restart_when_idle` (G2, done), which does:

1. If the profile's daemon is not running, nothing more: it reads the
   new file at its next start.
2. If it is running and idle (none of the use refusals `upgrade` and
   `post-install` check in `upgrade.use_refusals`: no drive, session or
   access lease, no live session, no running application; and no
   pending decision, and no sync running: the daemon's `status` answer
   and its `sync` events carry `syncing`, true while a sync is queued,
   holds or waits for the sync slot), it runs `kp-sync service restart daemon`'s restart (the GUI
   asks first with **Restart now**). `restart_refusals` gives the
   reasons alone, for a page that shows them. The stop is the daemon's graceful one (a bounded final
   sync); waiting for a running sync keeps an open question from being
   cut short by that bound.
3. Otherwise it returns the reasons; the GUI says why not now and that
   the change applies once the daemon restarts or exits on `idle_exit`.
   It never forces a restart and never starts a stopped daemon (its
   lock is checked; no socket connection could activate one).

## Daemon page

Shows whether the daemon runs (its lock), its service's state and
whether its socket unit is enabled, and the latest 300 messages of the
daemon and its sync service (`journalctl --user`, read while the page
shows and on **Refresh**; kp-sync never logs a password). Its buttons
run the CLI's own commands: **Start**, **Stop** and **Restart** are
`service start|stop|restart daemon` (Stop leaves the triggers on, so
something may start it again soon); **Turn off** is `service disable
daemon --now` (socket, hub watch and timer disabled, then stopped;
kp-sync commands, drive hooks and launchers still start it when they
need it) and **Turn on** is `service enable daemon --now`. Stop,
Restart and Turn off ask first, listing what is in use
(`restart_refusals`), No the default. A daemon started by hand (lock
held, service inactive) is shown as such, without Stop. Profiles read
with `--config` have no units: the page says so and offers nothing.
The access service is left out (to be replaced).
**Install units** runs `service install daemon` without `--desktop`;
**Remove units** runs `service uninstall daemon` and also leaves
desktop entries, configuration and data alone. Both show what will
happen and default to No. **Sync now with details** is available only
while the daemon holds its lock: it sends one `sync` with the
per-request `debug` field, captures only that request's DEBUG lines and
shows them with the result in a dialog that cannot close in flight.
An older daemon that does not understand `debug` refuses the request;
the user restarts it rather than silently running a non-detailed sync.

## Doctor page

**Check** runs `doctor --json` in a `Task`; **Also read the history
stores** adds `--history`. The table is read only, sorted by `error`,
`warning`, then `ok`, and is never refreshed on the ten-second cached
snapshot timer because doctor can contact configured stores and system
services.

Only a check whose exact safe local fix is known gets a **Fix...**
button. Its dialog shows the complete argv as plain text, defaults to
No, and cannot close while the command runs. The result is shown and the
check is read again.

| Doctor check | Local fix shown | Other cases |
|---|---|---|
| `unit:*`, except `unit-enabled:*` | `service install daemon` | A unit can also be repaired by the terminal; no desktop entries are added |
| `unit-enabled:*` | `service enable daemon` | The fix enables configured triggers without starting them |
| `udevmon:*` | none | `drive-setup` needs an owner-selected mounted drive and name, so use the Drives page |
| `boundvault*` | none | As for `udevmon:*`; sealing also needs the drive plugged in |
| all other checks | none | Keys, pairing, encryption, pending state and overrides need their own investigation or owner choice |

`completion install` is another safe local command, but no current
doctor check identifies a missing completion file, so no Doctor-page
button is offered for it.

## History page

**Read history** is the only control that runs `history --json`:
opening or refreshing the window never contacts history stores. The
page shows retained versions newest first with a simple lane marker,
short hashes and full-hash tooltips, plus runtime backups; the
versions, the backups and the restore controls share the page through a
splitter the user can drag, the versions taking most of it. PLAN 2
(`kp-sync diff`) is not part of this page, so no difference column is
shown.

Selecting a version, backup or **Restore from a file...** enables
**Preview** and **Restore...**. Preview runs the matching
`restore --dry-run` and shows nothing secret. Restore asks once with No
as the default; Replace asks a second No-default question that says
content absent from the selected database is dropped. Applying is a
single daemon-routed command with `--ui gui`, so passwords and merge
questions use the existing helper and closing one defers. The applying
dialog cannot close until the command result is shown, and its exit
status says what happened (0 finished, 3 waiting for a decision, 4 not
every copy reached, anything else failed); the command has no time
limit, since it may wait on a question. A preview shown is always the
current choice's: changing the selection or the mode clears it, and a
preview finishing after such a change is dropped.

## Maintenance page

**Preview cleanup** runs `cleanup --json` for every attached baseline
store and the runtime cache. Its table shows candidates, bytes,
blockers and errors per scope. A scope can be applied only when it has
candidates and no blocker or scoped error; a shared store additionally
requires an unticked-by-default checkbox confirming other kp-sync
writers are paused. Runtime cleanup has no shared-writer requirement.
Rows are keyed by store identity; Apply passes the report's `endpoint`
(the configured name) to `cleanup --store`.

**Preview repair** runs `repair-history --json`; Apply is enabled only
for a nonempty, unblocked report after its own shared-writer
confirmation is ticked (cleanup's does not count). Both Apply actions ask once more with No as the default, show the
exact result in an applying dialog that cannot close, and read a fresh
preview afterwards. The commands themselves still recheck history and
recovery state before every deletion. A report with errors or blockers
is shown as not finished. A command that fails before its report (exit
1 without JSON) shows its own message.

## Upgrade page

The page contacts PyPI and the local daemon/use state only on **Check**,
through `upgrade --check --json`. It shows the installed and newest
versions, extras that will be kept, and every refusal. **Upgrade...**
is enabled only when `can_upgrade` is true, there are no refusals and
an optional checksum is either empty or 64 hexadecimal digits.

Upgrade asks a No-default confirmation that names this as a production
deployment. It runs `upgrade --yes VERSION` for exactly the version
confirmed (and the user-provided checksum, when any), with no time limit
(killed halfway it could not restart the units it stopped), in an
applying dialog that cannot close. A successful result offers
**Restart window**, which replaces the current Python process with the
same profile and the newly installed code, unless another dialog is
still applying a change; a failed result does not.
No checksum is invented or fetched from a second source.

The other commands that change something (drive setup and retirement,
retiring a copy or session, ending a session, cleanup, history repair,
setting up a new or existing database) have no time limit either:
killed halfway they would leave the change unfinished, or be reported
as failed after taking effect. Previews and reads keep theirs.

## Credentials

The Password page shows two independent local states: whether the
manual password is cached (the keyring is searched but never read), and
whether `[credentials.keepassxc]` has valid private pairing metadata.
**Test lookup** runs only on a button press. It may pair or lookup
through KeePassXC, but never starts KeePassXC, asks it to unlock, logs,
caches, displays or returns the password. It reports only match and
local-hub-open booleans. **Disconnect** shows its effect and asks with
No as the default, then runs `keepassxc-disconnect`; KeePassXC's remote
authorization is still revoked inside KeePassXC. A pairing counts also
in its pre-PLAN 19 host-named directory while the current directory does
not exist (only then do a lookup and Disconnect move it into place), and
Disconnect is offered for any pairing, whether or not lookup is
configured.

## Settings

The Settings page edits only the current profile file through
`config_edit.edit_config`: comments, unknown keys and file mode survive;
symbolic links and files changed during the edit are refused. Scalar
forms cover UI, credentials cache, daemon, sync, launch, verification,
merge, backups, baseline, drives and sessions, plus the key-file path.
Types and allowed ranges are from `config.py` and the final document is
validated before replacement.

Endpoint, application and drive-alias tables have Add, Edit and Remove
flows. Their record is a form (PLAN 35, `gui/forms.py`): one field per
key, the default or an example shown in grey, true/false and choices
as lists whose first item ("Default (...)") leaves the key out, and
commands written as shell words (`rclone lsjson '{remote}'`) and
stored as argument lists. An endpoint shows only its type's fields
(file, rclone, command); changing the type drops the old type's keys.
Keys the form has no field for are kept as they are. A field whose text
is not a value of its kind (a number, true or false, a closed quote) is
refused with its name before anything is written; everything else,
required keys included, is the profile validation's to refuse. The
window names the record (Add/Edit endpoint, application, drive alias),
labels the key field for what it takes (the application name, or the
drive identity `SERIAL:FS_UUID` of an alias) and says what the record
is. A change edits
that one record in place in the file as it is when saved, found by what
it was when its window opened (the endpoint's table, the application's
or alias's name and content), never by its row: a record that changed
or went meanwhile is refused, never another one changed or an edit made
elsewhere overwritten, and other records keep their comments. The tables show the file: they are read again after a
save, on the GUI thread, and a failed Remove leaves the row shown. `[access]`,
`[relays]`, `[ssh_sessions]`, an ignored `[access_owners]` and other excluded sections are never rendered or
rewritten here (the Relays page edits `[relays]` and `[access] db_path`;
the SSH sessions page, `[ssh_sessions]`). Writes contact no endpoint. Each completed change uses the
same idle-daemon rule: Restart now is offered with Later as the default,
and a busy or stopped daemon reads it at its next start.

## Desktop entries and icon (PLAN 38)

Replaces G6.1's manual copy of `examples/kp-sync-gui.desktop` (which
used KeePassXC's icon and needed the profile edited into `Exec`).

- **Icon**: kp-sync's own SVG, shipped in the package
  (`kp_sync/gui/icons/kp-sync.svg`: a padlock inside two circling
  arrows, original artwork, GPL like the rest) and installed as
  `~/.local/share/icons/hicolor/scalable/apps/kp-sync.svg` with the
  first entry (removed with the last; a `kp-sync.svg` there that is not
  ours is left alone). The window and the tray paint their state badge
  on it; KeePassXC's icon, then Qt's drive icon, only if it cannot be
  read.
- **Entries are per user and per profile**, never global: there is no
  default-profile setting. A menu entry
  `~/.local/share/applications/kp-sync-gui-PROFILE.desktop` (default
  profile: `kp-sync-gui.desktop`) named "KeePass sync (PROFILE)" ("KeePass
  sync" for the default profile), `Icon=kp-sync`, `Exec` the resolved
  executable with `--profile P` (or `--config PATH`) `gui`; and,
  optionally, an autostart entry `~/.config/autostart/
  kp-sync-gui-PROFILE.desktop` whose `Exec` adds `--tray`. With
  `--config PATH` the entries carry the file's absolute path and are
  named with the tag of that configuration's units (its name and a
  hash of its resolved path) instead of `PROFILE`, so a profile or another file of that name never
  shares them; an entry marked for another configuration is left
  alone and reported as such. Several
  profiles ticked start one tray each, as each profile already has its
  own window instance; no shared switcher.
- **`kp-sync gui --tray`** starts in the tray without showing the window
  (a second start still shows the running one). It waits up to 15 s
  for the desktop's tray, which may start after the autostart entries;
  without one it shows the window, as a hidden window could not be
  reached.
- **Written by** `kp-sync service install gui [--autostart]` and removed
  by `service uninstall gui [--autostart-only]`, and from the window:
  the Profile menu's checkable **Show in the applications menu** and
  **Start with the desktop session** (each writes or removes only its
  own entry). Files are written atomically (private to the user), only
  kp-sync's own names, never over a file that is not one of them (a
  `X-kp-sync-Profile` key marks ours). `post-install` refreshes the
  `Exec` of entries that exist, as it does the units; `doctor` reports
  `gui:entry` when an entry's executable is missing. `--desktop`'s
  KeePassXC entries and the shared unit templates are untouched; tests
  write only under a temporary `HOME`.
- PLAN 39's relay autostart entry (relay chapter, "Starting at login")
  is a separate file, so the tray and the relays are chosen apart.

## Profiles

The **Profile** menu reads `~/.config/kp-sync/*.toml` only when opened.
`config.toml` is the **Default profile** entry (started without
`--profile`), never a profile named "config". This window's profile is
checked; a window started with `--config PATH` checks none. Selecting
one starts this
same Python installation as `python -m kp_sync --profile NAME gui`
detached with stdio closed; no shell is used. The per-profile GUI lock and private socket decide whether
an already-running window is shown or a new one starts.
Below the profiles, **New profile with a new database...** and **New
profile for an existing database...** open the Machines page's **New
database** and **Join existing database** windows: a profile is always
created with its database, never empty.

**Join existing database...** is next to **New database...** on Machines.
It requires a profile name, an existing `rclone REMOTE:PATH`, key file
(or **No key file**),
drive/history folders and a RAM or persistent hub choice. The preview
lists the cloud folder first and refuses a missing or empty one (nothing
to join), then shows `setup HOST --dry-run`; Set up applies exactly the
previewed answers with `--yes` (a preview finishing after a field
changed enables nothing), with no time limit since the first sync may
ask. `--no-desktop` keeps KeePassXC desktop entries outside this
wizard. It never opens KeePassXC, creates or moves a database, and
never replaces an existing profile: for one, it names the terminal
`kp-sync setup` command that finishes a setup that stopped partway. The
window cannot close while setup runs.

## Help menu and panes

The **Help** menu, last in the menu bar (PLAN 36), has
**Documentation** (F1), which opens the package's documentation link in
the web browser only when chosen, **About kp-sync** (version, summary,
copyright, license, Python and Qt versions and the project's links, as
plain selectable text) and **About Qt**. The text comes from the
metadata of the distribution `kp_sync` was imported from, never from
another installed release. Run from a source checkout (`src/` layout
with `.git`), it comes from its `pyproject.toml` instead, and the window
title and About name the checkout's `git describe --tags --always
--dirty`, so a checkout is not taken for the installed release of the
same version. Nothing is contacted to show them. A checkout's clients
(the window's included) never use the installed release's daemon, which
may not read what the checkout writes: they start their own private
daemon instead of the systemd unit, and refuse, naming the `systemctl
--user stop` command, while that profile's release socket or service
unit is active (checked once per client). They never stop it
themselves: with a production profile it is a production daemon.

Every page with two or more areas (tables, lists, text) puts them in a
vertical splitter (`Page.pane()`, PLAN 33; on the Settings page, its
three tables) whose panes never collapse; the window remembers each
page's divider positions with its size.

## Wizards

A wizard runs kp-sync's own commands as a terminal user would
(`gui/commands.py`): `[sys.executable, "-P", "-m", "kp_sync"]`, this profile's
`--profile` or `--config` (as udevmon's actions name it), the command,
then `--` before the positional arguments, standard input closed, no
password involved. The commands keep their locks, checks and refusals,
and a crash in one cannot take the window down. Each wizard shows the
command's `--json` preview before anything changes; its refusal is
shown and the wizard cannot go on. Applying is one step: it runs once,
the window cannot be closed or stepped back while it runs, and what the
command printed is shown.

- **New key drive** (G4, Drives page): pick a mounted writable removable
  drive (the rescue's read-only `lsblk`/`findmnt` discovery), name it
  for udevmon or boundvault (and whether it carries rclone
  credentials; in the preview, where a bundle would let it open the
  profile's encrypted key file, a box to add that), see `drive-setup --dry-run --json` (kp-sync's
  explanation and udevmon's own dry run), then **Set up** runs
  `drive-setup`; udevmon or boundvault then attaches the drive and the daemon synchronizes it.
- **Retire** (Drives page, a selected drive): `drive-retire --json`
  (it reads the shared history, the cloud too, only when the dialog is
  opened), optionally keeping the udevmon device set to ignore, and
  one unchecked box for each boundvault bundle to take off the drive; with
  blockers it cannot be applied. **Decommission** asks once more (No
  is the default) and runs `drive-retire --confirm IDENTITY` with the
  identity the preview showed, so another drive is never retired.

- **Retire...** (PLAN 32; Machines page, a selected machine other than
  this one; Copies page, a selected cloud copy): runs
  `retire-copy --json -- IDENTITY` (it reads the shared history, the
  cloud too, only when the dialog is opened) and shows the preview:
  last record, the copies that hold its version, warnings (recorded
  recently; it is not revocation) and blockers, with which it cannot
  be applied. **Retire** asks once more (No is the default) and runs
  `retire-copy --confirm=IDENTITY -- IDENTITY` with the identity the
  preview showed; the page is read again and exit status 3 says it is retired
  here and published later.

- **SSH sessions** (G4, its own page): the `[ssh_sessions.NAME]`
  entries with their unit's state (`systemctl --user is-active`, read
  only) and the running sessions from their records (host, account,
  mode, key expiry, whether the owner is alive). **Start** and **Stop**
  run `service start|stop ssh-session -- NAME`, one at a time, then the
  page is read again. The unit's ssh has no terminal: its login uses
  keys, an agent or the desktop's askpass helper; the window never asks
  for a password, and a login that needs typing goes through
  `kp-sync session TARGET` in a terminal. **Add...** writes a new
  `[ssh_sessions.NAME]` (name, `[USER@]HOST`, read only or read and
  write, an optional remote folder; `[sessions] enabled = true` too when
  sessions are off) with `config_edit.edit_config`; **Check login**
  runs `ssh -o BatchMode=yes -- DESTINATION true` so a login that
  would need typing shows before the first start. **Edit...** (PLAN 34)
  opens the same window on the selected session's table as the file has
  it, with **Unconfined** too, and changes it in place (other keys'
  comments stay); a table that changed or went since the window opened
  is refused, and renaming a running session is refused (stop it
  first). After saving, a
  running idle daemon is restarted only after **Restart now** (Later is
  the default); a busy or stopped one picks the change up later (see
  "Configuration changes and the running daemon"). **Remove** deletes a
  stopped session's table after asking (No the default). The page
  reads the profile file each time, so the list follows these changes.
  **End now** (a running
  session, asked first with No the default) runs `end-session -- ID`.
  **Old session records** shows `retire-session --json`; only an
  eligible record can be selected, and **Retire** asks once more, then
  runs `retire-session --identity=ID --confirm=ID` and lists again
  (exit status 3: retired here, publication still to come).
  **Self-test...** asks first, then runs `doctor --self-test --json`.
  Its applying dialog lists every check with the confined localhost
  SFTP check first and cannot close while the test runs.
- **Relays** (PLAN 31, its own page): the `[relays.NAME]` entries with
  their host, ports, the database's URL path (`[access] db_path`), the
  unit's state (`systemctl --user is-active`, read only), the
  certificate's host names and expiry (read from `tls_cert`; missing or
  unreadable is shown, not an error) and the number of users. Nothing
  on the page contacts the intermediary until a button is pressed.
  - **Start**/**Stop** run `service start|stop relay -- NAME`, one at a
    time, then the page is read again; **Journal** shows the unit's
    recent lines as the Daemon page does. **Check** runs
    `relay check NAME` (it contacts the intermediary over ssh, so only
    on the button) and shows its output.
  - **Recently refused** (PLAN 40): Windows reports a client outside
    `allowed_hosts` only as a closed connection, so the selected relay's
    refused addresses are listed (last time and count, from the runtime
    record in the relay chapter's Allow-list section), leaving out those
    its entries already cover without a name lookup (address, network,
    `*`, address pattern; `relay.hosts.covers`). **Allow this
    address...** asks first (No the default) and appends the address to
    `allowed_hosts` by the same record-and-content rule as **Edit...**;
    a running relay applies it after **Stop** and **Start**, which the
    message says.
  - **Add...**, **Edit...** and **Remove** change `[relays.NAME]` with
    `config_edit.edit_config` and the Settings page's rules (the record
    found by its name and its content when the window opened; the whole
    profile validated; comments kept). The form has a field per key of
    the configuration chapter, defaults shown as placeholders and left
    out of the file unless changed; the URL path edits `[access]
    db_path`, shared by every relay. A relay's settings are read when
    it starts, so no daemon restart is offered: a running relay keeps
    its old settings until **Stop** and **Start**, which the page says.
    Renaming and **Remove** are refused while its unit is active;
    **Remove** asks first (No the default) and leaves its certificate,
    key and users file in place.
  - **Users** lists the names in the relay's users file (never the
    hashes). **Add user...** takes a name (the users file's rules) and
    a password typed twice, or **Generate**, which fills both with a
    random password (`secrets`, 20 URL-safe characters) shown once with
    **Copy**; an existing name has its password replaced after asking.
    The window writes the file in process with `relay.users`, as
    `relay users add` does: the password stays in memory, never in a
    command line, the environment or a log. **Remove user** asks first.
    Users files are read at each check, so neither needs a restart.
  - **Certificate...** creates one (`relay cert NAME --hostname H`,
    the relay's host as the default name) or imports a pair (`relay
    cert NAME --import CERT KEY`, two file pickers); replacing existing
    files asks first and then adds `--force`. A running relay uses the
    new pair after **Stop** and **Start**.
- **New database** (Machines page), on `setup` and "Starting a new
  database" in the examples guide: profile name (refused when it
  exists), cloud folder, drive and history folders, key file (a path,
  with **Create key file...** to write a new one there, or **No key
  file (password only)**; PLAN 26; where boundvault can, **Create
  encrypted...** asks for the key drive and the backup's place and makes
  one that only the drive opens), hub in
  RAM or a persistent path, desktop entries (off: they replace the
  KeePassXC entries). The plan is the cloud folder check (rclone
  `lsjson`: missing, empty, or in use, which is refused since it may
  hold another database) and `setup --dry-run`. The database is then
  made at the hub path, or with a hub in RAM at
  `$XDG_RUNTIME_DIR/kp-sync-new-PROFILE/pass.kdbx`, in one of two ways.
  **Create it here...** (PLAN 28) asks for the password twice in a
  dialog of its own and creates an empty database there
  (`commands.create_database_here`: pykeepass builds it in memory,
  KDBX 4 with Argon2d as KeePassXC's own New database, since
  `keepassxc-cli` writes KDBX 3.1 with AES key derivation; its root
  group gets a random UUID, since pykeepass's template has a fixed one
  and that UUID is the database's identity, and the template's dates
  become the creation time; it is written
  to a private 0600 temporary file beside the target, taken only once
  `keepassxc-cli db-info` opens it with the password and key file, and
  installed by a no-replace rename, never over an existing file).
  Creation runs in a thread: meanwhile **Set up** waits and Cancel is
  off (the wizard counts its busy steps, so creation ending during
  setup does not turn Cancel back on). Its result has a line of its
  own, which the file check does not overwrite: an error, or "Created
  PATH." When Back has changed the path since, entering the page again
  names the file made and says to remove it if it is not needed. A
  folder that cannot be synced once the database is in place is
  reported as created, not as failed.
  Or **Open KeePassXC** starts it; the user creates the database there
  with its password and key file, saves it at that path and closes it.
  The wizard waits until a complete KDBX is there (`inspect_kdbx`, no
  password), checks again, then **Set up** (once, not closable):
  creates the cloud folder if missing (refusing one now in use),
  uploads a RAM-hub file, runs `setup --yes` (profile, units, first
  sync with kp-sync's own password and first-version questions,
  `doctor`), then `history --record-database`, and deletes the RAM
  staging file and its own folder only after both succeeded. Only
  **Create it here...** asks for the password, and keeps it for that
  creation alone; the first sync asks for it again.
- **Drive names** (Drives page): a `[drives.aliases]` name, else the
  udevmon device whose match has both `drive_serial` and `fs_uuid`
  (`devices list --json`, read-only, at most once a minute; a name
  given to two drives, or two names to one, is not used), else the
  identity, which has its own column.
- **Set up another machine** (Machines page): the steps as text to
  read and copy (install from PyPI, `kp-sync setup HOST --dry-run`, then
  `setup`, udevmon, `doctor`) with a link to the guide built from the
  package's `Source` URL; it runs nothing.

## Pages, wizards and what they call

Order across the remaining phases (decided in G0). G3 brings what a
user needs every day and what replaces terminal checks; G4 the guided
setup that today needs the commands chapter; G5 the rarer maintenance
and diagnosis. Everything stays read-only until a button is pressed;
pages that contact endpoints (`doctor`, `history`, cloud reachability)
never refresh by themselves.

| Phase | Feature | Calls |
|---|---|---|
| G3 | Tray icon with state and menu | daemon `status`, events, `sync`, `run`, `down` |
| G3 | Status page | daemon `status` |
| G3 | Copies, unknown and foreign copies explained | `status --json` |
| G3 | Machines (hubs in the shared history) | `status --json` |
| G3 | Pending decisions | daemon `resolve`, G1 dialogs |
| G3 | Activity timeline | G2 events |
| G3 | Password cache (state, forget) | `forget` |
| G3 | Drives: list, safe to unplug | `status --json`, daemon `down` |
| G3 | Qt progress window, Qt rescue prompt | daemon events, helper |
| G4 | New profile and database | `setup`, KeePassXC, `history --record-database` |
| G4 | New key drive; check and retire drives | `drive-setup`, `drive-retire` previews |
| G4 | SSH sessions: list, start, end, revoke, self-test, retire | `session`, `service`, `doctor --self-test` |
| G4 | "Set up another machine" | `examples/README.md` steps, shown |
| G5 | History graph and restore browser | `history --json`, `restore` (PLAN 2's diff) |
| G5 | Large-deletion confirmation listing entries | needs an engine field; owner decision |
| G5 | Cloud reachability, doctor with safe local fixes | `doctor --json` |
| G4 | Daemon page (done): state, Start/Stop/Restart, Turn on/off, journal | `service … daemon`, `journalctl` |
| G5 | Other services, journal with per-request debug | `service`, `journalctl` |
| G5 | Maintenance previews | `cleanup`, `repair-history` |
| G5 | Upgrade with live refusal reasons | `upgrade --check` |
| G5 | KeePassXC pairing and test lookup | `keepassxc` module, `keepassxc-disconnect` |
| PLAN 31 | Relays: settings, users, certificates (create or import), check, start/stop, journal | `config_edit`, `relay.users`, `relay cert`, `relay check`, `service … relay`, `journalctl` |
| G5 | Settings forms, profiles and switching | G2 `config_edit.py` |
| all | Keyboard and screen-reader use: every focusable control has an accessible name and is in the Tab chain; toolbar actions are also in the **Actions** menu (Alt), since toolbar buttons take no focus; `tests/test_gui_accessibility.py` checks every page and dialog (G6.3) | Qt accessibility names |
| later | Translations | Qt Linguist files |

Database creation in G4 opens KeePassXC and waits for the file; kp-sync
handles no new password of its own there.

## Safety rules

These restate, for the GUI, rules owned elsewhere; the owning sections
win.

- No password crosses the daemon socket. The GUI asks for it and writes
  the kernel keyring itself, as the terminal client does. Never in
  argv, the environment, logs or Qt settings files.
- Protected values are hidden by default; showing them is an explicit
  action per window, reset when the window closes.
- Every decision keeps its safe answer: closing a window, a timeout or
  a crash of the GUI or helper means defer, overwrite nothing.
- No action bypasses a safety rule: no deleting pending decisions or
  recovery files, no resetting history, no forced upgrade, no skipping
  unknown-copy checks. Where the CLI refuses, the GUI shows the reasons
  and what to do.
- Pages never contact real endpoints by themselves.
- State stays where it is today (runtime directory, configured stores).

## Testing

Follows [testing](development.md#testing). Qt tests set
`QT_QPA_PLATFORM=offscreen` themselves, never use a real display, drive
widgets with `QTest` and skip when PySide6 is missing. The helper is
tested as a real subprocess; `QtUI` against the real helper; the
daemon's `gui` path with a real daemon server in-process and the helper
replaced by a test command speaking the protocol. Each safety behavior
(masked by default, close/Escape/timeout/crash defer, invalid answers
rejected) has a test that fails without it, shown by a mutation run
with an unmutated control. Screenshots for review are rendered offscreen
with made-up entries, never a real database.
