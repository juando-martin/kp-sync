# Changes

User-visible changes per release, newest first. Commit history and tags
hold the details; design decisions live in the `design/` chapters.

## 0.17.0 (2026-12-26)

### Added

- `[drives] mode` in a profile says what a key drive does on that
  machine, `main` or `secondary`; `drive-sync` needs no `--mode` any
  more, and one given still wins. Nothing changes without it.
- `drive-sync --reason` tells kp-sync why a key drive is reported, for
  programs that also do so while the drive stays plugged in, such as at
  logout: the drive then gets the last changes before it is released.
- `drive-setup` can set up a key drive through boundvault, where that is
  installed: the drive itself then carries, signed, what to run and,
  with `--rclone` or `--bundle NAME`, the encrypted cloud credentials.
  A profile that uses udevmon's actions stays with them; `--udevmon`
  chooses them. `--seal-only` prepares a drive for other computers and
  changes nothing else on the one that seals.
  If the drive publishes an rclone configuration that the profile does
  not use, it shows the `rclone_config` line and offers to write it.
- `drive-setup --action NAME` chooses the name by which key drives call
  this profile through boundvault (default: the name it has there
  already, else `kp-sync`), so several profiles of one computer can use it. `drive-retire --action` takes such
  a name off a drive where the profile has none.
- `key_file` may name a file that boundvault publishes only while a key
  drive is plugged in (below `$XDG_RUNTIME_DIR/boundvault/`). While it is
  away, nothing asks for another key file or takes the password for wrong:
  what needs it waits for the drive, and `doctor` reports no fault. If a
  drive is plugged in and the file is still absent, the messages give
  boundvault's reason, and kp-sync goes on once the file is there. SSH
  sessions and relays keep their copy of the key file until they end, also
  without the drive. A relay started without it, such as at login, waits
  for the drive; `service status` and the Relays page say so.
- `key-file encrypt` keeps a profile's key file encrypted on this computer,
  through boundvault, so that only a key drive opens it. The original is
  not deleted. For a new database, `setup --new-key-file` and the New
  database window make such a key file, after a backup of it was saved
  and read back. `drive-setup --key-file` prepares further drives for it.
- `drive-retire` also has boundvault seal the drive again without
  kp-sync's action, and asks for each bundle, such as the cloud
  credentials, whether to take it off. The drive can stay plugged in.
- `doctor` checks key drives that go through boundvault, fails if
  udevmon's actions also run them, says which drives must be sealed
  again, and warns when the drive and the profile do not name the same
  rclone configuration. `upgrade` keeps kp-sync's registered action up to date.
- `doctor` warns when the rclone access to a Google Drive opens the whole
  Drive (`scope = drive`) and not only kp-sync's own files (`drive.file`).

### Changed

- The Drives page shows a key drive by its name in boundvault too, where
  drives are sealed, and `status` shows the names of boundvault and
  udevmon, not only those of `[drives.aliases]`.
- With `rclone_config`, rclone runs without the variables `RCLONE_CONFIG`
  and `RCLONE_CONFIG_*`, which could replace the account in that file.
  `RCLONE_CONFIG_PASS`, the password of an encrypted file, still applies.
- A key drive that disappears without an event, for example while
  udevmon is stopped, is now handled as if it had been unplugged, at the
  next periodic check: where a drive starts KeePassXC, that also closes
  it. Until now it was only no longer shown as attached.

### Fixed

- `eject`, `detach` and `down` without an argument, which take the only
  attached drive, now say that none is attached, or which ones are and what
  to type. `eject` of a drive that is not attached says so at once, not
  after a synchronization.
- `doctor` advised `drive-setup` for a udevmon file not marked as managed by
  kp-sync, which does not help with boundvault; it now names only
  `udevmon files own`. The files in `examples/udevmon` carry the mark.
- With a key drive attached or KeePassXC open, every suspend and shutdown
  waited for the system's limit (5 to 30 seconds), even with nothing to
  synchronize. The daemon now lets it go on two seconds after the last
  synchronization.
- Stopping the daemon, also at a logout or shutdown, could take 90 seconds
  when a question was open in a window: another one opened, and systemd
  killed the daemon in the end. Questions are now put off as soon as the
  daemon begins to stop.
- "Failed to inhibit ... is already running" just after a login or waking
  up is no error any more; the request is repeated every 5 seconds.
- `drive-setup` and `drive-retire` could not seal a drive where no program
  is installed that asks for the signing key's passphrase in a window. In
  a terminal they now ask there.
- `service restart daemon` could report "could not verify shutdown result"
  though it had worked, when something started the daemon again at once.
  `service stop daemon`, `upgrade` and `post-install` could fail the same
  way; they now stop such a daemon again.
- A crash of kp-sync, its window or one of its dialogs could leave a crash
  report with passwords on the disk, where the system keeps such reports.
  It no longer leaves any; `KP_SYNC_CORE_DUMPS=1` allows them for debugging.
- An old database file put back, by restoring a computer, a home folder
  or a pendrive from a backup or image, replaced the newer database on
  every other copy, without a question. Old files are now recognised and
  brought up to date; changes made in one later are merged. If kp-sync
  cannot tell without the password, it asks for it or waits. Such a file
  is recognised best once every computer has this release.
- A key drive with a FAT filesystem pulled out within about half a
  minute of a synchronization could be left with a damaged database or
  history file, and Linux then made it read-only. kp-sync now has the
  drive write everything before it goes on.
- When a key drive became read-only in the middle of a write, the whole
  synchronization stopped with a technical error. The other copies are
  now synchronized, and the message says how to repair the drive.
- Unplugging a key drive that carries the cloud credentials while a
  synchronization was running left the last synchronization without the
  cloud, so a change saved as KeePassXC closed reached it only later.
  The credentials are now kept until that last synchronization ends.
- A drive unplugged and plugged in again at once could, rarely, be
  released by the older event: KeePassXC was closed and the drive
  ignored until the next plug. An event for a drive that is mounted
  again is now ignored.
- With the `gui` extra installed but a system library that Qt needs
  missing (from Qt 6.5 libxcb-cursor0), no window appeared and every
  question was deferred. With the default `[ui].gui`, zenity or kdialog
  now asks, the log names the likely cause, and `doctor` names the
  missing library. The main window says why it cannot open, also when
  started from the menu. When the first synchronization waits for an answer,
  starting KeePassXC says so instead of "no database copy available".
- At shutdown, KeePassXC and kp-sync were stopped at the same time, so a
  save made while KeePassXC closed could miss the final synchronization.
  KeePassXC now stops first. Takes effect for a KeePassXC started after
  the upgrade.
- Plugging in a retired key drive started KeePassXC, and unplugging it
  closed it. It now does neither.
- If a key drive could not finish writing a new history file, the old one
  was removed all the same; it is now kept beside it.
- A synchronization still running after the last drive was released did
  not delay a suspend or shutdown, nor did one while another question was
  open.
- A mount point or serial number with a byte that is not UTF-8, of any
  plugged-in drive, made every key drive unrecognizable.
- With zenity's questions the Enter key now gives the safe answer.
- An error in the Qt helper was taken for a cancelled question.
- After changing from a Wayland to an X11 session without the daemon
  stopping in between, its dialogs could still look for the old session.

## 0.16.0 (2026-12-22)

### Before upgrading

A profile that breaks one of these rules no longer loads, so check each
machine's profile first:

- `hub`, `key_file`, `rclone_config` and an endpoint's `path` are
  absolute or start with `~`.
- `cache_timeout`, `dialog_timeout`, `session_key_ttl`,
  `access_lease_ttl` and `idle_sync_interval` are at least 1.
- Enabled endpoints have different identities, none starting with `hub:`
  or `session:`, and none is at the hub's own path.

### Changed

- An unsynced database is saved to a removable drive only after you
  choose **Save to pendrive** in the notification, or accept the question
  at logout. Until now any writable removable drive received a rescue
  copy unasked. The click is acted on at once, also for a drive inserted
  within `rescue_wait` seconds, instead of at the next synchronization.
- A profile with a relative `hub`, `key_file`, `rclone_config` or
  endpoint `path` is refused: each process took it from its own
  directory. Write the absolute path, or start it with `~`.
- `cache_timeout`, `dialog_timeout`, `session_key_ttl`,
  `access_lease_ttl` and `idle_sync_interval` must be at least 1.
  `cache_timeout = 0` kept the password in the keyring until logout.
- Two enabled endpoints with one `identity`, an `identity` starting with
  `hub:` or `session:`, and an endpoint at the hub's own path are
  configuration errors.

### Fixed

#### Synchronization and history

- A database file found in the hub's place after a restart of the
  machine, or after the hub was removed, is an unknown copy, compared
  with your password. It was taken for an edit of the version the hub
  last had, so an old file put there by hand could replace every copy
  without a question (each copy was backed up first).
- Two or more copies found without any history start one only when the
  history folders could be read, as for a single copy, and identical
  ones after you confirm. With the cloud out of reach they started a
  second history.
- KeePassXC with automatic reload turned off could undo newer changes: 30
  seconds after an update, its own check of the file was taken for a
  reload, and a later save of its old copy was no longer checked.
- Changing only the database's encryption settings (key derivation or
  cipher) is synchronized; with a cached password it was taken for a
  plain re-save and undone.
- Two machines that recorded the same saved file over different versions
  no longer make every later synchronization stop with "merged state is
  invalid".
- A copy that holds the newest version but has no record (a hub after
  its path or `/etc/machine-id` changed) updates the others instead of
  asking for the password to merge.
- Two machines with the same identity (a cloned disk) no longer leave
  history that cannot be merged again after a failed publication.
- Retiring a session, machine or drive after a write was interrupted
  no longer makes every later synchronization fail.
- `[baseline] keep_days = 0` no longer makes a synchronization fail
  after it has written the copies, and retiring a session, copy or
  drive after `keep_days` without a synchronization no longer empties
  the history.
- Conflict answers are kept when the synchronization restarts, also for
  several copies and for a phone's stale save. `restore` asks for the
  current password when the cached one opens only the older version.
- A damaged base in one history store is taken from another store, and
  a base that two machines uploaded to Google Drive at the same moment
  no longer stops the synchronization as a duplicate.
- A changed copy on a `readonly` endpoint no longer stops the
  synchronization of the others: it is kept as a backup and reported
  once, as documented.
- A damaged database copy is reported as such instead of stopping the
  synchronization with an internal error.
- A backup is kept when the clock has gone back, and a failed one leaves
  no partial file.
- A database held only by this machine and one of its sessions counts
  as not synced: logout would have lost it without a rescue offer. The
  offer also comes after a failed synchronization, and an outstanding
  notification, an unusual or full drive, the file's mode or the host
  name no longer prevent it.
- `repair-history --apply` is no longer blocked by the pending decision
  that asks for it.
- `sync --dry-run` no longer delays the synchronization of a save made
  just before it, and `eject` says why a drive cannot be unmounted.
- When the `rclone rcd` server breaks off or hangs during a transfer, it
  is stopped, so no late write can follow. An on-the-fly remote
  (`:sftp,host=...:`) uses rclone commands.
- The cloud reach check no longer takes these for unreachable: SFTP, FTP
  and WebDAV remotes using `ssh`, a proxy or a Unix socket, AWS regions
  in China, and servers rclone reaches past a proxy (loopback, network
  ranges in `NO_PROXY`) or through `RCLONE_HTTP_PROXY`.
- A disabled cloud no longer appears in `status` as not reached, nor
  delays the warning about changes that wait for the cloud.

#### Security

- A remote host with a writable session (`kp-sync session -w`) could
  replace the session's database with a symbolic link, and kp-sync then
  read and wrote the local file it named. The link is refused now, and
  nothing the remote puts there can stop the daemon.
- kp-sync's windows and helper processes no longer import Python files
  that happen to be in the directory you start them from.
- A persistent hub that does not exist yet can be created on an
  encrypted disk; it was reported as impossible to verify. A hub or swap
  volume that is only partly on an encrypted device is no longer
  accepted.
- Wrong passwords sent to a relay at the same time count one by one, so
  the limit of about 10 per minute holds; each group sent together used
  to pass it as one.
- The key file is never placed on the intermediary by a relay program
  that is already ending, and one that could not be removed is no longer
  reported as removed.
- A profile named `default` no longer shares its cached password with
  the configuration that has no profile (you are asked once more).
- A session's key expires at the right time when `TZ` differs from the
  system's time zone, and not up to a minute early.

#### Daemon and applications

- `kp-sync run` opens the existing database, with a notification, when
  the synchronization before it fails, as it does when the cloud is out
  of reach.
- After you close an application that kp-sync started, its final sync
  starts within seconds. It could wait for the next poll (15 minutes by
  default, never with polling off).
- `discover = false` also ignores a KeePassXC that another profile starts
  while the daemon runs.
- `kp-sync run` works without `wmctrl` while KeePassXC is running, and
  passes file names containing `$` unchanged.
- A command run over `ssh -X` no longer moves the daemon's windows to
  that login's display when the daemon has the desktop's.
- zenity windows show their text when it contains `&` or `<` (an entry's
  title, a remote's name); the question came without it. The password
  window says which copy it asks about, and a zenity that cannot open
  the display defers the question instead of answering "No".
- Questions appear in kp-sync's own windows also with a `dialog_timeout`
  above 24 days; none did, and each was deferred.
- The daemon answers while it finishes the cleanup of an ended session
  or relay; it could stay silent for up to a minute at a time.
- A drive that stops answering cannot block the daemon for ever while it
  looks for drives.
- An unusual process name, an odd line in KeePassXC's settings or a used
  up inotify limit no longer keeps the daemon from running.
- A failed shutdown inhibitor (no logind) is reported, not started again
  on every check.
- The hub's path unit works for a hub path with a space or a backslash.
  Run `kp-sync post-install` or `service install daemon` to rewrite it.
- `kp-sync restore --file` and the drive commands (`attach`, `up`,
  `detach`, `down`, `eject`) accept a relative path: the daemon looked
  for it in its own directory. A relative `--config` file is written as
  an absolute path into units and udevmon's actions.

#### Drives

- `drive-setup` enables kp-sync's own udevmon action when it is
  disabled (it counted as present, so the drive was never attached),
  recognizes the default profile's existing actions instead of adding
  them twice, and says what was saved when udevmon's trigger does not
  answer.
- `drive-retire` changes the udevmon device you name when several match
  the drive, else the one in kp-sync's drop-in.
- Unplugging a drive, or the end of an ssh session, at the moment a
  synchronization or `status` starts no longer makes it fail, and a drive
  plugged in again at that moment stays registered.

#### SSH sessions

- A session's files are kept, and reported, when its last
  synchronization could not read its database but the remote left files
  there, such as an interrupted save. A session whose setup fails leaves
  no copy behind and needs no synchronization, and one whose key cannot
  be renewed for a moment goes on.
- An ssh session is no longer closed when the daemon cannot be reached,
  and its client no longer waits for ever for one that never starts.
- A session whose owner was killed is cleaned up also while its parent
  process has not noticed.

#### Relay

- KeePass on Windows can save through the relay while the cloud or
  another copy is out of reach. The save was refused after KeePass had
  deleted the old file. A relay start that failed is tried again with
  its synchronization, not without it.
- A client that connects to a relay and never finishes, such as a PC
  that went to sleep, gives its place up. Sixteen of them blocked every
  other client until the relay was restarted, and one that stopped
  reading the database held up another's save.
- A relay whose start fails on the intermediary (a port in use, a busy
  `key_dir`) no longer leaves a socket in `/tmp` there at each attempt,
  and one whose socket is removed from `/tmp` reconnects.
- Stopping a relay while it is connecting ends at once and without an
  error, and a malformed message from the intermediary cannot leave a
  relay running without its connection.
- A relay or daemon killed in the middle of a request no longer makes
  every later stop of the relay fail with "unfinished uploads": the next
  start clears the leftover, keeping a complete database as a backup.
- A clock that was set back during a KeePass save no longer blocks the
  relay until the clock catches up.
- `doctor` reports a relay certificate that has expired as an error, and
  names a TLS key that needs a passphrase instead of asking for it.
- `relay users add` refuses a name with a character that made the whole
  users file unreadable.
- A relay error raised on an intermediary with Python 3.11 or 3.12
  shows the relay program's source lines in its traceback again (only
  3.13 showed them).

#### Window

- Settings, relays and sessions changed in the window are checked with
  the profile's own hub path. An endpoint at that path was accepted, and
  the profile then no longer loaded.
- The window no longer stops a drive setup or retirement, a cleanup, a
  history repair, the end of a session or the setup of a new database
  after 10 minutes, for instance while it waited for the password.
- Going back and changing the answers while a preview was still running
  could show the earlier preview as the one for the new answers.
- Saving a relay in the window no longer turns the relays' login entry
  on again after you turned it off in the desktop's settings.
- An endpoint can be added in Settings to a profile that writes them as
  `endpoints = [{...}]`.
- The window's **Test lookup** says so when the local database is damaged
  instead of failing.

#### Commands

- One damaged backup or cached base no longer makes `kp-sync history`
  and the window's History page fail: `history` lists it with its
  problem (`problem` in `history --json`).
- One damaged session record no longer makes `status` fail.
- `doctor` and `service uninstall daemon` report a damaged unit file, and
  `doctor` a damaged kp-access file, instead of failing.
- `kp-sync setup` writes relative paths as absolute ones and refuses the
  alias `kp-sync` at the start; ending its input (Ctrl-D) changes
  nothing. Completion works with several directories in
  `BASH_COMPLETION_USER_DIR`.
- `status` with a daemon of another version, `sync --no-daemon` on a
  damaged database, `gui` and `end-session` without `XDG_RUNTIME_DIR`,
  and Ctrl-C (exit status 130) print a message, not a traceback.
- The command shown by the previews of `retire-copy` and `drive-retire`
  can be pasted as it is when a name has spaces.

## 0.15.0 (2026-12-15)

### Added

- A synchronization whose question window stays unanswered for a
  minute (the database password after a save from Windows, say) sends
  a desktop notification, and the tray shows a decision waiting until
  it is answered.
- A history written by a newer kp-sync is reported as such, with
  "upgrade kp-sync on this machine", instead of an unsupported schema;
  the rescue notification it causes says so first.
- The window has its own icon (a padlock inside two circling arrows)
  and can be added to the applications menu and started in the tray at
  login, per profile: the Profile menu's **Show in the applications
  menu** and **Start with the desktop session**, or `kp-sync service
  install gui [--autostart]`. New `gui --tray`. The hand-copied
  `examples/kp-sync-gui.desktop` is gone.
- A relay can start when the desktop session starts: tick **Start when
  the desktop session starts** in its settings (`autostart = true`).
  kp-sync keeps a login entry in `~/.config/autostart` in step
  (`kp-sync service install relays` after a hand edit; `doctor`
  checks it). A relay that cannot reach its intermediary for five
  minutes now shows one notification and keeps trying.
- The Relays page lists the addresses a relay recently refused (not in
  its allowed clients) and can add one to them after asking.
- `status` and the window say why they show nothing: the history and
  database copy were cleared (as when the key drive is removed), or a
  cloud's rclone configuration is missing because the key drive that
  provides it is unplugged.

### Fixed

- A relay whose intermediary cannot be reached logs ssh's reason
  ("Connection timed out", say) within about 20 seconds; before, its
  start-up wait ended ssh first and the log only guessed at the cause.
- `service install daemon` (and the new entries) create missing parent
  folders such as `~/.config/systemd` at 0755: under a 002 umask they
  were group-writable, and the next install refused them.


## 0.14.0 (2026-12-12)

### Added

- `drive-setup` marks kp-sync's udevmon drop-in as kp-sync's
  (`# udevmon: managed by kp-sync`, through udevmon's `files own`) when
  udevmon offers it, so udevmon's own editor leaves kp-sync's key-drive
  entries alone; `doctor` reports a drop-in that is not marked.
- The window's Profile menu creates a profile: with a new database, or
  for an existing one (the Machines page's New database and Join
  windows).
- `kp-sync retire-copy` retires a machine no longer used, or an old
  cloud remote, from the shared history now instead of after
  `keep_days`, with **Retire...** on the Machines and Copies pages. It
  deletes nothing, and a machine that syncs again is recorded again.
  Upgrade every machine that shares the history before the first
  retirement: earlier releases cannot read it (state schema 4).
- The relay gives a Windows KeePass the database ("Open URL") over
  HTTPS and the key file through a file share on an intermediary host
  reached by SSH, replacing kp-access: nothing is installed on the
  intermediary (Python 3.7 or newer is enough; `remote_python` chooses
  which, such as `python3.12`), TLS ends on the laptop,
  and the intermediary never holds the TLS key or sees passwords.
  `[relays.NAME]`, `kp-sync service start|stop|status relay NAME`,
  `kp-sync relay users|cert|check`; see README's "Windows access through
  the relay". Requests without credentials are approved in a desktop
  dialog; saving needs a user from the users file (kp-access's
  `users.ini` format). A save cut by a stop, a crash or a lost network
  is completed at the next start or reported.
- `kp-sync relay users ... --relay NAME` chooses a relay's users file.
- `kp-sync relay cert NAME --import CERT KEY` copies an existing
  certificate and key (kp-access's, so Windows keeps trusting it) after
  checking that they match.
- The window's Relays page: add, edit and remove relays, manage their
  users (a password typed twice or generated and shown once), create or
  import the certificate, check the intermediary, start and stop a
  relay and read its journal.
- The window has a Help menu: Documentation, About kp-sync and About
  Qt. Pages with two areas (SSH sessions, Relays, Daemon, Maintenance)
  and the Settings tables have dividers to resize them, as History has;
  the window remembers where they were left. Run from a source
  checkout, the window title and About name its Git revision.
- The SSH sessions page edits a session (**Edit...**), including
  **Unconfined**. Endpoints, applications and drive aliases on the
  Settings page are forms, with each key's default shown and only an
  endpoint type's own fields, instead of JSON text.

### Removed

- kp-access support: the `access-op` command and the `access-owner`
  service type. `[access_owners]` is ignored with a warning in this
  release (an error in the next); `doctor` reports it and a kp-access
  `file-op-cmd` that still runs kp-sync. Migrate before upgrading:
  "Migration from kp-access" in `examples/README.md`.

### Changed

- Run from a source checkout, kp-sync starts its own daemon and
  refuses, with the command that stops it, while the installed
  release's daemon unit serves that profile.
- `post-install` (also when `upgrade` runs it) refuses while a kp-access
  owner unit runs: stop it with the previous release first. `upgrade`
  and `post-install` refuse while a relay runs.
- `status`, the window and messages call the staged Windows copy and its
  lease "relay" instead of "kp-access"; the identities stored in shared
  history keep their names, so existing records still match.

### Fixed

- `upgrade --check --json` reports an installation it cannot upgrade
  (a checkout, an editable install) as a refusal in its report instead
  of failing without one, so the Upgrade page shows why.
- `restore --dry-run` names the chosen version instead of the current
  one, and which copies would be rewritten; a finished restore names
  the version restored from and lists the copies it rewrote as
  `rewritten` instead of `unchanged`.

## 0.13.0 (2026-12-08)

### Changed

- The graphical window is no longer a preview: it covers most of the
  command-line workflow. The kp-access service, ad hoc `session TARGET`
  and the content differences of a history version stay in the
  terminal.

### Added

- The New database window can create the database itself (**Create it
  here...**): it asks for the password twice and writes an empty KDBX 4
  database (Argon2d), taken only once KeePassXC's command line opens it;
  the password is not kept, so the first sync asks for it again.
- The window's tables and the review tree have names for screen
  readers, and an **Actions** menu (Alt+A) reaches Refresh, Sync now and
  Open KeePassXC from the keyboard.
- A database may have no key file: `key_file = false` in the profile,
  `setup --no-key-file`, **No key file (password only)** in the New and
  Join database windows, or an empty Key file in Settings. Nothing then
  asks for, checks or stages a key file.
- The New database window can create a key file (**Create key
  file...**) at a path you choose: KeePassXC's format, private (0600),
  never over an existing file.
- The window and tray icon are KeePassXC's with a coloured sync badge
  (two arrows pointing inwards), so they are no longer taken for
  KeePassXC; the badge's colour shows the state.
- The window's Doctor page runs diagnostics only on **Check**, can
  optionally read history stores, sorts problems first and offers
  confirmed local repairs for unit installation or enablement.
- The window's History page reads versions and runtime backups on
  request, previews a restore and applies Merge or Replace after
  No-default confirmations; content differences remain a CLI feature.
- The window's Maintenance page previews cleanup per store/runtime and
  missing-base repair, then requires an explicit shared-writer pause
  where needed and a No-default confirmation before applying.
- The window's Upgrade page shows `upgrade --check --json`, offers the
  release only without refusals and, after a No-default confirmation,
  can restart the window on the newly installed code.
- The Daemon page can install or remove this profile's unit files
  without changing desktop entries, and **Sync now with details**
  shows the daemon's per-request DEBUG lines and result.
- The Password page shows local KeePassXC pairing state, can test one
  lookup without caching or displaying its password, and can disconnect
  local pairing after a No-default confirmation.
- The Settings page edits validated scalar values, endpoints,
  applications and drive aliases while preserving comments and unknown
  keys; access-owner configuration remains terminal-only.
- The Profile menu opens another profile's GUI (the default profile
  included), and **Join existing database...** checks that the cloud
  folder holds a database, previews and applies `setup` without opening
  KeePassXC or replacing desktop entries.
- `upgrade --check --json` reports installed/newest versions, extras,
  the decision and every refusal without changing the installation.
- `cleanup --json` and `repair-history --json` explicitly select their
  existing JSON reports; each cleanup scope names the `endpoint` that
  `--store` takes.

### Fixed

- The window's History page gave the versions table two rows; the
  versions, backups and restore controls now share the page through a
  splitter, the versions taking most of it. The Settings record windows
  say what they take: the key field's meaning (a drive alias's is the
  drive identity) and an example of the JSON.

- For a database without a key file, a mistyped password is rejected
  when typed (it was accepted at first), a password typed wrong twice is
  forgotten instead of being blamed on a key file, and restoring a
  version no longer fails.
- The tray icon starts grey ("reading the status") until the first
  status reading, rather than appearing without an icon.
- A command waiting for a daemon that cannot start (setup's first sync,
  say) stops with an error naming the service's journal, instead of
  waiting without end; the New database window says what is running
  instead of staying blank.
- A daemon whose profile cannot be loaded logs why and stays stopped
  (exit status 78) instead of being restarted every two seconds; the
  next request tries again. Units are refreshed by `kp-sync upgrade`.
- The daemon shows one desktop question at a time. A synchronization
  that reaches the "review now?" opener or the password question while
  another one asks it (setup's first sync and the daemon's own, say)
  waits and takes that answer, instead of opening a second window that
  is left over; any other question is asked of each in turn.
- `kp-sync upgrade`, `post-install` and the window's daemon restart no
  longer refuse because of an application that has just exited: the
  daemon looks for applications before answering (an older daemon is
  still asked plainly). An application found only through D-Bus, or
  under the rules the running daemon was started with, still refuses;
  they also ask D-Bus themselves whether KeePassXC is open, so this
  holds with any daemon (without a session bus, as over SSH, they rely
  on the daemon and the process scan). `upgrade` and the daemon
  restart wait instead while that application's post-sync, or any
  other synchronization, is queued or running.
- A daemon whose queued sync failed before starting (an invalid
  `pending.json`) no longer keeps that run as queued: once the file was
  repaired, every later sync request joined the failed run and no sync
  ran until the daemon restarted.
- `upgrade`, `post-install`, the window and the daemon restart no longer
  miss a running daemon (or another profile's) while other programs take
  or release file locks: `/proc/locks` is read again until two readings
  agree.
- `status` (and the window) reports a sync as running while it is
  queued, not only once it runs.
- A client could refuse the socket of a daemon started without socket
  activation as not private, if it connected while the daemon was still
  setting it up; the socket now appears only when it is ready.
- A daemon being stopped (its final sync running) is no longer started
  again by an open window or `kp-sync status`: it marks itself as
  stopping, and they read its files instead of connecting.

## 0.12.0 (2026-12-03)

### Added

- `--json` for `history`, `doctor`, `drive-setup --dry-run` and the
  `drive-retire` preview (keys in kp-sync(1), JSON OUTPUT).
- `kp-sync upgrade` keeps the installed `gui` and `keepassxc` extras.
  The preview and confirmation name the extras; an extra is not added
  unless its packages are already installed or configured.
- The graphical window is a preview. The command-line interface remains
  the reference for behavior and operations that the window does not
  provide yet.
- For the coming graphical client: the daemon streams state changes to
  a `subscribe` request (an older daemon refuses it), and its status
  says whether a sync is running.
- `kp-sync gui` (needs the `gui` extra): a main window with the cached
  status, every recorded copy, each machine's copy, the pending
  decisions and the daemon's activity while it is open, and a tray icon
  showing the state. It also lists the key drives, with **Safely
  remove** (`eject`, after asking), opens KeePassXC (`run`), and shows
  whether a password is cached, with **Forget**. **Sync now** and
  **Resolve now** send `sync` and `resolve` to the daemon; otherwise
  it reads only local, cached state and never starts the daemon.
- `tools/releases.py test` and `install` accept `--extra gui`; tests
  run every GUI module offscreen and the report names tested extras.
- In the window, a wizard sets up a new key drive (preview, then
  `drive-setup`) and a dialog retires one (preview, then `drive-retire
  --confirm`).
- The window's machines page has a wizard for a new database: it
  checks the new cloud folder, opens KeePassXC to create the database,
  waits for it, then runs `kp-sync setup` and records the database.
- The window's SSH sessions page sets up named sessions: **Add...**
  writes `[ssh_sessions.NAME]` (turning sessions on), **Check login**
  tests that ssh logs in without typing, **Remove** deletes a stopped
  one; an idle daemon is restarted only when asked.
- The window's Daemon page shows whether the daemon runs, starts,
  stops, restarts, turns it off (`service disable daemon --now`) or
  on, and shows its journal messages.
- Closing the window ends the GUI; **Keep running in the tray when the
  window is closed** (status page, tray menu) keeps the old behavior.
- `kp-sync end-session ID` ends a running session now and withdraws its
  key; `kp-sync retire-session --json` prints the preview as JSON.
- The window's SSH sessions page starts and stops the named sessions,
  ends a running one (**End now**), retires old session records from
  the history, runs the confined localhost SFTP self-test after asking
  and shows the running ones with their key expiry; the machines page
  shows the steps to set up another machine.
- The window's drives page names each drive by its `[drives.aliases]`
  entry or, failing that, its udevmon device name, and shows its
  identity beside it.
- `examples/kp-sync-gui.desktop`: a menu entry for the window, to copy
  by hand with your profile filled in.
- With the Qt dialogs, the shutdown question offering to save an
  unsynchronized copy to a pendrive is a Qt window too (zenity's if the
  Qt one cannot be shown).

### Changed

- The conflict review with zenity, kdialog or a custom `[ui].gui`
  command is the Qt review window; the tkinter window is gone. Without
  the `gui` extra (PySide6) a desktop review is deferred: run
  `kp-sync resolve` in a terminal to review there.

### Fixed

- `kp-sync gui` no longer starts a stopped daemon: it connected to the
  control socket whenever it existed, and with socket activation that
  started the daemon (every ten seconds). It now connects only when the
  daemon holds its lock.
- The shutdown rescue found no USB drive to save an unsynced hub to:
  it read lsblk's list without its tree, so a partition never had its
  drive's serial. It asks lsblk for the tree now.

## 0.11.0 (2026-12-02)

### Added

- `[ui].gui = "qt"`: new and optional. Desktop questions and the
  conflict review become Qt windows in KeePassXC's look (protected
  values hidden until shown; closing, Escape or the timeout defers).
  Needs the new `gui` extra (`pip install 'kp-sync[gui]'`, PySide6);
  without it questions are deferred.
- With the Qt dialogs, the window shown while a desktop sync runs is a
  Qt one too (zenity's without PySide6). As before, **Hide** closes
  only the window; it also closes if the daemon stops unexpectedly.

### Changed

- The default `[ui].gui` is now `auto`: Qt windows when PySide6 (the
  `gui` extra) is installed, zenity otherwise. Set `gui = "zenity"` to
  keep zenity.
- Conflict reviews name each entry by its title, short ID and group
  (`Mail (1a2b3c4d) in Root/Work: URL`) instead of its UUID, fields by
  readable names, and moves by group paths. A protected title shows as
  `(protected title)`. Pending decisions keep working.
- `tools/releases.py test` no longer fails when the profile's
  on-demand daemon exits when idle during the suite; a restart or a
  failed unit still fails it.

## 0.10.0 (2026-12-02)

### Added

- `kp-sync upgrade [VERSION]` installs a release from PyPI with the
  daemon stopped and runs `kp-sync post-install`, which refreshes the
  units and restarts the daemon. It refuses while anything is pending,
  unsynced or in use. `post-install` alone completes a manual pip or
  pipx upgrade.

### Changed

- The KeePassXC password lookup uses kp-sync's own protocol client: the
  `keepassxc` extra now installs PyNaCl instead of
  `keepassxc-proxy-client`. Existing pairings keep working.

### Fixed

- The release tool's `install` no longer enables or recreates a
  KeePassXC autostart or menu entry that you disabled or removed.

## 0.9.0 (2026-12-01)

### Fixed

- Entries lost with a deleted group (in the recycle bin, if enabled):
  an entry that one machine moved into a group another machine deleted,
  or that you chose to keep while deleting its group, was dropped by the
  merge; a phone deleting a group from an old cache also deleted entries
  added there since. Entries a phone added or changed in a group deleted
  since were lost. What is not itself deleted now moves to the nearest
  surviving group. (Recycling a group takes its contents along to the
  bin, as before.)
- Entries recycled on one machine while another removed the recycle bin
  could vanish; the bin is now kept, and is the database's bin.
- `restore --merge` of single fields keeps the values it replaces in the
  entry's history.
- A move made on one machine could be silently undone, after a merge, by
  an application that had not reloaded.
- An entry or group kept in a deleted-or-modified review had a deletion
  record, with which another application could delete it.
- An ordinary save from an old cache (a phone) no longer asks to trust
  timestamps; only doubtful times of changes that would be taken do. An
  entry the phone changed after another machine deleted it survives.
  A phone's edit that another machine's later edit superseded is kept in
  the entry's history.
- Merges apply the database's history limits to every entry, not only
  to some.
- Default fields KeePassXC writes out no longer cause a deleted-or-
  modified question, and merges keep the order of groups and entries.
- Groups moved into each other on two machines are reviewed instead of
  failing every merge.
- After a merge, a machine could repeat "cannot publish history" at
  every sync until its next commit.

## 0.8.1 (2026-12-01)

### Added

- `kp-sync history --record-database` opens this machine's synchronized
  hub (with KeePassXC's password when configured) and records which
  database the history belongs to, instead of waiting for a commit made
  with the password. Running it on one machine is enough.

## 0.8.0 (2026-12-01)

### Changed

- A hub is identified by the machine (a hash of `/etc/machine-id`) and
  its path, no longer by `host`: the hostname may change or be the same
  on two machines. `host` is only the name shown; `kp-sync setup` writes
  it to new profiles and `doctor` shows both. Update with everything
  synchronized: edits not yet synchronized may wait for a review at the
  first sync. Records under the old name stay in `status` until they
  expire (`keep_days`). The KeePassXC pairing is kept.

### Fixed

- A runtime hub could be removed as safe when the only other record of
  its version was its own, under an earlier `host`.
- A drive could be decommissioned when the only other record of its
  version was this hub's own, under an earlier `host`. Other hubs'
  records no longer count.
- `kp-sync doctor` no longer reports `keyring-possession` "Permission
  denied", nor leaves its temporary diagnostic key (random bytes, no
  password) in the user keyring, in a session without the user keyring
  linked: it makes the link first, as caching a password always did.
- `status`, `history` and `doctor --history` said that the database
  record is learned "at the next commit". It is learned at the next
  commit made with the password, which an ordinary save is not; they
  now say so.
- Two machines with the same `host` (by default the hostname) and no
  password cached: the second one's save could replace the first one's
  in the cloud. Each machine now remembers the version its hub held at
  its own last sync, reports the shared name and merges. Not detected
  in the first run after a reboot with `hub_persistent`. It now only
  concerns machines without a machine ID and cloned disks.

## 0.7.2 (2026-11-30)

### Added

- `kp-sync doctor --history` also reads each history store (the cloud
  and attached drives, read-only) and checks which database it records:
  another database's history (a wrong `remote` or `[baseline] dir`) and
  two histories of one database fail, before a sync finds them.

### Fixed

- Recording the first version no longer waits up to 15 minutes, with
  "database could not be opened with the supplied credentials", when
  the cached password does not open the copy (the password was changed,
  or the cache was another database's under the same profile): the
  password is asked for once and replaces the cached one if it opens
  the copy. If the same password is typed again, the wait names the key
  file as the likely cause.
- `kp-sync history` no longer removes the record of a drive whose mount
  is gone, which the daemon's drive handling may still need.

## 0.7.1 (2026-11-29)

### Fixed

- A sync no longer fails with "copies kept changing during sync" when a
  change must be written while an endpoint is left out as another
  database's (its history store or its copy): the check before writing
  took that unread copy for one that changed, and restarted until the
  limit.
- `on_unavailable = "fail"` now also stops the run when an endpoint is
  left out as another database's; that endpoint is still neither read
  nor written, and a copy of another database keeps its pending
  decision.

## 0.7.0 (2026-11-29)

### Changed (needs udevmon 0.9.0)

- `drive-setup`, `drive-retire` and `doctor`'s udevmon checks need
  udevmon 0.9.0 or later; upgrade udevmon first and restart its service
  with the key drives unplugged ("Updating a machine from PyPI" in
  `examples/README.md`). The drive actions themselves still work with
  udevmon 0.7.0. kp-sync tests udevmon's feature names, not its version.
- kp-sync no longer reads udevmon's files: devices and actions come from
  udevmon's `--json` listings, so kp-sync sees exactly what udevmon has
  (before, a file udevmon ignores could make these commands see devices
  and actions udevmon does not have).
- `drive-setup` makes all its udevmon changes as one `udevmon apply`
  (all or nothing; `--dry-run` shows udevmon's diff), refuses when
  udevmon and `lsblk` disagree on the drive's identity, and names
  kp-sync by its full path in new actions (and in its drop-in's actions
  udevmon cannot resolve), so `config.toml` no longer needs
  `[daemon] script_dir`. When udevmon cannot run the drive's actions it
  says why (not running, configuration not reloaded, refused, an older
  daemon still running, or the failing action and its last output
  lines); the configuration stays saved.
- `drive-retire`'s preview shows udevmon's diff of the device change.

### Added

- The shared history records which database it belongs to: the UUID of
  the database's root group, which KeePassXC draws when it creates a
  database and keeps on every save (kp-sync writes nothing into the
  database). It is learned at the next commit made with the password.
  Then a history folder or key drive holding another database's history
  is no longer merged into this one, published to or given the
  database; a copy of another database (a mistyped folder, a database
  created anew under the same name) is never merged or overwritten, but
  kept, reported and left pending; and two separate histories of one
  database (a first version recorded twice) stop the sync until one is
  removed. `status` and `history` show the recorded database.
- `[apps.NAME] discover = false`: the profile counts only the
  application instances it started itself. With several profiles on one
  machine, each used to count any running KeePassXC as its own (whatever
  database it had open), which kept the other profiles' runtime hubs and
  daemons alive; set it in profiles that never use the desktop
  application, such as a test profile. `doctor` warns when several
  profiles follow the same application. A table for a predefined
  application (`[apps.keepassxc]`) now changes only the keys it sets.
  Earlier releases refuse a profile with `discover`, so remove it before
  going back to one.
- `kp-sync setup HOST` sets up a machine: it writes the host-named
  profile from your answers (or keeps an existing one), then runs
  `service install`/`enable`, a first `sync` (previewed), `drive-setup`
  for each `--drive`, `completion install` with `--alias`, and `doctor`,
  after showing the plan once. It stops at the first failing step and
  can be run again; `--dry-run` shows the plan only.
- `kp-sync --debug COMMAND` also debugs that request in the running
  daemon: its `DEBUG:` lines appear in your terminal (for commands that
  wait for their result) and in the journal, tagged `[rN]` per request;
  other requests at the same time are not affected. Before, `--debug`
  only reached the client. With a daemon from an earlier release the
  client says so and carries on.
- `doctor` checks udevmon: its daemon runs the installed version, the
  configuration loads (warnings about kp-sync's entries are shown), each
  of this profile's drive actions runs this kp-sync, and their last runs
  since udevmon started succeeded. With udevmon 0.10.0 it picks the
  warnings about kp-sync's entries by their source file instead of by
  name.

- USB sticks without a serial number can be key drives. udev reports
  them as `VENDOR_MODEL-0:0`, whose `:` kp-sync refused before ("invalid
  drive identity"). In a drive identity, `:`, `/`, `\`, `%` and control
  characters in the serial are now written as `%XX`
  (`_VENDOR_USB-0%3A0:D676-A452`); other serials are unchanged, and
  earlier releases read such identities in the shared history (but
  cannot attach such a stick). Use this form in `--drive-id`,
  `drive-retire`, `--confirm` and `[drives.aliases]`; given the raw form
  there, kp-sync names the encoded one. `drive-setup` warns
  about a stick without a serial: clones of it cannot be told apart, so
  format each one separately. A serial that already contains `%` gets a
  new identity, so such a drive shows up once as a new copy.

### Fixed

- An empty cloud folder now receives the database, as "Starting a new
  database" in `examples/README.md` describes: a database started in
  the hub or on a key drive reaches a new cloud folder by itself, and a
  cloud database deleted by hand is installed again with a notice.
  This happens only when the folder's own listing succeeded, the
  endpoint is writable and uses the built-in probe, and the folder's
  history is empty or this database's. kp-sync never creates the cloud
  folder itself (before, the first upload did): create a new one with
  `rclone mkdir REMOTE:PATH`. A missing folder, for example a mistyped
  `remote`, is reported as unreachable with that hint, and receives
  neither the database nor the history. `doctor` tells the two apart:
  a database not yet in an existing folder is a warning, a missing
  folder an error.
- A first sync records a lone database copy as the first version, as
  "Starting a new database" in `examples/README.md` describes; before,
  it waited with "no distinct unknown copy is available". It does so only
  while the cloud history can be reached and is empty (without a cloud,
  with a writable key drive plugged in), after opening the copy with the
  password, and only when you confirm; the question names the history
  folders it found empty.
- `doctor` printed its warnings as `WARNING: WARNING: ...`.

## 0.6.0 (2026-11-11)

### Added

- kp-sync is published on PyPI (`pipx install kp-sync`, or
  `pip install kp-sync`; extra `keepassxc`), with documentation on Read
  the Docs. The README lists the external tools it drives.
- `tools/releases.py install --pypi X.Y.Z` and `test --pypi X.Y.Z` take
  the release from PyPI's source package (its SHA-256 checked against
  PyPI's) instead of a Git tag, with the same dependency handling, unit
  refresh and daemon restart. "Updating a machine from PyPI" in
  `examples/README.md` uses them without a checkout.

### Changed

- The kernel keyring is reached through `linux-keyctl` (GPL-3.0-or-later,
  on PyPI), which replaces the private `keyctl` module; every version in
  the repository's history now declares it. Install it before running
  this version from a source tree.
- `tools/releases.py install` installs a release's missing dependencies
  first (plain pip, never upgrading satisfied ones; on failure it stops
  before touching kp-sync) and refuses to restart the daemon when
  `pip check` reports kp-sync's requirements broken. `test` reports
  missing dependencies first.
- udevmon is installed as its own tool from PyPI (`pipx install
  --system-site-packages udevmon`), not as a kp-sync dependency.
- kp-sync is licensed under the GNU General Public License, version 3
  or later (`LICENSE`), and so are all earlier versions: the license
  file is part of every version in the repository's history.
- All source files now have a license header: every Python file and
  script starts with `SPDX-License-Identifier: GPL-3.0-or-later` and the
  copyright line, and `tests/test_license.py` keeps new files compliant.
- The package metadata declares `GPL-3.0-or-later`; building kp-sync
  needs setuptools 77 or later.

### Fixed

- On Python 3.11, `kp-sync drive-sync up --mode M --drive-id ID
  MOUNTPOINT` (the command udevmon runs) failed with "unrecognized
  arguments": argparse there cannot fill an optional positional after
  options. The mount point is now taken on every supported Python.

## 0.5.1 (2026-11-10)

### Added

- `kp-sync completion install [--alias NAME]` writes Bash completion for
  kp-sync and for aliases such as `kps` into bash-completion's per-user
  directory; no profile needed.

### Changed

- The hourly idle sync (`kp-sync sync --idle`, run by the timer) is
  skipped while every cloud is clearly unreachable (its reach check
  fails or its credentials are not published), without starting the
  daemon; one still runs every eight intervals. Idle syncs no longer
  fail because a copy is unreachable, so the timer's unit stops failing
  every hour offline. Reinstall the units (`kp-sync service install
  daemon`, done by `tools/releases.py install`) to get `--idle`.

### Fixed

- Notices from a sync run by the daemon (a decommissioned or damaged
  key drive, a stale-cache save, a rejected password) now appear as
  desktop notifications while `[ui] notify` is true; they were only
  logged.

## 0.5.0 (2026-11-06)

### Added

- `kp-sync drive-retire DRIVE` decommissions a key drive, present or
  not, named by its udevmon device, a `[drives.aliases]` name or
  `SERIAL:FS_UUID`. Without `--confirm` it previews the drive's record
  and anything that blocks it (attached, unsynced or the only copy of
  a version); applying writes a reversible marker to the shared
  history, so every machine leaves the drive untouched from its next
  sync, and removes this machine's udevmon device (`--keep-device`
  sets it to ignore). `drive-setup` enrols the drive again. The first
  marker moves the shared history to schema 3, which kp-sync before
  0.5.0 cannot read: upgrade every machine before using it.
- Before a run's first rclone call, a check of at most `reach_timeout`
  seconds (default 3) tries a TCP connection to the cloud's server
  (derived from the rclone remote, or a proxy) and asks NetworkManager
  about a captive portal. When it fails, the cloud is skipped at once,
  so an offline start shows the "cloud cannot be reached" warning
  before KeePassXC opens instead of launching silently after 20 s.
  `reach_check = "HOST:PORT"` or `false` per `rclone` endpoint;
  `doctor` reports a check that fails while rclone works.
- A pre-launch sync still running when the application starts and then
  ending without the cloud shows the same warning late.

### Fixed

- An attached key drive without a database (as left by `drive-setup`
  on an empty stick) is now filled with the current version; it was
  skipped as unavailable.
- `drive-setup` gives a second profile's drives and actions their own
  tag (`keepass-PROFILE`), so one profile's drives no longer run
  another profile's actions, and describes the trigger by the
  profile's existing actions.
- After the first rclone timeout of a run the cloud is unavailable for
  the rest of it, so a hanging cloud costs one timeout per run instead
  of one per call.

## 0.4.0 (2026-11-06)

### Added

- `kp-sync drive-setup MOUNTPOINT NAME` prepares a plugged key drive
  (udevmon 0.7.0+): it registers the drive and this profile's actions
  in kp-sync's udevmon drop-in and runs them, so the normal attach
  fills an empty drive with the current database and history (a drive
  that already holds one is merged, never overwritten). `--dry-run`
  shows the plan.

- Once per attachment, a key drive's history bases are checked against
  their SHA-256 names; a damaged one is moved to `damaged/` on the
  drive (never deleted), replaced from a verified copy in the same run,
  and reported, so a failing stick is noticed before it is the only
  offline copy.

- When the pre-launch sync cannot reach the cloud, a warning dialog says
  so and how long it has been since the cloud was last reached (with
  `confirm_without_cloud`, the same text is a question). `status` shows
  when each cloud was last reached from this machine, and a notification
  appears when hub changes have waited longer than
  `[daemon] cloud_warning_hours` (default 24) for the cloud.

## 0.3.8 (2026-11-06)

### Changed

- The udevmon examples are now drop-ins for udevmon 0.7.0 or later
  (`~/.config/udevmon/config.d/50-kp-sync.toml`), with
  `notify_on_failure`; the rclone provider's own drop-in orders its
  actions around kp-sync's with `order` 10/90. `doctor`'s integration
  check reads udevmon's drop-ins too.

### Added

- `tools/run_tests.py` runs the test suite in parallel, one process per
  module (about 40 s instead of 80 s on a 4-core laptop);
  `tools/releases.py` uses it for the full suite. Test databases use a
  light key derivation, which took the serial suite from about 6.5
  minutes to 80 s.

## 0.3.7 (2026-11-05)

### Added

- `doctor` checks that every `kp-sync` call in udevmon's actions and in
  kp-access's `file-op-cmd` selects an existing profile, and that
  kp-access's `db-path` is this profile's staged copy (both had to be
  found by hand when `alpha` moved to its own profile).

## 0.3.6 (2026-11-05)

### Changed

- Without `~/.config/kp-sync/config.toml`, kp-sync stops and lists the
  named profiles when any exist, instead of silently running on built-in
  defaults that reach nothing. Pass `--profile NAME`.

### Documentation

- The README explains installing Bash completion when
  `register-python-argcomplete` is not on `PATH`, and
  `examples/bash-completion/kps` completes an alias such as
  `kps='kp-sync --profile HOST'`.

### Fixed

- `tools/releases.py install` builds in pip's isolated environment when
  the target environment has no setuptools, instead of failing with
  `Cannot import 'setuptools.build_meta'`.

## 0.3.5 (2026-11-05)

### Fixed

- `service uninstall daemon` and `service disable daemon --now` no
  longer refuse a clean daemon stop with "could not verify shutdown
  result" (systemd drops the exit record of a stopped unit that nothing
  references).

### Added

- `service install daemon` checks every target directory and that
  systemd can start the `kp-sync` it names before writing anything, and
  reports all problems at once; `doctor` checks the installed daemon
  unit's program too.
- `status` shows when this machine's hub was saved since the last sync
  ("its changes are not synchronized yet"), checked locally without
  contacting the cloud, so offline edits are visible.
- `tools/releases.py` cuts a release (`release`), installs a tag into
  an environment and refreshes the profile's daemon (`install`), and
  tests a tag from an export with a Markdown report (`test`).
- The daemon logs a warning when `up`/`down` (main-mode drive events,
  which start and quit applications) reach a profile with a persistent
  hub; use `drive-sync --mode secondary` there.

## 0.3.4 (2026-11-05)

### Fixed

- `kp-sync service install daemon` writes the absolute path of the
  running `kp-sync` into units and desktop entries. A bare name failed
  to start (`status=203/EXEC`) when kp-sync lived outside systemd's fixed
  search path, for example in `~/.local/bin` or a virtual environment.

## 0.3.3 (2026-11-05)

### Added

- `require_encrypted` accepts a persistent hub on a ZFS dataset with
  native encryption and its key loaded, as well as on dm-crypt/LUKS.

### Changed

- `rclone_transport` now defaults to `"auto"`: the daemon keeps a
  persistent `rclone rcd` per rclone endpoint (rclone 1.61 or later) and
  falls back to plain commands otherwise. Set `"cli"` to keep separate
  rclone processes.

## 0.3.2 (2026-11-04)

### Added

- `--debug`, or `KP_SYNC_DEBUG=1` in the environment (for example on the
  daemon's unit), prints `DEBUG:` lines explaining what a run decided:
  each copy's state with short hashes and how it was observed, sync lock
  waits, restarts, the outcome, daemon requests and queueing, and the
  duration of configured commands and the `keepassxc-cli` check, and the
  command line of every external program run (dialog text is not shown).
  It never shows passwords, stdin or command output. A command handled
  by the daemon notes that its `--debug` does not reach the daemon.

### Changed

- Commands run from a terminal no longer print routine `INFO:` lines
  such as rclone timings and credential-copy housekeeping; `--verbose`
  shows them again. Results, warnings and errors are unchanged, and the
  daemon, udevmon hooks and kp-access operations log exactly as before.

### Documentation

- The `kp-sync(1)` and `kp-sync-config(5)` man pages now describe every
  command, option and configuration key with its type, default and the
  meaning of each accepted value. `kp-sync(1)` adds the missing
  `repair-history` and `sftp-serve` commands, the copy states printed by
  `sync`, and environment and file details.

## 0.3.1 (2026-11-04)

### Changed

- Cloud remotes that list other content hashes no longer download the
  database on every sync. Dropbox's content hash is now checked against
  local bytes like MD5 and SHA-256, so a Dropbox cloud needs one listing
  for an unchanged sync, as Google Drive does. Other hashes of at least
  64 bits that kp-sync cannot compute (such as OneDrive's `quickxor`)
  show a copy unchanged, which avoids downloads on unchanged syncs and
  before writes; the copy is still downloaded after a write to confirm
  it.

### Documentation

- Example profiles under `examples/configs/` (cloud only, rcd transport,
  Dropbox, pendrives only, persistent hub with folders, every option) and
  udevmon actions for main and secondary drive modes under
  `examples/udevmon/`, with an index in `examples/README.md`. A test keeps
  them loadable and their commands valid.

## 0.3.0 (2026-11-04)

### Added

- Optional `rclone_transport = "auto"` on an `rclone` endpoint: the
  daemon keeps a persistent `rclone rcd` on a private socket, so cloud
  calls skip repeated authentication (about 1 s instead of 2–4 s per call
  on Google Drive). It needs rclone 1.61 or later; older rclone, other
  processes when the daemon is not running and custom commands keep
  using plain rclone commands. The default stays `"cli"`.

### Changed

- Cloud history is faster to publish: all history copies (bases) a sync
  uploads, downloads or prunes go to the cloud in one rclone call per
  direction instead of one call per file (each call costs several
  seconds on Google Drive). `state.json` and the database are still
  written separately and in order.

### Fixed

- A copy is no longer taken as unchanged just because its size and
  modification time are unchanged. kp-sync skips downloading a copy only
  when its listing or probe includes a content hash (SHA-256, SHA-1 or
  MD5, as Google Drive provides); other rclone remotes and `command`
  endpoints are downloaded on every sync. A `command` endpoint whose
  `probe` prints a real content hash can set the new
  `probe_is_content_hash = true` to keep the shortcut.
- A pendrive whose history cannot be updated (full, read-only remount,
  I/O error) no longer fails every sync while it is attached. Once the
  cloud (or the first drive when offline) holds the new history, the
  failure is logged and kp-sync asks whether to continue without updating
  that pendrive. Accepting is remembered until the drive's history is
  next updated; declining, or a background sync without a dialog, leaves
  a pending decision (`kp-sync resolve` asks again). Launching, kp-access
  and ejecting the drive are not blocked.
- `kp-sync history` and `kp-sync doctor` no longer race the daemon over
  the private rclone credentials copy. Importing a new provider config or
  removing the copy after the key drive leaves now waits for any rclone
  run of the profile, in any process, so a running rclone can no longer
  overwrite a newly imported login or recreate a removed copy.
- A pendrive whose database copy cannot be written (read-only remount,
  full, I/O error) no longer fails every sync. If the copy is verified
  unchanged after the failed write, that drive is skipped like an
  unreachable one, the other copies are synchronized, and kp-sync asks
  whether to continue without updating it (the same remembered answer
  and pending decision as for pendrive history). A copy changed by the
  failed write still stops the sync.
- After a failed sync the daemon no longer starts a new visible sync,
  with its progress dialog, every few seconds. It retries on the next
  save, hub change or background poll.
- The KeePassXC "reload when modified externally" check (daemon and
  `kp-sync doctor`) also finds KeePassXC's settings under a custom
  `XDG_CONFIG_HOME` and in a Flatpak installation, instead of reporting
  the setting as missing.
- A saved history copy (base) that disappears from the cloud or a
  pendrive, for example because two machines pruned at the same time or
  it was deleted by hand, is uploaded again from wherever a copy still
  exists: the runtime cache, another history store or a database copy
  seen in the same sync. After a reboot only the missing ones are
  fetched. If a version's copy exists nowhere, kp-sync refuses to publish
  new history and shows a dialog naming the affected version and the
  repair command, which you must accept (otherwise it stays a pending
  decision); the database copies keep synchronizing meanwhile.
- New `kp-sync repair-history`: previews versions whose saved copies are
  missing and whether they can be recovered; `--apply
  --confirm-writers-paused` restores what it can and removes versions
  whose copy exists nowhere, keeping the remaining history connected.

## 0.2.1 (2026-11-03)

Maintenance release: test isolation fixes found by the code review on the
development laptop. No configuration or behaviour changes for users.

### Fixed

- `kp-sync status` queries the daemon socket in the runtime directory it
  has just checked, instead of re-deriving the path from the process
  environment. `daemon.client.Client` accepts an explicit `directory`.

### Tests

- Status tests no longer create the real `$XDG_RUNTIME_DIR/kp-sync/` or
  connect to the real control socket, which socket activation would turn
  into a production daemon start.
- Integration and desktop tests create their temporary trees on runtime
  storage (`tests.fixtures.private_tempdir()`), not inside the checkout,
  so they pass when the checkout's ancestors are group-writable.
- Install and uninstall tests no longer depend on the user's umask.
- The KeePassXC compatibility test passes `-p` to `keepassxc-cli import`
  only when the installed version supports it (2.7 and later), so it runs
  on both 2.6 and 2.7.

### Documentation

- Agent session instructions moved to `CLAUDE.md`.
- Open code-review findings are tracked in `REVIEW_FINDINGS.md`;
  `NEXT_STEPS.md` records the development host.

## 0.2.0 (2026-11-03)

Separates drive attachment from rclone credential provisioning and makes
daemon installation and activation explicit.

### Added

- `kp-sync drive-sync up|down --mode main|secondary --drive-id
  SERIAL:FS_UUID [MOUNTPOINT]` for udevmon drive actions. `--mode` is
  required: `main` sends `up`/`down`, `secondary` sends `attach`/`detach`.
  It verifies the mounted drive's identity, writes the pending-up marker
  under the shared `keydisk.lock`, submits the request with `--no-wait`,
  and never touches rclone credentials.
- Private rclone credentials: an rclone endpoint's `rclone_config` now
  names a provider-owned file that kp-sync only reads. Each profile gives
  rclone its own copy under `<profile run dir>/rclone/<endpoint>.conf`,
  imports changes between rclone runs, and drains the copy after the
  provider removes the file (one more sync, then deletion). Without an
  external file or copy the cloud endpoint reports "credentials
  unavailable" and is skipped. Endpoints without `rclone_config` are
  unchanged.
- The daemon watches provider configs: a new or changed file triggers a
  sync while leases are held; a removed one triggers the draining sync.
- `kp-sync service install daemon [--desktop]` writes unit files (and
  desktop entries only with `--desktop`) without enabling anything.
- `kp-sync service enable|disable daemon [--now]` manages activation
  triggers; `--now` also starts or stops them.
- `kp-sync service uninstall daemon [--desktop]` removes only unmodified
  generated files for the selected profile, after stopping triggers and
  the daemon; shared templates, other profiles and runtime recovery data
  are kept.
- `kp-sync service status daemon` also reports each trigger's active and
  enabled state.

### Changed

- `doctor` checks rclone through the private copy.
- Runtime cleanup deletes this profile's private credential copies; it no
  longer deletes or inspects a shared runtime rclone config.

### Removed

- `kp-sync install-units` (no alias). Use `service install daemon`, then
  `service enable daemon [--now]`.
- `examples/keydisk-kp-sync.py` and the second-laptop bundle's
  `keydisk-second-laptop` wrapper; udevmon actions call `drive-sync`
  directly. `~/.dynamic_config` is no longer created or read.

### Upgrade notes

- Replace udevmon actions that ran `keydisk.py` with `kp-sync drive-sync`
  actions plus the udevmon rclone-config provider, ordered as described in
  `design/endpoints-and-access.md`.
- Point each rclone endpoint's `rclone_config` at the provider's
  published file, normally `$XDG_RUNTIME_DIR/rclone/rclone.conf`.
- Update scripts that called `install-units`.

## 0.1.3 (2026-10-29)

Maintenance commands and offline pendrive history.

- Collision-aware short hashes in `kp-sync status` (`--long` for full).
- `kp-sync cleanup` previews obsolete baseline files and deletes them only
  with an explicit scope (`--store NAME --confirm-writers-paused` or
  `--runtime`).
- `kp-sync service start|stop|restart|status daemon`.
- Reconciled history and retained bases stay on configured writable
  pendrives while the cloud is available, so a cold offline start can
  recognize their copies.

Earlier releases: see the `v0.1.0`–`v0.1.2` tags and Git history.
