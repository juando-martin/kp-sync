# Relay: Windows access through an intermediary

The relay makes the database available to a Windows KeePass ("Open
URL") through HTTPS, and the key file through a file share on an
intermediary host, for a limited time, **without installing anything on
the intermediary** and with TLS ending on the laptop. The laptop
(dynamic address, behind NAT) reaches the intermediary only by SSH. It
replaces the external `kp-access` package (`kp-access-owner` +
`kp-access-server`); kp-sync's integration with it is removed in the
same release (see "Migration from kp-access").

Terms: **the relay** is the feature (`kp-sync relay …`,
`[relays.NAME]`); **the relay program** is the standard-library Python
program sent to the intermediary each session; **the laptop server** is
`kp-sync relay-serve NAME`. **kp-access glue** was what existed only to
talk to kp-access (`access_op.py` and its `access-op` command, the
`access-owner` service, `[access_owners]`, the kp-access `doctor` check),
removed in P6; **the access core** is
kp-sync's own daemon-side access machinery (`access_ops.py`,
`endpoints/access.py`, the daemon's `access-op` request, the access lease,
staging, upload promotion and END cleanup).

## Decisions

Owner decisions of 2026-12-03 and 2026-12-09.

- **Replacement**: kp-access is deprecated and removed in the release that
  ships the relay; no release carries both. The glue is removed on the
  relay's branch, which is merged and released only after the relay
  passes live acceptance with a real Windows KeePass (owner,
  2026-12-10); until then a machine that uses kp-access stays on the
  previous release.
- **No kp-access code** is used. kp-access is read only to understand its
  behaviour and file formats; compatibility with its data files
  (`users.ini`, certificate and key) comes from implementing the formats.
- **Independent of the glue, reusing the core**: the relay never imported
  nor changed the glue, so the old path stayed as it was until it was
  deleted. It reuses the access core unchanged through the daemon
  protocol, with one backward-compatible addition: `DaemonRefused`, a
  `ClientError` subclass in `daemon/client.py` for the daemon's error
  reply. With the glue gone, the core's **code** and wording no longer
  say kp-access (P7): the strings of "Names that never change" keep their
  values for good, each defined once in `access_names.py` (a test pins
  them). The modules keep their names (`access_ops.py`,
  `endpoints/access.py`), which match the `[access]` table and the
  `access-op` request; the daemon's debug-line forwarding is "forward",
  so "relay" names only this feature.
- **Names**: service resource `relay`, configuration table
  `[relays.NAME]`, package `kp_sync.relay`, commands `kp-sync relay …`
  and the hidden `relay-serve`.
- **Laptop storage**: the TLS certificate and key and the users file live
  in `~/.config/kp-sync/relay/` (directory 0700, files 0600); never
  database, key-file or password bytes. This is one of the exceptions
  listed in the architecture chapter's Goals.
- **Requests without credentials** are allowed through a desktop
  approval dialog (`anonymous_get = "ask"`, default) or refused
  (`"deny"`).
- **Plain HTTP is off by default** (`http_port = 0`) and opt-in: over
  HTTP the encrypted database crosses the LAN in clear and, with an
  unencrypted file share, so does the key file. When enabled, no
  credentials are ever checked, accepted or solicited over it.
- **Allow-list**: IP and host-name patterns as kp-access users know them;
  host names only by forward-confirmed reverse DNS.
- **Remote Python**: 3.7 or newer, nothing else (`remote_python`, default
  `python3`; when it is missing or too old, the relay and `relay check`
  name that setting).
- **Remote forward socket**: `/tmp/kp-sync-relay-<32 hex>.sock`, created
  by sshd (its `StreamLocalBindMask`, default 0600), verified and unlinked
  by the relay program.

## Why the relay program exists

A plain `ssh -R` forward of a local web server keeps the merits (TLS ends
on the laptop, so the intermediary neither holds the TLS key nor sees
Basic-auth passwords; nothing installed remotely; no subprocess bridge;
kp-sync's own configuration and dialogs), but on its own it fails:

| Problem of a plain `ssh -R` | Answer |
|---|---|
| sshd's default `GatewayPorts no` binds remote forwards to loopback, unreachable from the Windows PC | The relay program listens on the LAN address |
| The client address is lost | The relay program prepends a PROXY v1 line |
| The key file outlives a laptop that sleeps or loses the network | The relay program owns the key file's lifetime |
| A loopback forward is open to every local user of the intermediary | The forward is a 0600 unix socket owned by the user |
| Stale forwards after the laptop vanishes | Heartbeat loss ends the relay program within 35 s; a reconnect supersedes it at once |

Rejected: keeping kp-access (TLS key and passwords on the intermediary);
the key file over WebDAV UNC (the WebClient cache would likely keep it on
the Windows disk); overlay networks or internet tunnels (approval on a
managed PC, or exposure); a KeePass key-provider plugin (installation on
Windows); an in-process SSH library reading the forwarded-tcpip
originator (needs `GatewayPorts`; heavy dependency).

## Architecture and trust

```
Windows KeePass --HTTPS--> relay program (intermediary, python3 stdlib):
     |                       allow-list, PROXY v1 line, splice to the
     +--file share--> key    forward socket; writes and shreds the key file
                                 |  sshd -R unix-socket forward
                                 v
laptop: kp-sync relay-serve NAME on $RUN/relay/http.sock
        PROXY parse, TLS, HTTP, credentials, approval dialog, key delivery
        -> daemon "access-op" requests -> staged database ($RUN/staging/)
```

One SSH connection per session carries the forward and the control
channel (the remote command's stdin/stdout). The intermediary is less
trusted: it sees ciphertext (with HTTPS), client addresses and the key
file for at most `key_wait` seconds. It cannot approve anything, but it
can forge the reported client address (see "Approval and credentials").
The daemon, engine, staging rules, transit handling and the `access-op`
protocol are not changed.

## Laptop server

`relay-serve` runs in the foreground as a transient user unit started by
`kp-sync service start relay NAME`; it is not part of the daemon, which
stays free of network listeners and Qt.

### Lifecycle

1. Take `relay.lock` (flock, non-blocking) in the profile's run
   directory; refuse if held. Also refuse while an `access-owner` unit of
   the profile is active (an older release's kp-access owner: upgrades
   refuse while one runs, but an installation by other means could leave
   one): both would share the one access lease, and either END could
   clean up the other's staging. The check is inside `relay-serve`, so a
   direct start cannot bypass it.
2. Check configuration, TLS context and users file (with HTTPS; users
   file not group/other-writable) and the key file (readable, at most
   512 KiB). Failures exit 1 with an `ERROR:` line. Only a key file that
   comes with a key drive and is away is no failure: the relay **waits**
   for it, looking every 2 s, until it is there or a stop signal comes
   (exit 0). It holds `relay.lock` but no lease and asks the daemon
   nothing, so ejecting and the idle exit are as without it. Logged at
   once, notified once after 60 s: at login the drive often takes a few
   seconds. "Waiting" is an active unit without its `http.sock`, which a
   start removes first, and with the key file away (`relay/waiting.py`);
   `service status` and the Relays page say so. A key file once read is
   kept until the relay ends, also without the drive.
3. **BEGIN** (daemon `access-op`); failure exits 1 and nothing listens.
   While the daemon refuses it because the previous relay's END cleanup
   is still being retired (a restart right after a stop), BEGIN is
   retried every 2 s for up to 60 s, logged once (the daemon logs that
   refusal as `INFO:`, not `ERROR:`). With a key file that comes with a
   drive, a BEGIN refused only for unreached copies is retried likewise,
   every 5 s: the drive's cloud credentials may arrive after the key
   file. If the drive left meanwhile, the relay waits again (step 2).
4. Create `$RUN/relay/` (0700), bind `http.sock` there, serve.
5. Keep the SSH connection (below) until a stop signal.
6. **Stopping** (SIGTERM, SIGINT, SIGHUP): stop reconnecting. KeePass
   saves with three requests on three connections (`PUT name.tmp`,
   `DELETE name`, `MOVE name.tmp → name`), so the listeners stay open:
   new GETs get 503 ("relay is stopping"), PUT/DELETE/MOVE are still
   served. Wait until no request is in progress and no save is
   unfinished (no staged upload, no in-transit marker), at most 60 s.
   Then send `bye`, wait up to 10 s for ssh (then terminate it), **END**
   (only if BEGIN succeeded; its error is logged), remove `http.sock`,
   exit 0. A save cut between DELETE and MOVE is completed first (below);
   other unfinished uploads are left to END, which retains and names them.
   Files of a request that a killed relay or daemon cut short
   (`.kp-sync-upload-*`, the daemon's own staging temporaries) belong to
   nobody and would make every END refuse: the next start clears them
   under `access-op.lock`, before completing a cut save, and backs up an
   upload that is a complete database.

Unit properties: those of the named SSH services (`Type=exec`,
`KillMode=mixed`, output to the journal), except `TimeoutStopSec` = 60 +
10 + `[ui].dialog_timeout` + 30 (computed at `service start`; never
infinite, which would let a hung END block logout) and `After=` the
profile's daemon unit, so systemd stops the relay first and END can still
reach the daemon.

### Starting at login (PLAN 39)

A relay is a transient unit, so it is gone after a logout or reboot
(without lingering, the user manager stops it with the session, as
before). `autostart = true` in `[relays.NAME]` (default false; a
checkbox in the Relays page's form) asks for it to be started again
when the user's desktop session starts; other relays are never started
by this.

- **Hook: an XDG autostart entry**, not a unit `WantedBy=
  graphical-session.target`: several desktops (Cinnamon among them)
  never activate that target, while every XDG desktop runs
  `~/.config/autostart`. The entry is per user and per profile,
  `kp-sync-relays-PROFILE.desktop` (`kp-sync-relays.desktop` for the
  default profile; `Hidden`/`NoDisplay` kept off so desktop settings
  can switch it off; saving or removing a relay in the window leaves it
  off unless a relay was just marked `autostart`, while `service install
  relays` turns it on again), and runs `kp-sync [--profile P | --config PATH]
  relay autostart`. Naming and marking follow the window's entries
  ("Desktop entries and icon" in the GUI chapter). It is separate from PLAN 38's window entry, so
  either can exist alone.
- **`kp-sync relay autostart`** starts, through the same path as
  `service start relay NAME`, each relay with `autostart = true` whose
  unit is not active (a second login session, or a lingering manager
  that kept it, starts nothing twice), logs each start or refusal
  (`INFO:`/`ERROR:` to the journal through the session's stderr), and
  exits 0 unless a start failed. Without such relays it does nothing.
- **The entry follows the profile**: written (atomically, private to
  the user, the executable resolved as for session commands) while at least one relay has
  `autostart = true`, removed when none has. The Relays page does both
  when it saves or removes a relay; `kp-sync service install relays`
  does the same for a hand-edited profile; `doctor` reports
  `relay:autostart` when the entry and the profile disagree, with that
  command as the fix. `service uninstall relays` removes it;
  `--desktop`'s KeePassXC entries are never touched.
- **When ssh cannot connect at that moment** (no network yet, an agent
  whose key is still locked: ssh runs with `BatchMode=yes`, so it fails
  rather than asks), the channel retries as it always does (5 s to
  60 s backoff). If a relay has not connected within 5 minutes of
  starting, or of losing its connection, it shows one desktop
  notification (the relay's notice, as for an interrupted save: never a
  dialog) with the host and ssh's last error line, and logs it; it
  goes on retrying, and notifies again only after it has connected
  once more. This applies to every relay, not only autostarted ones.

Two behaviours of the access core, kept from kp-access's owner:
- The access lease lasts `access_lease_ttl` from the last operation. An
  idle relay outlives it; the next GET takes a new lease and pre-syncs
  first, so Windows gets fresh data, but a pending decision or incomplete
  pre-sync refuses that GET with the daemon's reason. Because the lease
  can expire under a running relay, `upgrade` and `post-install` check
  running relays (a held `relay.lock`), not only leases. PUT, DELETE and
  MOVE never wait for a pre-sync nor depend on its result: KeePass has
  deleted the old file when it asks for the MOVE, so a refusal while the
  cloud is out of reach would lose the save. A new lease then syncs in
  the background.
- The access lease's in-transit marker covers a save between DELETE and
  MOVE for a minute; GETs are refused meanwhile.

**A save interrupted between DELETE and MOVE is completed, never
hidden** (owner, 2026-12-09). KeePass deletes the old file only after its
PUT of the temporary name succeeded, so the upload is the complete new
save and the missing MOVE is its intended end. Refilling the staged copy
from the hub instead would serve an older version while the newer save
sits in the upload, and a later save would replace it, leaving it only
in a runtime backup lost at logout. So:
1. While the relay runs: when a DELETE of the database by an
   authenticated user is not followed by a MOVE onto it within the
   transit window, or before stopping, the relay sends that MOVE itself
   (from the upload that user last PUT, as that user). The daemon
   inspects it as for any MOVE onto the database, and the sync treats it
   as any Windows save (foreign-change and merge safeguards). The relay
   logs `INFO:` and shows a desktop notification (never a dialog it
   waits on, which would hold up its loop and its stop): "completed an
   interrupted save from PEER".
2. At start, before BEGIN: if the staging directory holds no database but
   an upload whose name is the database's temporary sibling, the relay
   sends the MOVE first (as user `relay-recovery`) and then BEGIN. A plain
   BEGIN would refill the database from the hub.
3. When the MOVE is refused (the upload is not a valid KDBX, or anything
   else) the relay changes nothing: at start it refuses to start; while
   running it refuses GETs. Its `ERROR:` names the file and the recovery
   (`kp-sync restore --merge --file PATH`, then remove the file). The
   upload is never overwritten, refilled over or removed by the relay.

### SSH connection

Each attempt runs (no shell; through `log.logged`)

```
ssh -T -o BatchMode=yes -o ExitOnForwardFailure=yes
    -o ServerAliveInterval=15 -o ServerAliveCountMax=3
    -o ControlPath=none -o ForwardAgent=no -o ForwardX11=no
    -R <remote socket>:<local http.sock>
    -- <host> "<remote_python> -c 'eval(input())'"
```

with a fresh random remote socket name. `ControlPath=none` keeps the
forward and keep-alives on this connection even if the user's ssh
configuration multiplexes the host; configured `RemoteForward`/
`LocalForward` lines still apply, and one that fails stops the attempt.
ssh's stderr is re-logged line by line (`INFO:`/`ERROR:` kept, others
`ERROR:`, prefixed `relay NAME:`). The laptop sends the relay program
(see "Bootstrap"), then `config`, and waits up to 15 s for `listening`;
from then a heartbeat goes every 10 s.

When ssh exits or the channel ends: back off 5, 10, 20, 40, 60, 60 … s
(reset after 5 minutes running) and reconnect, naming the previous relay
program in `supersedes`. Bind errors and `key-busy` are retried the same
way; after 120 s of bind errors one `ERROR:` names the taken port.
Errors that cannot heal stop the service (exit 1, after END): a remote
Python too old to compile the program, `config` rejected, or `key`
(`key_dir` not a directory of ours).

### HTTP server

A threading unix-socket server with an HTTP/1.0 request handler
(`Connection: close`, `server_version = "kp-sync"`). It does not answer
`Expect: 100-continue`, so .NET sends a PUT body after about 350 ms;
expected, not a fault.

Per connection, in its worker thread:
1. Read the PROXY v1 line (at most 107 bytes, `\r\n`, within 5 s):
   `PROXY TCP4|TCP6 <src> <dst> <sport> <dport>`. Addresses must parse in
   the named family, ports 0–65535, and `dport` must be one the current
   relay program reported in `listening`. From then on only the canonical
   form of `src` is used (dialog, logs, daemon `peer_address`). Anything
   else closes the connection (`ERROR:` at most once a minute).
2. The HTTPS port wraps the socket in TLS (1.2 or newer, 10 s handshake
   timeout); the HTTP port stays plain.
3. Reading the request has a 30 s timeout; the operation itself (dialog,
   daemon pre-sync) is not bounded by it.

The allow-list is enforced only by the relay program: whatever could
bypass it could also forge the PROXY source, so a second check on the
laptop adds nothing.

Methods `GET`, `PUT`, `DELETE`, `MOVE`; others 501. The operation part
of every request (approval, daemon request, key delivery) runs under one
operation lock, one request at a time; TLS handshakes and body reads
happen outside it.

Paths: the `urlsplit` path, percent-decoded, `posixpath.normpath`. GET
requires `[access].db_path` exactly, else 404. MOVE's `Destination`
(absolute URI or path) is reduced to its path the same way; its scheme
and authority are ignored. PUT/DELETE/MOVE paths must lie in the
database's directory, else 404; `access_ops` then applies its stricter
rule (the database or its `name.*` siblings).

Responses: `200` database (`application/octet-stream`, no-cache
headers); `204` PUT/DELETE/MOVE done; `408` an upload that stopped; `401` with `WWW-Authenticate:
Basic realm="kp-sync"` (HTTPS only, below); `403` with a text reason;
`429` "too many failed logins; retry in N s"; `400`, `411`, `413`
(`max_put_bytes`); `502` daemon unreachable, a lost or never-received
daemon result, a protocol failure or an unreadable staged file; `503`
key not placed, or a new GET while stopping.

Daemon errors: the daemon turns every refusal (upload in transit,
pre-sync pending, staged database missing, unfinished uploads, no
authenticated user, `db_path` mismatch) into an error reply, which the
client raises as `DaemonRefused` → 403 with its message, like a local
`AccessOperationError`. Any other `ClientError` (including
`DaemonUnavailable`, a lost connection or a daemon that did not start)
→ 502: a lost result may have been applied, and KeePass reports an error
for the user to retry.

### Approval and credentials

**Users file**: one `username:pbkdf2_sha256$iterations$salt_hex$hash_hex`
per line (PBKDF2-HMAC-SHA256, 200,000 iterations for new entries; `#`
comments), the format of kp-access's `users.ini`, so a migrated file
works as is: user names follow kp-access's rules (not empty, at most 256
characters, no `:`, control characters or line separators, no
surrounding spaces, not
starting with `#`), so `DOMAIN\user` or names with spaces load; logs
show a client's name only when it is valid. Hashes are compared in constant time. Passwords are never
logged; failed checks log the user name only.

**Plain HTTP** (only when enabled): a request with `Authorization` is
refused with 403 ("credentials are not accepted over HTTP; use HTTPS")
before any check, logged with the peer and user name only and a
recommendation to change that password. No 401 is ever sent over HTTP;
PUT/DELETE/MOVE are always 403. HTTP serves only GETs approved by the
dialog or the re-approval window.

**The dialog's peer** is the address the intermediary reports. A process
running as the intermediary user can connect to the forward socket and
name any address: it can make the dialog show the user's own PC, and
with `reapprove_window > 0` claim an address approved within the window
and get the database and key without a dialog. Hence `reapprove_window`
defaults to 0 and its documentation says so; the dialog reads "Allow
{peer} (address reported by the intermediary) to open the KeePass
database? (relay NAME)", shows the canonical address only, and its text
is escaped for the backend (zenity interprets Pango markup).

**Rate limits**, per peer and global (a forging intermediary can rotate
addresses):
- After a failed credential check the peer is backed off for 1 s,
  doubling up to 60 s, reset by a success or 10 minutes without
  failures; globally failed checks draw from a bucket of 10 per minute.
  Checks run one at a time and look at these limits first, so guesses
  sent together count like others.
  While backed off or the bucket is empty, every request from it gets 429
  without a password check or dialog. The request whose check failed
  gets 403.
- At most one dialog at a time. The check runs before the operation lock,
  under a small state lock: a peer with a request already waiting for or
  in approval, or denied in the last 10 s, gets 403 at once; otherwise
  the request reserves the peer's slot. Globally, after any denial or
  timed-out dialog no anonymous dialog is shown for 10 s, and at most 6
  per 10 minutes. These cooldowns are the only remembered denials.

**GET**, in order:
1. HTTPS with `Authorization: Basic`: valid → approved as that user;
   invalid → logged, back-off, 403, never the dialog (owner,
   2026-12-11: falling through to the dialog let an open with stale
   remembered credentials succeed and only its save fail).
2. Anonymous over HTTPS with `challenge_basic_auth` (default on):
   unless the peer was approved within `reapprove_window`, one 401 per
   (peer, path) per `challenge_window`; later requests fall through.
   KeePass for Windows (.NET) sends the Open URL dialog's credentials
   only after a challenge and ignores credentials in the URL; without
   the challenge it opens anonymously through the dialog and its saves
   fail (Windows acceptance, owner, 2026-12-10). With it, a credentialed
   open is identified and skips the dialog, and wrong credentials fail
   at open (step 1); a client without credentials fails once, and its
   retry within the window reaches the dialog. KeePass reads the file
   twice per open, so without credentials it opens only when
   `reapprove_window` covers the second read; with the defaults KeePass
   needs credentials (Windows acceptance run 2, owner, 2026-12-11,
   kept this over a built-in short reuse).
3. `anonymous_get = "deny"` → 403.
4. A dialog approval of this peer within `reapprove_window` (when > 0)
   → approved; otherwise the dialog, after the rate limits (no display,
   no answer, refusal or error → 403). Credentialed approvals never read
   or write the re-approval cache.
5. Approved: daemon GET, read the staged database into memory, deliver
   the key if the profile has one (`put-key`, wait up to 10 s for
   `key-placed`; failure → 503 and no database bytes; after a timeout
   also `remove-key`), then send the database, outside the operation
   lock: a client that stops reading must not delay another one's save.

**PUT/DELETE/MOVE** need valid credentials over HTTPS and never reach the
dialog. Without `Authorization` they get **401** (KeePass's .NET client
sends credentials only after a challenge); invalid credentials 403 and
back-off. Every 401 is logged (`INFO`, peer and method), so a client
that cannot answer it leaves a trace.

### Daemon requests

`relay/daemon_ops.py` sends the daemon the requests kp-access's bridge
sent:
`access_ops.validate_operation` first; `create_upload` for PUT and
`discard_upload` on any failure; `access-op` with `operation`,
`db_path`, `file_path`, `destination`, `peer_address`,
`identified_user`, `upload_id`, empty fields omitted. Its run directory
is the client's. The one deliberate difference was `ui`: `"none"` when
`[ui].mode` is `"none"`, otherwise `"gui"`, never `"tty"` or `"auto"`
(the unit has no terminal, and `"auto"` becomes `"tty"` when stdin is a
terminal, which would block a `relay-serve` started by hand).

### Names that never change

Persisted, shared between machines or on the wire, read by older
releases and running daemons: they keep their values for good, defined
in `kp_sync/access_names.py`.
- copy and retirement identities `session:kp-access` and
  `session:kp-access:<32 hex>`;
- in `leases.json` the lease kind `access` and name `access:kp-access`;
- `owner_id: "access"` in `session-retirements/` files;
- `access-lifecycle.json` and its identity pattern,
  `access-in-transit.json`, `access-op.lock`;
- backup names derived from the access identity;
- the daemon request `access-op`, its result values `access-begin`,
  `access-get`, `access-put`, `access-delete`, `access-move`,
  `access-end`, and protocol version 1 (the version check is exact, and
  `post-install` talks to the still-running old daemon);
- the `[access]` table and `[daemon] access_lease_ttl`.

## The relay program

`relay/remote.py`: one file, standard library only, no `kp_sync`
imports, sent by the bootstrap and never imported by kp-sync at run time.
Python 3.7: it must parse with `ast.parse(..., feature_version=(3, 7))`,
imports only allow-listed modules and uses only allow-listed attributes
of `socket`, `os`, `shutil`, `subprocess`, `signal` and `fcntl` present in
3.7; multiple context managers are nested `with` statements. Its tests
also run under a `python3.7` when one is installed.

### Start

1. The first control message must be `config` (else exit 2).
2. The forward socket must be a socket owned by the user (retried 0.1 s
   for up to 5 s while missing); `chmod 0600`. Else `error`, exit 2.
3. **Supersede**: if `config` names a previous relay program (`pid`,
   `start_time` from `/proc/PID/stat` field 22) that still runs with that
   start time as the user, send it SIGTERM and wait for it to exit (up to
   5 s); its exit cleanup removes its key and releases the directory
   lock. Without `/proc`, skip.
4. Bind each port on `listen_address` (`SO_REUSEADDR`); after a supersede
   a bind error is retried for up to 5 s. A bind error → `error` code
   `bind`, exit 3, with nothing in `key_dir` touched.
5. With a key file only: create `key_dir` (0700) if missing; it must be a
   real directory (not a symlink) owned by the user, else code `key`,
   exit 2; `chmod 0700`; take `fcntl.flock` on `key_dir/
   .kp-sync-relay.lock` (`O_NOFOLLOW`), retried for up to 5 s; still
   held → code `key-busy`, exit 2. Then sweep. Without a key file the
   program refuses `put-key`.
6. Emit `listening` with the bound ports (in `config` order), `pid`,
   `start_time`, Python version and whether `shred` exists.

### Connections

At most 16 open connections. The peer (IPv4-mapped addresses unmapped)
is matched against `allowed_hosts`: IP-type entries first, without DNS;
otherwise, if there are host-name entries, a reverse lookup whose name
(or alias) counts only if its forward lookup includes the peer's address
(a PTR record is set by whoever controls the reverse zone). Lookups time
out after 3 s and fail closed; results are cached per address for 60 s.
`*.SUFFIX` matches exactly one label, `**.SUFFIX` one or more,
case-insensitively without a trailing dot. No match → close, `rejected`
event (once per peer per minute). The laptop logs it and keeps the last
20 refused addresses per relay for a week in
`RUN_DIR/relay/refusals-NAME.json` (0600; address, last time, count;
anything but a plain IP address is ignored), which the Relays page
lists (PLAN 40). Otherwise connect to the forward
socket, write the PROXY line (for an IPv4-mapped peer both addresses
unmapped and `TCP4`), and copy bytes both ways until the laptop closes.
A client still connected 10 s after that, or one that takes no data for
60 s, is cut off, so that it cannot keep its place.
Payload bytes are never parsed, stored or logged.

### Exit

On control-channel EOF, `bye`, no heartbeat for 35 s, or SIGTERM/SIGINT/
SIGHUP: remove the key file if it is still an inode this program placed
or adopted, close the listeners, unlink the forward socket if it is still
the inode it verified, emit `bye` if possible, exit 0 (1 after an
unexpected exception, with the same cleanup). From the key's removal on,
`put-key` is refused. The program also ends, after an `error`, when a
connection finds the forward socket removed or replaced (a cleaner of
`/tmp`): the laptop then reconnects with a new one. The start exits come
before any key is placed or adopted and remove only the verified forward
socket, which sshd would leave behind.

### Key file

- A renewal (`put-key` with the same bytes, SHA-256 kept in memory, while
  the final path is still its inode) only refreshes the mtime and the
  deadline: no rewrite, so no copy is left unshredded.
- Otherwise any key of ours is removed first, then a temporary
  `.<key_name>.<random>.tmp` is created empty (`O_EXCL`, `O_NOFOLLOW`,
  0600), the **detached cleaner is started** before any key byte is
  written, the bytes are written and synced, and the file is renamed
  over `key_name`.
- The detached cleaner (a separate session, started with `Popen`, never
  `fork` in a threaded program) covers a SIGKILL of the relay program: it
  sleeps until the holding path's `mtime + key_wait + 5` and removes it
  if its mtime has not moved and it is still this delivery's inode. A
  newer delivery has its own cleaner; inode reuse can at worst remove a
  newer key early. A SIGKILL before the cleaner starts leaves only an
  empty temporary file.
- Removal: `shred -u` when available, else overwrite with zeros, sync,
  unlink; always after checking the inode. Reasons `expired`,
  `requested`, `exit`, `sweep`, `replaced`.
- Sweep (under the directory lock): temporary files are removed; a key
  file older than `key_wait` is removed; a younger one is adopted (left by
  a relay program killed with SIGKILL).

## Control channel

JSON lines (UTF-8, at most 1 MiB each; a longer one ends the session) on ssh's stdin/stdout after the
bootstrap, each side writing under one lock; an unknown `op` answers
`error`. No version negotiation: the laptop always sends the program it
speaks.

| Laptop → relay program | Fields |
|---|---|
| `config` | `socket`, `listen_address`, `ports` (HTTPS first, then HTTP), `allowed_hosts`, `key_dir`, `key_name`, `key_wait` (key fields omitted without a key file), `heartbeat_timeout` (35), `max_connections` (16), `supersedes` |
| `put-key` | `id`, `data` (base64) |
| `remove-key`, `heartbeat` (every 10 s), `bye` | |

| Relay program → laptop | Fields |
|---|---|
| `listening` | `ports`, `pid`, `start_time`, `python`, `shred` |
| `key-placed` | `id` |
| `key-removed` | `reason` |
| `rejected` | `peer` (rate-limited) |
| `error` | `message`, optional `id` and `code` (`bind`, `key-busy`: retried; `config`, `key`: fatal) |
| `bye` | |

Key bytes appear only inside `put-key` on the ssh pipe; never in argv,
environment, logs or laptop files. `config` carries no secret.

## Bootstrap

`remote_bootstrap.py` sends a program to `python3 -c 'eval(input())'`
with no round trip and no remote installation:
1. One write: a short ASCII stage-1 line (a Python expression with a
   random 128-bit token and the file name) read by `input()`; the source,
   one line per wire line as `ascii(line)` literals (line ends escaped);
   a terminator line `.`. Stage 1 evaluates and joins the literals; a
   stream cut anywhere raises `SyntaxError` before the token.
2. Stage 1 compiles the text under the given file name and registers it
   in `linecache`, so remote tracebacks show the program's source.
3. Stage 1 writes `kp-bootstrap <token>` after compiling and before
   running the code (in a fresh namespace). It reads the code through the
   same buffered wrapper `input()` uses, and the sender sends nothing more
   until it sees the token.
4. The sender skips output before the token (login noise, up to 64 KiB)
   and stops the partner if the token does not arrive in time; EOF before
   it means Python missing or too old, a cut stream or a crash.
5. Sources are decoded as Python decodes a file (BOM, coding cookie);
   lone surrogates are refused; the source is compiled locally first.
6. Afterwards both sides use binary stdin/stdout.

## Commands, `doctor` and upgrades

Commands and the configuration table are in the configuration chapter.
`kp-sync relay check NAME` is an explicit remote probe (never part of
plain `doctor`): the same ssh command with a real forward to a temporary
path, so a server that forbids unix-socket forwarding is reported as
such, then a probe for Python, `shred`, `/proc`, `key_dir` and its lock,
`/tmp`, and whether each port can be bound. `doctor` checks each relay
locally (configuration, `ssh`/`openssl`, certificate and key, users file,
key file size, the warnings above); `service status relay NAME` shows
the unit, and in a second line why a relay still waits. `upgrade` and `post-install` refuse while any profile's relay
holds its `relay.lock` (read from `/proc/locks`, like the daemon's).

## Safety invariants

Each has a test.
1. Key bytes go only from the key file into `put-key` on the ssh pipe.
2. A key is placed only after an approved GET whose daemon request
   succeeded and whose staged database was read, and only with a key
   file; no database bytes without a placed key.
3. The relay program removes the key on every exit condition, at expiry,
   on `remove-key`, by sweep and on replacement; the detached cleaner
   removes it after SIGKILL; a renewal leaves no unshredded copy.
4. PUT/DELETE/MOVE need valid credentials over HTTPS and never reach the
   dialog.
5. Denials are remembered only by the cooldowns; credentialed approvals
   never populate the re-approval cache; a backed-off peer or an empty
   bucket triggers no password check and no dialog.
6. The laptop listens on no TCP port, only on `http.sock` in a 0700
   directory.
7. The relay program connects only to a forward socket it verified and
   unlinks only that inode.
8. The allow-list is enforced before forwarding, failing closed; the
   laptop accepts only a strictly parsed PROXY line with a reported
   `dport`.
9. TLS key, users file and passwords never leave the laptop.
10. Passwords are never logged; payload is never parsed or logged
    remotely.
11. Paths are validated in the HTTP layer and again in `access_ops` and
    the daemon.
12. One access lifecycle per profile.
13. The relay's daemon requests carry the fields kp-access's bridge sent
    (recorded in a test), plus `ui`.
14. Over plain HTTP no credentials are checked, accepted or solicited.
15. Shutdown never cuts a save, and an interrupted save is completed
    or reported, never hidden by a refill from the hub.
16. The names that never change are never renamed.
17. The relay never asks the daemon for terminal questions.
18. `upgrade`/`post-install` refuse while a relay runs (`relay.lock`; both
    through `use_refusals`).
19. A `put-key` the laptop gave up on is followed by `remove-key`.
20. Dialogs and credential checks are bounded globally.
21. The relay program touches `key_dir` only after binding and locking,
    and removes only key-file inodes it placed or adopted.

## Migration from kp-access

In the release that ships the relay, the glue is gone: `kp-sync
access-op` and the `access-owner` service resource no longer exist.
`[access_owners]` is accepted and ignored with a warning naming this
migration for one release (an unknown table would stop the daemon, sync
and `post-install`); the release after makes it unknown. `doctor`
reports it, and a kp-access `[owner] file-op-cmd` that still runs
`kp-sync`. `upgrade` and `post-install` refuse while a
`kp-sync-access-owner-*` unit of any profile is active.

Steps (`examples/README.md`, "Migration from kp-access"):
1. Before upgrading, stop the owner with the old release:
   `kp-sync service stop access-owner NAME`.
2. Upgrade.
3. Copy kp-access's `users.ini` to `~/.config/kp-sync/relay/users`
   (0700; file 0600).
4. Configure `[relays.NAME]` from `[access_owners.NAME]`'s host and
   kp-access's server options (address, ports, allow-list, key share
   directory and name, key wait), then delete `[access_owners]`. Import
   kp-access's certificate and key (so Windows keeps trusting them) with
   `kp-sync relay cert NAME --import CERT KEY`.
5. `kp-sync relay check NAME`, then `kp-sync service start relay NAME`.
6. Uninstall kp-access on the intermediary and the laptop.
