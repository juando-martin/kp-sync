# Endpoints and remote access

[Design index](../DESIGN.md)

## Machines and pendrives

- **Every machine is a hub for itself.** The main laptop and, for example,
  a second laptop each run `kp-sync` with their own profile. They never
  talk to each other directly: they meet through the cloud copy, the
  pendrives and the shared history in the baseline store. Whichever machine
  sees a divergence merges it.
- **Persistent hub** (second laptop): KeePassXC opens the hub file
  directly, launched through the wrapper (menu entry, autostart), and the
  path unit catches saves from launches that bypass it. `down` and
  `detach` never delete or move the hub. The rest of the run dir stays in
  `$XDG_RUNTIME_DIR`.
  Deferred second-laptop acceptance uses a private source/configuration
  bundle (Git bundles of kp-sync, unchanged udevmon and its local keyctl
  dependency, cloned locally with history for later updates).
  It contains no credentials or database files, requires local path/drive
  identity review, and does not install or enable integration automatically.
- **Pendrives on any machine**: udevmon sends `kp-sync attach` when a drive
  is mounted and `kp-sync detach` when it goes. `attach` takes a lease and
  syncs the hub, the cloud and that drive; on a machine with a persistent
  hub it does nothing else. On the main laptop `up` is `attach` plus
  starting KeePassXC through `run`.
- **Outdated pendrives**: a drive holding an older known version is
  `stale` and is simply updated (backup first, no password). A drive
  edited somewhere is `changed` and merged against its own last version.
  A drive whose bytes are unknown is `new` and goes through the
  "Unknown copies" check, so an old stick never wins only because it
  differs, and never brings back deleted entries. With `notify_stale`, the
  user is told "KEYDRIVE (Samsung 2) was 3 versions behind, updated".
- **Several drives at once**: each is an endpoint instance. Rclone
  credentials are provisioned separately from attachment; see "Rclone
  credentials and `drive-sync`" under Integration points.
- `status` lists retained persistent copy records (hubs of all machines,
  cloud, every drive), their recorded versions, how many versions behind
  they are and when they were last synced. These are historical
  observations, not proof of present reachability. Disposable sessions
  are listed separately as live or retained for unfinished cleanup/sync;
  retired sessions are not shown as outdated copies. Legacy historical
  session records whose lifecycle cannot be established are labelled as
  historical/unknown, not as live endpoints or work awaiting an update.

## Integration points

- **udevmon drive actions** (`kp-sync drive-sync`; the old `keydisk.py`
  hook and `keydisk.sh` are retired)
  - udevmon passes the event to `kp-sync drive-sync` (see "Rclone
    credentials and `drive-sync`" below), which validates the mount and
    writes a private pending-up marker keyed by profile and physical
    identity in the shared runtime directory. The daemon removes that
    marker only after registering the drive under its lifecycle gate. An
    older down request must retain the hub while any such marker exists,
    including when a drive was reinserted during its slow cloud post-sync.
    Failed submission retains the marker safely; retry up to complete
    registration.
  - kp-sync's actions live in its own udevmon drop-in,
    `~/.config/udevmon/config.d/50-kp-sync.toml` (udevmon 0.7.0+), with
    the default `order` (50) and `notify_on_failure = true`; the rclone
    provider's drop-in wraps them with `order` 10 (`up`) and 90 (`down`).
    Their order depends only on `order`, not on file names. A drive set
    up while plugged in is attached with `udevmon trigger NAME`.
  - *How kp-sync uses udevmon (udevmon 0.9.0+).*
    kp-sync talks to udevmon only through its command line and `--json`
    output (udevmon README, "Using udevmon from other programs"), never
    its Python modules, control socket or TOML files.
    - *Features, not versions.* Each command tests the feature names of
      `udevmon version --json` it needs and refuses, naming the missing
      ones, when one is absent. `udevmon --version` is read only to say
      which version was found when `version --json` itself fails (older
      than 0.9.0); `MIN_VERSION` (0.9.0) is the version named in that
      message. udevmon stays a separately installed tool, not a
      dependency, so there is no pinned range. `drive-retire` works
      without udevmon (there is then no device to change), but refuses
      an older one; `doctor` reports a missing udevmon as fine and an
      older one as a failed check, skipping its udevmon parts.
    - *Reading.* Devices come from `devices list --json` and actions from
      `actions list --json`; kp-sync's own entries are those with
      `dropin == "50-kp-sync"`. A drive's identity on udevmon's side is
      `devices identify MOUNTPOINT --json` (udisks' `IdUUID` and drive
      `Serial`, exactly what the actions receive). `doctor` shows the
      `check --json` warnings about kp-sync's entries: with feature
      `check-json-findings` (udevmon 0.10.0) those whose `findings`
      subjects are in its drop-in, otherwise those naming one of its
      devices or actions.
    - *Editing.* All of one command's changes go to udevmon as one
      `udevmon apply` (all or nothing, one reload, which returns only once
      the daemon has reloaded: feature `reload-result`). Its `--dry-run`
      diff is the preview. `apply` exits 0 even when the running daemon
      refuses the reload (a warning only), so the following `trigger` is
      what proves the daemon loaded the change.
    - *Owner line.* udevmon's own editor (its GUI, from udevmon's
      feature `dropin-owner`) shows a drop-in whose first line is
      `# udevmon: managed by kp-sync` read-only, so the user is not
      offered to rename, retag, switch off or remove kp-sync's
      key-drive devices and `drive-sync` actions behind its back.
      `drive-setup` adds udevmon's `files own 50-kp-sync kp-sync` as the
      last step of its `apply` when udevmon has the feature and `check
      --json` does not already give the drop-in `owner` kp-sync (udevmon
      keeps the line through every later edit). kp-sync never writes the
      line itself; the files in `examples/udevmon` carry it. Optional: an udevmon without the feature works as
      before. `doctor` reports (`udevmon:owner`) a drop-in that exists
      but is not marked, and names `files own` as the fix, not
      `drive-setup`, which leaves udevmon's file alone where boundvault
      runs the drives; `drive-retire` changes nothing
      about it.
    - *Disabled entries.* A disabled device or action of the profile
      counts as missing: `drive-setup` enables it (an action only when
      it is in the drop-in; otherwise it says so).
    - *Program path.* New actions name kp-sync by the absolute path of the
      running program (`installed_executable()`, symlinks kept, as for
      the units), so no `[daemon] script_dir` is needed in the user's
      `config.toml` and no drop-in `script_dir` (udevmon has no command to
      set it). An existing kp-sync action whose `program` (from `actions
      list --json`, feature `action-program`) is `null` gets the same
      command with that path in the same `apply` (`actions set NAME --
      ...`); one that runs another kp-sync is left alone and reported
      (`doctor` flags it).
    - *Trigger result.* `trigger NAME --wait --json`; each exit status
      has its own message, and the configuration change stays written
      (the drive attaches at its next plug, or with `udevmon trigger NAME`
      once fixed): 3 udevmon is not running (start its service); 4 the
      daemon has not loaded the device (its reload failed: `udevmon
      reload` shows why); 5 the daemon uses another configuration file;
      6 a refusal (paused, ignored, not present, wrong event: udevmon's
      message); 7 an unreadable answer, normally an older udevmon daemon
      still running (restart udevmon with the key drives unplugged); 1 an
      action failed, with its name, exit status, `failure` and `output`
      lines.
    - *Identity cross-check.* `drive-setup` refuses when udevmon's
      identity of the mount point differs from kp-sync's `lsblk` identity
      (otherwise every `drive-sync` of the drive would fail its own check).
      `drive-sync` keeps its independent `lsblk` check.
    - *Not used:* `retry_backoff` (`drive-sync` returns at once), the
      control socket's `subscribe` (kp-sync keeps the CLI as its
      interface) and `shutdown` retries.
  - *Key drives through boundvault.* boundvault seals a key drive: signed
    data on it names the actions it wants and carries encrypted bundles,
    such as the cloud credentials, for chosen computers. udevmon then
    only calls boundvault, which publishes the bundles and runs the
    action `kp-sync` as this computer registered it. kp-sync uses its
    command line and `--json` output only (`boundvault.py`), tests its
    feature names, and never writes its files.
    - *Which way.* Chosen per computer and profile, since computers
      share drives and move at different times. `drive-setup` uses
      boundvault when it is installed, unless the profile has enabled
      `drive-sync` actions in udevmon: then it stays with udevmon and
      says so. `--udevmon` chooses udevmon. It refuses when both are
      active, or would be, and names the command that removes one.
      Without boundvault nothing changes.
    - *Registration.* `arrived` is `KP_SYNC --profile P drive-sync up
      --drive-id {drive_id} --reason {reason} {mountpoint}`,
      `withdrawing` the same with `down` and no mount point; kp-sync by
      absolute path, no `--mode` (the profile says it). An outdated one of
      this profile is replaced, never another's.
    - *Names of actions (owner, 2026-12).* A drive is the same for all
      computers, profiles are not: the drive says what it is for, each
      computer which profile that means. So the drive names an action,
      never a profile, and several profiles of one computer can use
      boundvault, each by its own name (`--action`, default `kp-sync`).
      - A profile's action is the registered one whose commands run it;
        the profile does not store the name. Without `--action` that name
        is used, else `kp-sync`.
      - A name that runs anything else here is refused. So is a second
        name for a profile: two would bring each event twice, and
        exchanging them would silently stop the drives sealed for the
        first. The message says which one to remove. Two made by hand:
        `doctor` warns, `post-install` renews both.
      - `--seal-only` accepts any name: it is for other computers.
      - Sealing adds the name and keeps the others; retiring takes off
        only this profile's. Where the profile has no action, that is
        `kp-sync`, unless it runs something else here; `drive-retire
        --action` says otherwise.
      - One drive may name actions of two profiles of a computer. Both
        run, one after the other; each only tells its own daemon, and
        markers and leases are per profile (a hub waits while any
        profile's attachment is pending). Refused when both profiles
        would use the same database file or history folder on the drive.
        Told when both are `main`, as both start and quit applications.
        `eject` does the final sync of its own profile only; the other
        one is told when the drive has gone, as if it were unplugged.
    - *On the computer that seals* (`source show` says `can_seal`):
      enrol the drive, register the action, list the drive and add the
      action and the bundles asked for (`source apply`, previewed with
      its `--dry-run`), seal it unless boundvault is sure that nothing
      changed, and serve it (`start --wait`). A listed drive keeps its
      name; a name boundvault cannot use is refused, never rewritten.
      A failure leaves the steps before it done; running the command
      again completes it.
    - *Who can read the credentials* is never decided here. `--bundle`
      names a bundle that exists and `--rclone` the only one holding an
      rclone configuration; the preview shows which computers can read
      each.
    - *Only sealing.* The computer that seals may move to boundvault
      last. `--seal-only` prepares a drive there for the others,
      whatever way that computer uses: list, preview and seal as above,
      but no enrolment, registration, udevmon change or attach.
      boundvault runs no action that is not registered, so nothing comes
      twice there.
    - *Elsewhere* a drive sealed with the action is registered, enrolled
      and served as it is; any other is refused, naming what to run on
      the computer that seals.
    - *Retiring.* The history marker alone retires a drive, so
      `drive-retire` never lets it wait for boundvault or fail because
      of it. But the drive carries its bundles and names the action
      until it is sealed again, which needs the drive and the computer
      that seals. There, whichever way the profile uses:
      1. Ask everything first: for each bundle whether to take it off
         (`--drop-bundle`, `--keep-bundle`; with nobody to ask it stays,
         and the message says so).
      2. Drive plugged in and attached: look at every other blocker,
         then have the daemon detach it. If it cannot be retired after
         that, attach it again, or say how: a plugged drive must not
         miss changes silently.
      3. Write the marker (the cloud credentials are still published),
         and change udevmon's device as before.
      4. Take the action and the chosen bundles out of boundvault's
         source folder; the drive stays listed, or it could not be
         sealed. Plugged in: seal it and have a running service look
         again, which withdraws what the drive lost.
      A drive that is not there leaves status 0 and a message naming
      what is left to do; a failed seal, status 1. Running the command
      again on the retired drive finishes it. A computer that does not
      seal only writes the marker and says where to do the rest.
    - *A drive already served.* boundvault does not run an action again
      when nothing changed, and otherwise gives the reason `resealed`,
      which never starts a daemon. `drive-setup` then runs the arrival
      command itself, as for `mounted`.
    - *`doctor`* says nothing without boundvault, and warns where it is
      installed but does not run the profile's drives. It only reads,
      so no passphrase is asked for and no service started. For a profile registered with
      it: the features are there; the action is what this kp-sync
      registers and runs this program (by real path); no enabled udevmon
      action of the profile remains beside it; udevmon calls boundvault
      and systemd knows `boundvault.target`. If udevmon's actions cannot be
      listed, both are said to be unknown (the udevmon check fails then).
      Disagreement about the rclone configuration is a warning ("Whose
      rclone configuration"). On a computer that seals, whichever way it uses, the
      drives to be sealed again are a warning; one boundvault is not
      sure about is said to be unknown, never up to date. A
      drive that the cached history has retired but that still names the
      action is told apart: `drive-retire` finishes it.
    - *Upgrades.* `post-install` registers this profile's action again
      if this release's differs, keeping the time limit. It never
      registers a new one, touches another profile's, or fails because
      of boundvault.
    - *Whose rclone configuration (owner, 2026-12).* The profile alone
      decides which one kp-sync uses. Without `rclone_config`: rclone's
      own lookup, the user's. With it: only that file, never the user's
      as a fallback. The drive's bundle decides only the file's name
      below `$XDG_RUNTIME_DIR/boundvault/`; `kp-sync/rclone.conf` is
      recommended, any `rclone.conf` is recognised, and the bundle sets
      no `RCLONE_CONFIG`.
      1. With `rclone_config`, rclone (commands and rcd) and the reach
         check run without `RCLONE_CONFIG` and `RCLONE_CONFIG_*`:
         `--config` beats the first, but `RCLONE_CONFIG_NAME_KEY` beats
         the file (`rclone_env.py`). `RCLONE_CONFIG_PASS`, exactly, stays:
         it is the password of an encrypted file, not a remote's setting.
         Other `RCLONE_*` stay; a backend's own variable, such as
         `RCLONE_DRIVE_TOKEN`, still beats the file.
      2. `drive-setup` offers the line when no enabled rclone endpoint
         uses a configuration that the drive publishes here: after the
         seal and before serving, from the `files` of `inspect --json`
         (feature `inspect-files`; without it, it says that it did not
         look). It writes only after a yes, asks which when there are
         several endpoints or files, and only shows the line in a dry run
         or with nobody to ask. A no is no error. Not with `--seal-only`.
         After a yes an idle daemon is restarted, since it reads the
         profile only at its start; for a busy one it says what is left.
      3. `doctor` warns when a served drive publishes one that no enabled
         rclone endpoint uses, and when `rclone_config` names a path
         outside boundvault's folder, or one in it that the served drives
         together do not publish.
    - *An encrypted key file (owner, 2026-12-24; `locked_key.py`).*
      boundvault can keep the KeePass key file encrypted on a computer
      and publish it only while a drive that brings its unlocking key is
      plugged in ("A key file that comes with a drive" in the interaction
      chapter). kp-sync uses it only with the features `locked-files`,
      `locked-write` and `locked-check`; without them nothing changes.
      1. *Whose place.* A profile's locked file is called
         `kp-sync-PROFILE` (`kp-sync` for the default profile), the
         encrypted file `~/.config/kp-sync/PROFILE.key.age` unless told,
         and it appears as `kp-sync-PROFILE/NAME` with the name of the
         original (`pass.keyx` for a new one). The unlocking key is one
         of `source show` that this computer can read; several are never
         guessed. A computer that does not seal registers the file by
         hand: only the sealing one knows the public half. If the place
         has another file name than the present key file, `key-file
         encrypt` and the offered `key_file` line say so where sessions
         are enabled: the other host sees the local file's name.
      2. *Order.* Register, write through a pipe, have the drive open it
         and compare (`locked check --against -`), publish
         (`start --wait`), compare what was published. Only then is it
         used. A failure takes back what was done here, in reverse order;
         an encrypted file of unknown origin is named, never deleted, and
         none is ever replaced.
      3. *A new one* (`setup --new-key-file`, and **Create encrypted...**
         in the New database window) is made in memory. Its readable
         backup is written and read back first, and refused on this
         computer's own filesystems, in memory, and in any partition of
         the disks that hold the home folder, `/`, the encrypted file or
         the key drive: there it would undo the encryption or be lost
         with it. Another disk inside the computer is accepted, and the
         manual warns of it. The disks come from `/sys`, for btrfs also
         from its list of devices and for ZFS from `zpool list`; where
         they cannot be told, that is said, not refused. Both files are
         written, read back and taken back through their open folders, so
         that a disk mounted there meanwhile is not touched.
      4. *An existing one* (`key-file encrypt`): `key_file` is changed
         last. Once the profile names the new place, nothing is taken
         back. The original stays; kp-sync never deletes it, only names
         it, and advises to try an independent copy first.
      5. `drive-setup --key-file` adds the bundle with the unlocking key;
         without it, a drive that will not open the profile's file is
         told, and the bundle offered (a question on the terminal, a box
         in the window). With `--seal-only`, for other computers, any
         bundle with an unlocking key will do, if it is the only one.
         After the seal it offers the `key_file` line as it does
         `rclone_config`, and only for a file with the contents of the
         present key file; when that is missing it says so.
      6. `doctor` (`boundvault:key-file`) fails when nothing publishes the
         profile's key file or its encrypted file is missing, and on the
         sealing computer warns of drives that do not open it.
      7. *KeePassXC* must be told the new place once, by the user, at its
         unlock window: it remembers the place, not the contents. Its
         `--keyfile` is no help (sources of 2.6.6 and 2.7.10): it tries to
         unlock at once without a password, which shows an error, and a
         running KeePassXC gets only the file names. kp-sync does not
         write KeePassXC's own settings. The advice comes when the place
         changes.
    - The signing passphrase goes to the SSH agent or its window, never
      through kp-sync; `seal` may wait ten minutes for it, and as long
      before that for the passphrase of an encrypted source folder. A window
      needs an askpass program, which not every system has: with a user at
      the terminal, kp-sync then runs `boundvault seal` again without
      `--json`, and boundvault asks there. From the window, whose commands
      have no terminal, the message gives that command to run.
    - boundvault gives the serial as the drive reports it; kp-sync
      compares its own encoded identity ("Serials kp-sync cannot write
      as they are"). A drive without a serial is refused.
  - Actions are clients only: they send a request to the daemon and return
    at once (`--no-wait`), so the action's `timeout = 120` and udevmon
    restarts no longer matter. The daemon and the applications run in
    their own user units.
  - Both actions pass the drive identity: on mount events udevmon gives
    `{drive_serial}` and `{fs_uuid}` (`$UDEVMON_DRIVE_SERIAL`,
    `$UDEVMON_FS_UUID`; `serial` exists only on USB device events), so
    `drive-sync` passes `--drive-id "$drive_serial:$fs_uuid"`.
    The engine independently identifies mounts from `lsblk --json --tree`,
    inheriting the physical disk serial through its partition children
    and combining it with the mounted filesystem's UUID.
  - `up` (startup/mounted): on the main laptop `kp-sync up --drive-id ...
    "$mount_point"`; on other machines `kp-sync attach --drive-id ...
    "$mount_point"`; rclone credentials are the provider's concern.
  - `down` (unmounted): runs after the drive is gone, so it cannot write to
    it (`$UDEVMON_SURPRISE` tells a clean unmount from a pulled stick, for
    the warning). On the main laptop: `kp-sync down --drive-id ...`, which
    quits KeePassXC, runs the post-sync and only then removes the hub.
    The daemon removes only its private rclone copies; the provider's
    `down` must follow this request. On other machines: `kp-sync detach
    --drive-id ...`. With several drives attached, `down` for one of them
    only detaches it.
  - The pendrive is kept current by every sync while mounted (after each
    save and every `poll_interval`, since an attached drive holds a
    lease), so the desktop's own eject button, which bypasses `kp-sync`,
    normally loses nothing. `kp-sync eject` adds a final sync for the
    remaining window. Pulling it out with a sync still due is an unclean
    removal: `kp-sync` warns and the next `attach` of that drive, on any
    machine, reconciles it through the history.
- **Rclone credentials and `drive-sync` (implemented)**
  - *Separation.* Drive attachment and rclone credential provisioning are
    independent udevmon actions. A KeePass-only drive needs no rclone
    config; an rclone-only drive does not involve kp-sync. Missing
    credentials never prevent attachment or offline use.
  - *Provider (outside this repo).* A udevmon-side helper publishes the
    config at `$XDG_RUNTIME_DIR/rclone/rclone.conf` (atomic, 0600) while a
    tagged source drive is present, and deletes it when the last source
    leaves. With several drives the first published config stays while its
    drive is present; differences are only logged. The provider owns that
    path; kp-sync never writes, renames or deletes it. The provider
    specification links here and does not restate this contract.
  - *Private copy.* The endpoint's `rclone_config` names the external
    file. kp-sync passes rclone its own copy,
    `<profile run dir>/rclone/<endpoint>.conf` (0700/0600), so each profile
    has independent credentials and no cross-profile deletion check
    remains. An endpoint without `rclone_config` keeps using rclone's own
    default and is unaffected.
  - *Import.* Under the sync slot and only while no rclone child of the
    profile runs, a changed external file (by hash) is copied in
    atomically at the start of a run. A change seen during a run waits
    until it ends, so a running rclone cannot write an old refreshed
    token over a newer copy. A config change is treated as the same cloud
    endpoint: kp-sync does not detect account changes, so all drives
    tagged for rclone must carry the same account. Rotating-refresh-token
    backends are unsupported; Google Drive does not rotate.
  - *Unavailable.* With no external file and no copy, the endpoint is
    reported as "credentials unavailable": no rclone call, skipped and not
    queued, with distinct `status`/log wording. An invalid or revoked
    config remains an ordinary rclone failure.
  - *Early removal (draining).* When the external file disappears, the
    copy allows exactly one more synchronization (the run in flight or one
    queued, coalesced with a `down` post-sync) and is deleted when it
    ends or releases the sync slot for a user question, never while an
    rclone child runs. A resumed run finds the cloud unavailable and
    leaves its decision pending. Reappearance before deletion cancels
    draining.
    A departure (`down`, `detach`, `eject`) holds the copy from the
    moment the daemon accepts it until its own sync has ended, whatever
    the result: the provider withdraws its file as soon as the request
    is accepted, and another run ending meanwhile would otherwise leave
    the post-sync, and a save made while KeePassXC closed, without the
    cloud. A question still drops the copy, since it can stay open for
    hours. After the hold the copy is drained as above. The hold is the
    daemon's own: a `--no-daemon` run ending meanwhile can still drop
    the copy.
    A leftover copy found at daemon start with no external file,
    and every copy at runtime cleanup or idle exit, is deleted. kp-sync
    never writes refreshed tokens back to the source drive.
  - *Cross-process lock.* "No rclone child runs" must hold across all
    processes of the profile, not only inside one sync: `history`,
    `doctor` and a daemon can use the same copy at once. Every rclone
    invocation with the private copy holds
    `<profile run dir>/rclone-credentials.lock` shared (concurrent rclone
    runs stay parallel); import, drain and discard hold it exclusive, so
    they wait for running rclone children and none starts meanwhile. A
    missing copy is imported first, then the shared lock is taken and
    the copy re-checked: if a drain removed it in between, the endpoint
    is "credentials unavailable". Waits are bounded: a busy import keeps
    the current copy (the next run imports), a busy drain is retried
    later (the daemon watch only tries without waiting), and a copy left
    at cleanup is removed by the next daemon start or by logout.
    An import or drain takes the lock only when it has something to do
    (a changed external file, or a copy without one); an unchanged run
    neither waits for nor blocks rclone children.
  - *Watch.* While running, the daemon watches the external file's
    directory (or its parent while absent, or polls): appearance or change
    imports and, while leases are held, starts a sync; disappearance
    starts draining. There is no provider-to-consumer call.
  - *Action ordering.* Per event, `rclone-config up` precedes the kp-sync
    `up`; the kp-sync `down` (accepted, though `--no-wait`) must precede
    `rclone-config down`, so the provider's `down` action belongs below
    the kp-sync actions even though its `up` belongs above them.
    Otherwise the draining run could end before
    the post-sync request arrives and the cloud copy would not be updated.
    The provider also removes the file on its `shutdown` event while the
    drive is still attached; kp-sync then drains and runs without the
    cloud until the next `startup` republishes it.
  - *Drive command.* `kp-sync --profile P drive-sync up|down --mode
    main|secondary --drive-id SERIAL:FS_UUID [MOUNTPOINT]` (mount point
    required for `up`) replaces the
    drive half of the external hook: it validates the drive identity
    against the mount, writes the pending-up marker under `keydisk.lock`,
    submits `up`/`down` (`main`) or `attach`/`detach` (`secondary`) with
    `--no-wait`, and keeps the marker if submission fails. The mode
    comes from the profile (`[drives] mode`, owner 2026-12-23), so one
    registered command serves every machine; `--mode`, which udevmon's
    actions still pass, wins over it. No environment variable selects
    the profile or the mode. It is idempotent and never touches rclone files.
    Accepted requests can be handled out of order, so its `down` marks
    the request as a drive event (`drive_event`), and the daemon ignores
    one for a drive that is attached and still mounted: it came back.
    `detach` and `down` typed by hand still release a mounted drive.
  - *Reasons.* `drive-sync --reason R` is for boundvault, which also
    reports a drive again, or withdraws what it published, while the
    drive stays. Without a reason, `up` means `mounted` and `down` means
    `unmounted`. The daemon decides by what is mounted when it handles
    the request:

    | Event | Reason | What the daemon does |
    |---|---|---|
    | `up` | `mounted`, `login` | attach; in main mode start the application |
    | `up` | `resealed`, `recovered` | attach only; in main mode the drive's departure still ends the session |
    | `down` | `unmounted` | the departure described above |
    | `down` | `logout` | with the drive still attached: sync, quit the applications, sync again; then detach it and, once safe, remove a runtime hub. If that last sync fails, it stays attached for the next one, a poll or the daemon's last; so it does if the sync leaves a decision or this drive behind. It is released once it is found gone, and closing the applications does not wait for it. It asks nothing, as nobody is there; it is no drive event, or a mounted drive would be kept |
    | `down` | `stopped`, `resealed`, `recovered` | drive mounted, or not attached here: only a sync. Drive gone: as `unmounted` |

    The first sync of a `logout` is there because closing the
    application can take longer than the session has. These requests hold
    the credentials copy like any other departure. While the user's
    systemd is stopping, no daemon is started for them: `stopped`
    succeeds at once (a running daemon stops, and does its final sync,
    before boundvault does), and `logout` only tells a running daemon,
    since boundvault withdraws the credentials as soon as it returns.
    If either fails and systemd is found stopping by then, the daemon
    has ended or is ending with its own final sync: no failure.
    After such a `logout`, and once the daemon itself is stopping, no
    run drops the copy until the daemon's final sync, which discards it.
    Accepted limit: a logout whose user manager stops only later, with an
    application still open then (secondary mode, or one started outside
    kp-sync). What it saves while closing reaches the cloud at the next
    login. `stopped`, `resealed` and `recovered` never start a daemon.
    A daemon from before
    reasons gets a plain `down` for `logout` and nothing for the other
    three, which it would take for a departure.
    The marker and `keydisk.lock` still protect the hub during a
    reinsert in the middle of a slow `down`. `~/.dynamic_config` is
    neither created nor read.
- **Optional rcd transport** (`rclone_transport = "auto"` on an `rclone`
  endpoint, the default since 0.3.3 after the owner tested it with the
  real daemon on `alpha`; `"cli"` keeps plain rclone commands). Each rclone call re-authenticates and
  re-resolves its paths (1–4 s on Google Drive); a persistent
  `rclone rcd` keeps both in memory (`src/kp_sync/rclone_rcd.py`).
  - *Socket only.* `rcd` listens on
    `<profile run dir>/rclone-rcd/<endpoint>.sock`, in a 0700
    directory (the socket itself is created 0775), and runs with
    `--rc-no-auth`, which is acceptable only there: without it rclone
    refuses `operations/*` with HTTP 403 even on a Unix socket. There is
    no loopback TCP fallback.
  - *Selection.* Unix sockets need rclone 1.61; it is detected by
    starting `rcd` and calling `rc/noop` within 10 s, not by parsing
    versions (1.60.1 exits at once with `listen tcp: … unknown port`).
    A failed start logs once and the process uses commands for the rest
    of its life. Only the exact argument vectors kp-sync generates are
    translated (`lsjson --hash PATH` to `operations/stat`, or
    `operations/list` for a directory; the filtered recursive listing to
    one `operations/list` with the same include rules and depth;
    `copyto` to `operations/copyfile`, which updates Drive files in
    place like `copyto`; `deletefile`/`rmdir`); custom
    `download`/`upload`/`probe` commands and the batched base transfers
    always run as commands. Listings are identical to `lsjson` output,
    so probe tokens do not change with the transport.
  - *Ownership.* Only the daemon starts and stops `rcd` (lazily, one per
    endpoint, kept across runs, stopped at idle exit and shutdown). Other
    processes (`--no-daemon`, `history`, `doctor`, …) use its socket
    while it answers `rc/noop` and plain rclone otherwise; they never
    start one. A leftover answering socket from an earlier daemon is told
    to `core/quit` before a new `rcd` starts; stdout/stderr are
    discarded.
  - *Credentials (F8).* `rcd` reads its `--config` once, keeps the
    credentials in memory and writes refreshed tokens back, with no
    reload call. With a private copy it therefore holds
    `rclone-credentials.lock` shared for its whole lifetime: the daemon
    takes the lock and the `rcd` child inherits the locked descriptor,
    so the lock ends exactly when `rcd` exits, even if the daemon dies.
    An import or drain (run start/end, the daemon's watch, runtime
    cleanup and shutdown) stops the daemon's `rcd` first; it restarts on
    the next call if credentials remain. A missing copy starts no `rcd`.
  - *Failures.* Decided conservatively in the unattended run of
    2026-11-04. Every operation runs as an `_async` job polled with
    `job/status` and limited by the endpoint's `timeout`. A timed-out
    command is killed, but a job keeps running in the server, so on
    timeout the job is asked to stop (`job/stop`) and awaited for 5 s;
    if it is still running the daemon stops its `rcd` (another process
    sends `core/quit`), so no write can land after the run has moved on
    to re-check the target. The same is done when an answer is lost
    (the server hangs, breaks off or answers unreadably), and the server
    is stopped at once when that hides the job's number. The call then
    fails like a timed-out command. A failure after a request was sent raises exactly the
    exceptions of a failed rclone command (`object not found` and
    `directory not found` count as missing, like exit statuses 3/4; an
    unknown method's 404 does not), so the existing retry and restart
    rules apply and the operation is never repeated as a command. Only
    when the socket could not be reached, so nothing was requested, does
    the call run as a command instead.
- **Cloud reach check** (since 0.5.0:
  `reach.py`, `RcloneEndpoint._ensure_reachable`; PLAN "Proposed
  improvements" 11). Offline, rclone retries until the
  endpoint `timeout` (30 s), longer than `prestart_timeout` (20 s), so
  KeePassXC starts before the pre-sync knows the cloud is unreachable
  and the launch warning never appears (owner report of 2026-11-05). A
  check of a few seconds before a run's first rclone call settles the
  clearly offline case early.
  - *Only a shortcut to "unreachable".* A failed check skips the
    endpoint for this run exactly as an unreachable probe does
    (`EndpointUnavailable`, skipped and not queued, the same launch
    warning and notifications). A passing check decides nothing: the
    filtered listing and every later call run as today, and their
    failures count as before. Availability is still the rclone probe
    itself (configuration chapter), never a ping.
  - *Steps,* within `reach_timeout` (default 3 s) in all. 1. Ask
    NetworkManager for its `Connectivity` property (`busctl --system
    get-property`, at most 1 s), without calling `CheckConnectivity`:
    only `portal` fails ("captive portal"), since a TCP connection can
    succeed through a portal. `none` is not trusted: NetworkManager
    reports it also when it does not manage a working connection
    (manual interface, tether), and a truly offline connection fails
    at once in step 2 anyway. 2. Open a TCP connection to the target:
    resolve it (in a helper thread, since `getaddrinfo` cannot be timed
    out) and connect to up to six addresses at once, so a dead IPv6
    route cannot use up the time IPv4 needs; any accepting address
    passes. Nothing is sent, and the sockets are closed at once.
  - *Target.* `reach_check` on the endpoint: `"auto"` (default),
    `false` (no check) or `"HOST:PORT"`. `auto` takes the remote's type
    and only non-secret keys (`type`, `remote`, `provider`, `region`,
    `endpoint`, `url`, `host`, `port`) from the rclone config the
    endpoint already uses (its private copy or `rclone_config`, else
    rclone's own lookup: `RCLONE_CONFIG`, `$XDG_CONFIG_HOME` or
    `~/.config` `rclone/rclone.conf`, `~/.rclone.conf`), with
    `RCLONE_CONFIG_NAME_KEY` variables overriding it as in rclone;
    tokens are never read into the result or logged, and an encrypted
    config gives no target. Known types: `drive` → `www.googleapis.com:443`,
    `onedrive` → `graph.microsoft.com:443`, `dropbox` →
    `api.dropboxapi.com:443`, `box` → `api.box.com:443`; `s3`, `webdav`,
    `sftp` and `ftp` take their host and port from `endpoint`, `url` or
    `host`/`port` (AWS `s3` without `endpoint`:
    `s3.REGION.amazonaws.com:443`, `.com.cn` in China); wrappers (`crypt`, `alias`,
    `chunker`, `compress`, `hasher`) follow `remote`, at most four
    levels. A remote with several upstreams (`union`, `combine`), an
    `sftp`, `ftp` or `webdav` remote with `ssh`, `socks_proxy`,
    `http_proxy` or `unix_socket` set (its server need not answer here), an
    unknown type or an unreadable config has no target: step 2 is
    skipped (logged once per daemon) and the run behaves as today.
  - *Proxies.* rclone, like any Go program, honours only
    `HTTPS_PROXY`/`HTTP_PROXY` (either case) and `NO_PROXY`, and only
    for HTTP APIs (not `ALL_PROXY`, not SFTP/FTP). When the environment
    rclone runs with sets the matching variable and `NO_PROXY` (`*`, a
    host, a domain suffix or an address range) does not exclude the
    target, step 2 connects to the proxy's host and port instead.
    Loopback targets never use it. `RCLONE_HTTP_PROXY` replaces these
    variables and has no exceptions (all checked with rclone 1.75.2).
    An explicit
    `reach_check` is used as given.
  - *Scope.* Once per run and endpoint, before its first call. The
    verdict holds for that run only (a restart in the run reuses it);
    the next run checks again. Online, it costs one TCP handshake.
  - *Wrong verdicts.* A blocked or filtered check while rclone works
    would hide the cloud on every run, so `doctor` runs the check and
    the real probe and reports "reach check fails but rclone reaches
    the cloud: set `reach_check`". Each failure is logged with its
    reason ("cloud: not reachable (reach check: connect to
    www.googleapis.com:443 timed out after 3 s); skipped").
  - *After a timeout* (since 0.5.0). The first
    rclone call of a run that times out (command or rcd request) makes
    the endpoint unavailable for the rest of that run: later calls,
    including pre- and post-write re-checks, fail at once without
    running rclone, so a cloud that hangs costs one `timeout` per run
    instead of one per call (the history load and the database listing
    each waited 30 s before). Other failures (an exit status, a missing
    object, an rcd error) stay per call. `begin_run` clears it, and so
    does `end_run`, which also runs when a run pauses for a question,
    so a resumed run tries again. Skipping a re-check after a timed-out
    write is safe: the copy stays unverified for this run, and the next
    run classifies whatever landed by its content.
- **`~/bin/keepass`**: thin wrapper over `kp-sync run --app keepassxc`
  (`--legacy` selects `keepass-legacy`), keeping the name existing
  launchers use. The desktop menu entry and autostart call `kp-sync run`
  too (see "Applications").
- **Relay (Windows)**: replaced the external kp-access package, whose
  glue was removed (`[access_owners]` is ignored with a warning for one
  release; migration in the relay chapter); the whole design is in the
  [relay chapter](relay.md). Its laptop server validates every request
  against the configured database name and its temporary siblings and
  sends the daemon's **access operations** (the `access-op` request; a
  name that never changes), each a short client request:
  - `BEGIN`: take the access lease, which makes the daemon create
    `staging/` and copy the hub there; `END`: release it (post-sync, then
    `staging/` is removed). `BEGIN` and `END` bracket the whole relay
    run, which may last days; when the lease expires for lack of
    requests (`access_lease_ttl`), `staging/` stays and the next
    operation takes the lease again (with a sync first). If `BEGIN`
    fails, the relay serves nothing rather than the hub or an old file.
    `END` reacquires an expired lease before post-sync so staged changes
    are included. Unfinished uploads/transit retain staging and report an
    error. Upload creation and final post-sync/cleanup share
    `access-op.lock`; the client releases it before sending its daemon
    request.
  - `GET`: serve the staged file. Before that, if the staged copy is
    `stale` (unchanged since its last sync but behind the hub), ask the
    daemon to refresh it, waiting at most a few seconds; past that, serve
    it as it is. A `changed` staged copy (an upload not yet synced) is
    never overwritten.
  - `PUT`, `DELETE`, `MOVE`: only for an authenticated user; re-validate
    the path (it must stay inside `staging/`; the daemon validates it
    again), apply the operation, and when the result is the database,
    check its KDBX signature and send a sync request without waiting. It
    must return quickly; a merge it causes is asked on the desktop or
    left pending. KeePass saves to a URL as `PUT pass.kdbx.tmp`,
    `DELETE pass.kdbx`, `MOVE pass.kdbx.tmp -> pass.kdbx`: while the
    staged database is absent after such a `DELETE`, the staged copy is
    *in transit* (neither `missing` nor a target, and `GET` is refused),
    and the sync is requested only after the `MOVE`. A transit not
    completed within a minute is reported and the copy is then treated
    as `missing` (its record unchanged).
  The staged copy is a `session` endpoint registered by `BEGIN`.
- **Remote hosts (sshfs)**: need only `sshfs` on the remote side, as
  today. Unlike `kp-ssh-access.sh` (`ssh -A` and a full login back to the
  laptop, which lets the remote reach the whole home directory and use
  the forwarded agent), the remote is confined to the staged copy:
  - `kp-sync session` creates a per-session ed25519 key as
    `sessions/<id>.key` (outside the exported directory, never on disk), sends the private key over the ssh
    connection to a 0600 file in the remote's `$XDG_RUNTIME_DIR` (or
    `/dev/shm`), used by sshfs with `IdentityFile` and removed at exit,
    and opens ssh without `-A`;
  - the remote reaches the laptop's system sshd through the reverse
    tunnel, as today; `sshd_config` is not changed. The remote gets the
    laptop's ed25519 host public key as its `UserKnownHostsFile` entry
    for the tunnel port (so sshfs runs with `StrictHostKeyChecking=yes`).
    (A per-session sshd run as the user was prototyped and works, but was
    rejected as harder to maintain: its own config, host key and port per
    session, and re-validation on every OpenSSH upgrade.)
  - the session key is added to `~/.ssh/authorized_keys` as one line,
    `restrict,from="127.0.0.1,::1",expiry-time="YYYYMMDDHHMM",command="/ABS/PATH/kp-sync --profile PROFILE sftp-serve ID" ssh-ed25519 … kp-sync-session-PROFILE-ID`.
    The command uses the absolute path of the installed `kp-sync`
    (`~/.venvs/tools/bin/kp-sync`, expanded), since sshd runs it with the
    system `PATH`, and names the profile.
    `restrict` disables forwarding, agent, X11, pty and `~/.ssh/rc`
    whatever `sshd_config` allows; `from=` admits only connections
    arriving through the tunnel; `expiry-time` (default `session_key_ttl`
    = 24 h, rewritten an hour before expiry while the session lasts)
    makes a leftover line useless even if nothing removes it. It is
    written in the system's time zone, as sshd reads it, whatever `TZ`
    says, and rounded up to a minute; `sftp-serve` checks the exact time. The line
    holds only a public key; this is the one sanctioned write to
    permanent storage outside the exceptions in "Goals".
  - `authorized_keys` is edited copy-edit-move, never in place: take an
    flock on `$XDG_RUNTIME_DIR/kp-sync-authorized_keys.lock` (shared by
    all profiles); refuse if the file is a symlink, not a regular file,
    not owned by the user or group/other-writable; read it, keep every
    line that is not a `kp-sync-session-*` line byte for byte, add or
    drop only our lines; write `~/.ssh/.authorized_keys.kp-sync.tmp`
    (0600) and fsync it; check that the result differs from the original
    only in our lines; re-stat the original (inode, size, mtime) and
    start again if it changed meanwhile (another editor); then
    `os.replace` and fsync `~/.ssh`. A missing file is created 0600 (and
    `~/.ssh` 0700).
  - lines are removed at session end. A session that ends without its
    client finishing (client crash, killed terminal) ends its lease when
    the connection closes (unless the daemon itself restarted, see
    "Daemon and leases"): the daemon stops the session's ssh process if
    it survived (pid in `sessions/<id>.json`, so the remote can no longer
    write), runs the post-sync as for any lease, then removes the line
    and `sessions/<id>*`. At daemon start
    and on every edit, `kp-sync-session-PROFILE-*` lines of sessions that
    are not live (no `sessions/<id>.json` with a running owner, e.g.
    after a reboot) or that have expired are dropped.
  - `kp-sync sftp-serve ID` refuses unless session `ID` of this profile
    is live, then runs `sftp-server -d /export` (with `-R` for `ro`
    sessions, so read-only is enforced locally) under
    `bwrap --unshare-all --die-with-parent --new-session --clearenv`
    with only `/usr` read-only (plus the `/lib`, `/lib64`, `/bin`
    symlinks), `--dev /dev`, `--tmpfs /tmp`, `sessions/<id>/` bound at
    `/export`, and a one-line `/etc/passwd` and `/etc/group` passed with
    `--ro-bind-data` (no files; `sftp-server` exits with "No user found
    for uid" without them); no `/proc`. sshd starts it through the
    user's shell (`bash -c`, which sources `~/.bashrc` when run by
    sshd): anything that prints to stdout there breaks sftp, which the
    `doctor` self-test catches.
    Without `bwrap`, `session` refuses unless `--unconfined` is given
    (today's behaviour, with a warning).
  Prototyped with OpenSSH 8.9 and bubblewrap 0.6.1 (unprivileged user
  namespaces enabled), against an sshd as permissive as the system one
  (forwarding allowed, sftp subsystem defined), with this machine's
  `~/.bashrc`: sshfs mount, read, write and a rename-over save work; `/`
  shows only the sandbox (no `/home`, `/run` or `/proc`); writes to
  `/usr` fail and writes to `/etc` or `/tmp` land in the sandbox's tmpfs
  and vanish; shell commands only reach `sftp-server`; ptys, `-L` and
  `-R` forwarding are refused; an expired line and a line whose `from=`
  does not match are "Refused by key options". On upgrades, AppArmor's
  user-namespace restriction (Ubuntu 24.04+) may affect `bwrap`; the
  `doctor` self-test catches it.
  The remote side can of course read the database and key file it is
  given; this only stops it from reaching anything else.
  `doctor --self-test` uses a separate `diagnostics/sessions/` namespace:
  an expiring live-owner record, synthetic random challenge and temporary
  SSH key, never a database or key-file copy. Its forced command uses the
  internal `sftp-serve --diagnostic` selector with the same confinement and
  liveness checks. Key sweeps preserve live diagnostic keys, but the daemon
  and engine never discover these exports as database endpoints. A failed
  or timed-out round trip still revokes its key and cleans runtime files;
  if revocation itself fails, report failure and keep the record until expiry.
  The remote decides what its directory holds, so kp-sync never follows
  a symbolic link there: a copy that is not a regular file is treated as
  missing. When the post-sync could not read the copy but files other
  than the key file are left (an interrupted save), the session is kept
  and the message names them; it ends once they are removed. A session
  whose ssh never started and whose copy is untouched is removed without
  a post-sync. A key that cannot be renewed is tried again; it never ends
  the ssh session.
  With `-w` the remote side edits the
  staged copy in place; with `ro` the staged copy is never a source. While
  a session is open its lease keeps the daemon syncing, so its staged copy
  is updated like any other target during normal daemon syncs; at session
  exit the post-sync picks
  up remote edits. A remote KeePassXC reading the staged copy over sshfs
  is not notified of updates; with `-w` its saves are therefore checked
  as foreign changes.
  Logout reports access/remote cleanup first, then that final
  synchronization is in progress. It reports successful completion only
  after the staged copy and session record have been safely removed;
  an incomplete post-sync explicitly reports retention for daemon retry.
  Successful cleanup also retires the disposable copy identity through
  the crash-recoverable shared-history procedure in "Baseline store".
  A disconnected or expired owner alone is not proof of successful
  synchronization. This applies to normal client completion and daemon
  recovery of dead clients, including named SSH sessions.
  `kp-sync end-session ID` ends one session from outside: a live owner
  (pid and start time match the record) receives `SIGTERM` and takes the
  normal stop path above; a gone owner's recorded ssh is stopped and its
  key line withdrawn at once, and the record stays for that recovery.
- **Named remote services**: a `[ssh_sessions.NAME]` entry starts the same
  confined session lifecycle as `kp-sync session`, but under a transient
  systemd user service with no terminal attached. Its SSH stdin pipe remains
  open while the service owns the mount and lease; terminal output from the
  remote shell is discarded. Stop signals the owner so it can close SSH,
  revoke access, and post-sync. `[relays.NAME]` starts `relay-serve` in a
  separate transient unit (relay chapter). Both expose kp-sync lifecycle
  and error messages in the systemd user journal, but do not install
  permanent service templates or alter the daemon.
- **Other machines running `kp-sync`** (e.g. a second laptop): their own
  profile and daemon (`kp-sync service install daemon`, then
  `kp-sync service enable daemon --now`), their own udevmon
  `keydisk` actions calling `attach` / `detach`, KeePassXC through the
  wrapper. See "Machines and pendrives".
- **Phones and other devices**: reach the database only through Google Drive,
  so their edits appear as a cloud change, checked as a foreign change
  (see "Foreign changes" in the sync algorithm) so that a save from an old
  offline cache cannot revert newer edits or bring deleted entries back.
