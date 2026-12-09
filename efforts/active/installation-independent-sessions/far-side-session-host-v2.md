# Far-side Session Host v2: discover by file, trust by handshake, release only on positive proof

Back to the [canonical effort](README.md).

Status: approved, revision 3.12. The open questions in section 18 are
decided. Revision history and the design-review findings are in
Appendix A.
Scope: agent-bridge far-side Session Hosts (CodeSpace and container; mesh
SSH afterwards) and the driver-core Session Host they run.

## 1. Why a re-cut

The far-side work through #15749 tried to prove from outside that a
far-side Host was gone, so the bridge could release a reservation. It built
that proof from Python fragments shipped as strings (the `remote_stop.py`
verdict, observe and load snippets, and the `authority_read.py` read
script) and checked it with four separate reply parsers
(`parse_authority_read`, `parse_stop_verdict`, `parse_probe_output`,
`parse_authority`). Review kept finding new ways for absence, a race, a
redirected directory, a malformed field or a recycled PID to be read as
"gone". About half of all findings had that shape, including most of the
late ones. Each fix added code, and the added code produced the next
round's findings.

The problem is the decision rule, not the individual checks: a negative
observation ("no record", "no process") was allowed to release ownership.
v2 inverts the rule: nothing the bridge fails to see can release anything.
A release needs an affirmative event from a party that knows: the Host
itself, the kernel's boot identity, the pinned container or CodeSpace
runtime, or an exclusive-create fence the bridge itself won on the same
far-side instance.

## 2. Goals, constraints, non-goals

Goals:

- G1. A far-side Host keeps running when the SSH connection, the bridge's
  ControlMaster or the bridge process goes away.
- G2. After a disruption, the bridge rediscovers the live Host from the
  registration files on the target and reconnects to keep managing it.
- G3. A reservation (session lock, container lock or CodeSpace lock) is
  released only on positive proof that the Host and its descendants are
  gone and cannot resume. "Descendants" means processes that stay in the
  Host's process tree; processes handed to another service manager are out
  of scope (O4). Everything else is "pending, retry later". Fail closed.
- G4. No secret appears on any far-side command line or environment, or in
  any far-side log or file.
- G5. Small, independently reviewable PRs. v1 and v2 run side by side behind
  a selector, then the default is cut over, then v1 is retired.

Constraints:

- The Tier-1 files `session_host_connection.py` and `transport.py` keep
  their current call shapes. In particular, `remote_reap.reap_far_side_host
  (rec, endpoint) -> bool` keeps its signature: v2 changes what it decides,
  not how it is called.
- The bundle runs as `python3 -I -S <bundle.pyz>`, so `-m` is unavailable.
  Far-side code runs as launcher subcommands of the verified bundle, as
  `--support-json` does today. No Python is shipped as strings.
- The v2 far side requires Linux (`PR_SET_CHILD_SUBREAPER`, `/proc`).
  `--support-json` advertises v2 only on Linux; elsewhere the bridge uses
  v1 until F7a, then refuses. Windows far sides are a later tier.

Non-goals:

- Stream encryption between the bridge and the Host (see the threat model).
- Changing the local (same-machine) Host's inspection path. It can adopt v2
  later (section 16).
- Hosts for one session on more than one kernel through a shared home on a
  network filesystem. v2 detects a session dir that is not on a
  kernel-local filesystem and refuses to launch there (section 5.3).

## 3. Threat model

Assets: the launch secret, the session's ACP stream, and correct
reservation release. Two Hosts for one session means two writers for that
session's state.

In scope:

- T1. Another uid on the far side. It can connect to any loopback port,
  bind ports the Host has released, read world-readable `/proc` entries,
  create entries in world-writable directories such as `/tmp`, and run
  its own processes. It cannot read 0700 directories or 0600 files owned
  by the bridge's far-side user.
- T2. Observers of far-side process listings, command logs or shell
  history. Anything in a launch command's argv or environment is public.
- T3. Stale, replayed or recycled data: an old registration file, a
  recycled PID or namespace inode, a port now held by an unrelated process,
  or a reply recorded on an earlier connection.
- T4. Alias or address redirection: the transport now reaches a different
  machine or container than the one the Host was launched on.
- T5. Ordinary environmental churn: SSH drops, ControlMaster exit, bridge
  restart, far-side reboot, container restart or recreate, CodeSpace stop
  or rebuild, interrupted writes and partial files.
- T6. Another uid on the bridge machine connecting to the bridge's local
  forward port and trying to authenticate to the Host (credential theft or
  impersonation).
- T7. Shared state directories: a home directory on NFS, or a volume shared
  by sibling containers, so the same session directory is visible from more
  than one kernel or PID namespace. One kernel with several PID namespaces
  is in scope. A session dir on a network filesystem, visible from several
  kernels, is refused (section 5.3).
- T8. Delayed delivery: a launch command still in flight (an orphaned ssh
  or `gh codespace ssh` client left by a crashed bridge) reaches the far
  side after the bridge has already settled that launch.

Out of scope (listed so reviewers can check the boundary, not to wave
findings away):

- O1. Far-side root, or any attacker running as the far-side user. Such an
  attacker can ptrace the Host, read its memory and files, rewrite or
  delete the bridge's far-side directory, and edit shell startup files.
- O2. A compromised bridge machine or bridge user.
- O3. An active relay by another uid on the bridge machine. It binds the
  bridge's local forward port after the forward has died and relays traffic
  to the real Host through its own far-side access. Mutual authentication
  and port binding (section 7) prevent credential theft and impersonation,
  but a relay that passes the handshake frames through unchanged passes
  verification, and could then observe or alter the stream after the
  handshake, which is not authenticated. Integrity after the handshake
  relies on the transport protecting the whole path to the Host.
  Unix-socket local forwards would narrow this on POSIX bridges; they are
  out of this series (Q2, follow-up #15836). This is no worse than today.
- O4. Processes the Host's tree hands to another manager (`systemd-run`,
  `at`, a user service manager) or that gain other credentials (setuid).
  The drain and the census cannot see them.
- O5. Checkpoint and restore of the far side (a resumed snapshot with the
  same boot id and process start times).

## 4. Invariants

- I1. Release requires one of the positive proofs in section 8. No other
  code path calls the release helpers for a v2 record. The census (P5,
  section 9) is the one deliberate negative proof; it is confined to one
  module and to the crash path.
- I2. Registration files, claim bodies and unauthenticated replies are
  hints. A hint can point the bridge at a port or PID, aim the census, or
  make the bridge more cautious (block a launch). A hint can never release
  on its own: the census decides from its own `/proc` reads, including the
  launch-id environment marker, which does not come from the hint.
- I3. The launch secret exists only in the bridge's host index (a 0600
  file written atomically) and in the Host's memory. It never crosses the
  wire after launch; only MACs over fresh nonces do.
- I4. Every far-side reply the bridge acts on goes through exactly one
  strict parser per contract, all in one module, with exact types: bool is
  not int, float is not int, null is not missing, nothing is coerced,
  duplicate keys are rejected and non-finite numbers are rejected.
- I5. Intent before effect. The bridge durably records a launch (launch id,
  secret, instance identity) before anything starts on the far side.
- I6. One launch, one set of far-side files. No launch reads, overwrites or
  removes another launch's files.
- I7. Every far-side decision (launch, fence, census) checks the instance
  identity in the same process that acts on it (section 5.1). A mismatch
  means "refuse" or "unknown", never "absent".

## 5. Far-side layout and instance identity

```text
<home>/.agent-bridge/session-hosts/v2/            0700
<home>/.agent-bridge/session-hosts/v2/<sid>/      0700  (session dir)
    dir-token                                     0600  random, created once
    host.lock                                     0600  per-session flock, held by the live Host
    <launch_id>.claim                             0600  exclusive-create fence
    <launch_id>.json                              0600  registration hint
```

- `<sid>` is the bridge session id, validated against the existing
  session-id grammar before use as a path component.
- `<launch_id>` is 128 random bits in hex, generated by the bridge. It is
  public.
- `<home>` is resolved by the bundle as `realpath(expanduser("~"))`. Every
  far-side file operation for a launch is relative to an fd held on the
  session dir, opened with `O_DIRECTORY | O_NOFOLLOW` and checked for owner
  and mode.
- Temporary files (`.tmp-<launch_id>-<random>`) are ignored by every
  reader.

### 5.1 Instance identity

`--prepare-launch` returns, and every later far-side subcommand
recomputes in the same process, an `instance_check`:

| Field | Source | Purpose |
|---|---|---|
| `boot_id` | `/proc/sys/kernel/random/boot_id` | changes on reboot |
| `pidns` | `readlink /proc/self/ns/pid` | binds `/proc` views and PIDs to one PID namespace |
| `init_start` | start ticks of PID 1 in that namespace (`/proc/1/stat` field 22, parsed after the last `)`), or `null` when unreadable | changes on every start of a container with a private PID namespace |
| `dir_token` | content of `<session dir>/dir-token` | identifies the session dir without relying on `(st_dev, st_ino)` |
| `machine_id` | `/etc/machine-id` (may be empty) | mesh identity only (section 8) |

`init_start`:

- Start ticks count from boot. A restarted container's new PID 1 starts
  after the old one exited, so within one boot its value is larger. Equal
  values would need the old container to have run for less than one clock
  tick, which is too short to receive a launch. A new boot changes
  `boot_id`.
- The bridge derives `instance_scope` from the reply and the runtime. It is
  `"start"` only when `init_start` is not `null`, `pidns` is not the
  initial PID namespace (`pid:[4026531836]`, the kernel's fixed initial
  inode), and, for containers, the pinned runtime reports a private PID
  mode (`HostConfig.PidMode` empty; section 8.1). Otherwise it is `"weak"`.
- Why `"weak"` exists: on a mesh machine, or in a container that shares the
  host's PID namespace, PID 1 is the machine's init and changes only on
  reboot, which `boot_id` already covers. A container joined to another
  container's PID namespace (`--pid=container:<id>`) sees that container's
  PID 1, which does not restart with it. CodeSpaces are always `"weak"`,
  because their PID mode cannot be read through the codespace API.
  `hidepid` hiding PID 1 gives `null`, and so `"weak"`.
- Under `"weak"`, the instance check can stay equal across a container
  restart. Section 8 states what that costs.

The dir token replaces the `(st_dev, st_ino)` directory identity from the
first draft, which is unstable across NFS remounts and overlay copy-up.
`--prepare-launch` creates it once: 16 random bytes as 32 lowercase hex
characters, written to a temp file, fsynced and linked into place
(section 5.3 states how a `link()` result is decided). A reader never sees
a partial token, and requires exactly 32 lowercase hex characters; anything
else is unreadable. On its own the token does not distinguish two instances
that share a home (T7); combined with `boot_id`, `pidns` and `init_start`
it does.

The bridge records the `instance_check` and `instance_scope` at launch.
"Same instance" means `boot_id`, `pidns`, `init_start` and `dir_token` are
all equal, where `init_start` must be `null` on both sides or the same
integer on both sides. Any mismatch, missing field or unreadable source
makes the subcommand refuse (launcher) or answer `unknown` (fence, census).
`instance_scope` does not relax this comparison; it only limits what P3
can release (section 8).

### 5.2 Registration file (`<launch_id>.json`)

The Host writes it atomically (temp file in the session dir, fsync,
rename) after its listener is bound and before it reports ready. Only the
Host's drain-complete function removes it (section 7.1).

```json
{
  "contract": "copilot-driver.host-registration",
  "version": 2,
  "session_id": "<sid>",
  "launch_id": "<32 hex>",
  "port": 41234,
  "host_pid": 5678,
  "host_start_ticks": 123456789,
  "host_sid": 5678,
  "boot_id": "<uuid>"
}
```

It holds no secret. Every field is bound by the handshake (section 7), so a
hint that lies about anything only produces a failed handshake.

### 5.3 Claim file (`<launch_id>.claim`) and session lock

The claim is a fence. Exactly one of two parties creates it, by linking a
fully written and fsynced temp file into place with `link()`, which fails
with `EEXIST` if the name exists. So a claim never exists without a body.
On NFS a retransmitted `link()` can report failure after the server
performed it, so the creator decides by `fstat` on its open temp file:
`st_nlink == 2` means the link succeeded, whatever `link()` returned. It
then unlinks the temp name. The dir token (section 5.1) uses the same
rule.

- The Host-to-be (the forked, `setsid`'d launch child; section 6.1)
  creates it with body `{"kind": "host", "host_pid", "host_start_ticks",
  "host_sid", "boot_id", "pidns", "init_start"}`. If it loses, it exits
  before binding a port or spawning anything.
- The bridge's `--fence-launch --token <t>` creates it with body
  `{"kind": "fence", "token": "<t>"}` when it needs to settle a launch it
  cannot reach. The bridge generates the token (16 random bytes as hex) and
  stores it durably in the index (I5) before the call. The command answers
  `fenced` when it creates the claim, and also when the existing claim is a
  fence carrying the same token, so a retry after a lost reply still
  recognises the bridge's own win. The token is not a secret: only the
  far-side user can create a claim in the 0700 session dir, and that user
  is out of scope (O1).

Whoever wins the create decides the launch's fate. If the bridge wins, the
launch can never start. If the Host wins, the claim is removed only by the
Host's drain-complete function (section 7.1). Every other exit, including a
crash, a signal or the owner-stop deadline's `os._exit`, leaves it in
place. So when the bridge wins the fence on the same instance, the launch
either never started or finished with a complete drain. The only other way
for the claim to be missing is deletion by the far-side user (O1).

The fence result depends only on the exclusive create and, for a retry, on
the token in a fence body. A `host` claim body is a hint for the census
(section 9) and for unknown-launch checks (section 10.5).

There is no far-side garbage collection. Claims are about 200 bytes, one
per launch. `doctor` reports the count per target, and a later explicit
cleanup command can be added if it ever matters.

Session lock (`host.lock`): at most one Host per session runs on an
instance. Before creating its claim, the launch child opens `host.lock`
relative to the held dir fd (`O_RDWR | O_CREAT | O_NOFOLLOW | O_CLOEXEC`,
mode 0600) and takes `flock(LOCK_EX | LOCK_NB)`. It keeps the descriptor
open for the Host's lifetime, so the kernel drops the lock only when the
Host process exits; copilot does not inherit it. On `EWOULDBLOCK` the
launch reports `busy` and exits without creating a claim. Nothing removes
`host.lock`, because a new file would break the exclusion. The lock only
admits or refuses a launch; the bridge never reads "unlocked" as evidence
of anything.

`flock` excludes Hosts within one kernel only; on an NFS home mounted with
`nolock` it is local to each client. A delayed launch (T8) on one machine
and a new launch on another, both on a shared home after index loss, would
therefore both start. v2 requires the session dir to be on a kernel-local
filesystem instead. `--prepare-launch` and `--launch-v2` read the
filesystem type of the held session-dir fd (`fstatfs`, or the matching
`st_dev` entry in `/proc/self/mountinfo`) and accept only an allowlist of
local types: ext2/3/4, xfs, btrfs, tmpfs, overlay, zfs and f2fs. Any
other type, or a type that cannot be read, answers `unsupported-filesystem`
before any lock, claim or registration is touched. The launcher checks again
in the same exec that takes the lock, so a delayed launch onto a network
home refuses as well. The bridge treats `unsupported-filesystem` as a block
with a value-free reason and keeps the reservation; such targets stay on v1
until F7a and are refused after it.

### 5.4 Reader

One bundle subcommand, `--list-registrations --session <sid>`, returns the
`instance_check` and every hint in the session dir:

```json
{"contract": "copilot-driver.host-registration-list", "version": 2,
 "instance": {...}, "hints": [{...}], "claims": [{"launch_id": "...", "body": {...}}]}
```

It opens each entry relative to the held dir fd with
`O_RDONLY | O_NOFOLLOW | O_NONBLOCK`, requires a regular file owned by the
current uid, caps the size at 4 KiB, decodes it with the strict decoder and
validates the schema. For rediscovery (`--list-registrations`, section
10.3) anything else is skipped: missing dir, unreadable entry, malformed
entry, or a race with a concurrent rename or unlink each mean "no hint for
that entry". Skipping is safe there because none of its outcomes can
release anything (I2), so that reader needs no TOCTOU hardening. That
removes the class of findings that dominated #15749 rounds 9 to 18.

Launch admission (`--prepare-launch`, section 6.1 step 3) must not skip,
because there "absent" and "unreadable" lead to different decisions
(section 10.5). It enumerates every entry name in the session dir and
returns, besides the readable claims and hints, an `unreadable` list of
launch ids whose `<launch_id>.json` or `<launch_id>.claim` exists but
could not be opened, decoded or validated, and a `complete` flag. An entry
whose name does not parse as a launch id or a reserved file, or a dir that
cannot be fully listed, sets `complete` to false. Section 10.5 treats every
unreadable id as a foreign launch and an incomplete enumeration as a block.

## 6. Launch

### 6.1 Sequence

1. Ship the content-hashed bundle (existing).
2. Preflight `--support-json` (existing). On Linux the reply adds
   `"host_auth": [1, 2]` and `"registration": 2`.
3. For containers, the bridge reads the pinned runtime identity (section
   8.1) before and after `--prepare-launch`. Equal readings tie the
   returned `instance_check` to the recorded container start; different
   readings set `p3_eligible = false`. `--prepare-launch --session <sid>`
   creates the session dir
   and dir token if absent, and returns the `instance_check`, `uid`, and
   the claims and hints already in the session dir, plus the launch ids of
   entries it could not read and whether the listing was complete (section
   5.4; strict contract). The bridge derives `instance_scope` (section 5.1)
   and runs the unknown-launch check (section 10.5) on all of them.
4. The bridge generates `launch_id` (16 random bytes) and `launch_secret`
   (32 random bytes). It writes a HostRecord with `protocol_version=2`,
   `launch_state="launching"`, the launch id and secret, the
   `instance_check` and `instance_scope`, the pinned runtime identity,
   `p3_eligible` and the route to the Host: the endpoint descriptor (SSH
   target, transport extras and reverse forwards) with both ports 0, which
   marks them unknown until step 7 fills them in. The write is atomic and
   durable before step 5 (I5).
5. Launch with the secret on stdin:
   `transport.run(launch_cmd, input_bytes=secret_hex + "\n")`. `launch_cmd`
   is `python3 -I -S <bundle> --launch-v2 --session <sid> --launch-id <id>
   --boot-id <b> --pidns <p> --init-start <n|none> --dir-token <t>
   [--cwd <dir>] [--repository-policy-context <json>] -- <copilot argv>`
   (appendix A.13). Every transport already supports `input_bytes`
   (ssh-manager `exec_command`, container exec, CodeSpace ssh). There is no
   `_NONCE_ENV` and no secret in argv.
6. The foreground launcher:
   1. recomputes the `instance_check` and refuses (exit code, value-free
      reason) on any mismatch with the arguments. This stops a delayed
      launch (T8) after a reboot, and under `"start"` scope after a
      container restart;
   2. reads stdin until EOF with a 5 s deadline and a 66-byte cap, and
      requires exactly 64 lowercase hex digits and one newline. Anything
      else refuses with `bad-secret` (the value is never echoed);
   3. creates a pipe and forks once. The child calls `setsid()` and so
      becomes the session leader (`host_sid == host_pid`), redirects stdio
      to `/dev/null`, ignores `SIGHUP`, and sets the non-secret
      environment marker `AGENT_BRIDGE_LAUNCH_ID=<launch_id>`, which every
      descendant inherits;
   4. the child applies the receiving policy for `--cwd` (the check a v1
      launch makes) and sets `PR_SET_CHILD_SUBREAPER`. A denied policy
      reports `policy-refused` and a Host that cannot become a subreaper
      reports `no-subreaper`, both before the lock and the claim;
   5. the child takes the session lock (section 5.3). If another Host
      holds it, the child reports `busy` on the pipe and exits;
   6. the child creates the claim with its body (section 5.3). If the claim
      already exists, it reports `fenced` on the pipe and exits;
   7. the child spawns copilot, binds `127.0.0.1:0`, writes the
      registration file, writes `{port, host_pid, host_start_ticks,
      host_sid}` to the pipe, installs its owner stop, and serves. Before
      the owner stop is installed, a `SIGTERM` ends the launch in the
      failure teardown (section 7.1);
   8. the foreground reads the pipe with a deadline, prints one ready line
      and exits 0:
      `CDH-READY {"contract":"copilot-driver.host-ready","version":2,
      "launch_id":...,"port":...,"host_pid":...,"host_start_ticks":...,
      "host_sid":...,"boot_id":...}`.
      `fenced` exits with code 3 and `busy` with code 4. Any other failure
      before ready exits with code 2 and one value-free error line.
7. The bridge takes the last line starting with `CDH-READY `, so output
   from shell startup files cannot mislead it. It parses that line as an
   untrusted hint, stands up the `LocalForward` to the reported port, and
   runs the v2 handshake (section 7) with the expected identity taken from
   the ready line and the record. For containers it then reads the runtime
   identity again. If the full container id or `StartedAt` differs from the
   recorded one, the Host may be running in a different container start
   than the one recorded (possible under weak scope), so the record is
   marked `p3_eligible = false` and P3 is never used for it. On success the
   record moves to `launch_state="live"` with the port, PIDs and Host
   generation. The same post-handshake read is done whenever a record moves
   to `live`, including adoption in section 10.3.

Exit code 4 (`busy`) means another Host for the session is live on this
instance, which the unknown-launch check (section 10.5) should already
have caught. The new launch never claimed. The bridge fences its launch id
(P4), which settles that launch record only. It keeps the session's
reservation and blocks the session as in section 10.5, with the same
operator actions; it never starts a second Host.

A shell startup file that prints is harmless (step 7). One that reads stdin
consumes or corrupts the secret, and the launch fails closed with
`bad-secret`. Startup files belong to the far-side user (O1), so v2 does not
add a second interactive exchange to work around them. Tests cover both
cases (F2b).

For v2 launches this replaces v1's detached `setsid nohup` command string,
the state-file polling loop (`_poll_state`) and its per-poll Python start (#15749 round
16, finding 6). Time to readiness becomes one exec round trip plus one
handshake.

### 6.2 Survival across SSH and bridge loss (G1)

After step 6 the Host has no controlling terminal, leads its own session,
shares no stdio with the exec channel and ignores `SIGHUP`. Closing the
exec channel, the ControlMaster or the forward's ssh process does not
signal it. The forward is a separate ssh process (`LocalForward`); its death
only drops the TCP path. This is the same survival v1 gets from
`setsid nohup`, moved into the launcher so it no longer depends on the
remote shell. The Host never opens a terminal device, so leading a session
does not risk acquiring a controlling terminal.

The copilot child keeps `PR_SET_PDEATHSIG` (`osutil.py`), so it dies with
the Host and never outlives it.

### 6.3 Launch failure before ready

If step 5 or 6 fails, or the bridge dies before step 7, the record stays
`launching` and is settled by section 10.3. The bridge never removes a
`launching` record because of a client-side timeout alone.

## 7. Handshake v2

New frame types in `protocol.py`. A v1 Host closes a connection whose first
frame is not PING or ATTACH, and v1 readers already skip unknown types on
established streams.

| Type | Direction | Payload (canonical, length-prefixed fields) |
|---|---|---|
| `C` CHALLENGE | bridge to Host | version=2, purpose (`inspect`/`attach`/`terminate`), c1 (32 random bytes) |
| `R` RESPONSE | Host to bridge | c2 (32 random bytes), launch_id, host_generation, mac_h |
| `V` PROVE | bridge to Host | purpose, op args (attach: last_acked), mac_c |
| `X` TERMINATED | Host to bridge | launch_id, status (`complete`/`incomplete`), remaining, mac_t |

The MACs are HMAC-SHA256 keyed with `launch_secret`, over length-prefixed
fields with distinct domain labels:

```text
mac_h = HMAC(K, "cdh/v2/host"   | 2 | c1 | c2 | sid | launch_id | port | host_pid | host_start_ticks | boot_id | host_generation | purpose)
mac_c = HMAC(K, "cdh/v2/client" | 2 | c1 | c2 | sid | launch_id | port | purpose | op_args)
mac_t = HMAC(K, "cdh/v2/term"   | 2 | c1 | c2 | sid | launch_id | port | status | remaining)
```

- `R` carries only c2, the launch id, the Host generation and `mac_h`. The
  Host computes `mac_h` from its own values: its bound port, PID, start
  ticks and boot id. The bridge computes it from the values it expects: the
  remote port it forwarded to, and the PID, start ticks and boot id from
  the record, ready line or hint. A match proves that the peer holds the
  key and that its proof was computed for the expected launch, port, PID,
  start ticks, boot and fresh nonces: a recycled PID, a different boot or
  another launch's Host fails the MAC.
- What the handshake does not prove: that nothing sits between the bridge
  and the Host. An on-path relay can pass `C`, `R` and `V` through
  unchanged and verification still succeeds. The frames after `V` are not
  authenticated, so such a relay could observe or alter inspection results
  and the attach stream. Integrity after the handshake relies on the
  transport protecting the whole path to the Host: an ssh forward to the
  far side's loopback, plus the peer filter below (T1). The bridge-side
  exposure is O3.
- `host_generation` is the Host's per-process random token (the existing
  `_inspection_generation`). On reattach it must equal the recorded value.
- Both sides compare with `hmac.compare_digest`. Fresh c1 and c2 on every
  connection prevent replay, and the distinct labels prevent reflecting one
  side's MAC as the other's. The version is inside every MAC.
- `sid` is bound in the MACs but never sent, so an unauthenticated client
  learns only a public launch id.
- After `V` verifies, the Host admits the connection for the stated
  purpose only:
  - `inspect` returns one snapshot (the v1 PONG fields, plus PID, start
    ticks, boot id and port for diagnostics) and closes;
  - `attach` continues as today's ATTACH stream;
  - `terminate` runs section 7.1 and ends with `X`.
- Pre-auth bounds on the Host: a 512-byte cap per frame, checked against
  the length prefix before reading the payload; exactly the expected frame
  type at each step (`C`, then `V`); one 5 s deadline from accept to a
  verified `V`; a small cap on concurrent pre-auth connections; and close
  on any violation or MAC failure.
- Peer filter (Linux): on accept, the Host asks the kernel for the owner
  of the peer's socket with one exact `inet_diag` netlink lookup of the
  connection's address pair, and closes connections owned by a different
  uid (T1). Legitimate connections come from the forwarding `sshd`
  session, which runs as the far-side user. The lookup costs the same for
  every connection. It does not scan `/proc/net/tcp` and `/proc/net/tcp6`,
  which would let a flood of connections stall the event loop before the
  pre-auth cap applies (revision 3.2). A peer that has already closed is
  answered by a time-wait entry with uid 0 and inode 0; the Host treats
  that as unknown, not as root. If the lookup fails, the connection gets
  the normal pre-auth bounds.
- The bridge verifies `mac_h` before sending anything that depends on the
  Host's identity.
- A Host launched with v2 refuses v1 PING and v1 ATTACH. The far-side
  driver keeps v1 for v1 launches until F7b.
- `ATTACH_PRIVATE` (the native-control staging ticket) and the websocket
  front are local-only. The launcher rejects them together with
  `--launch-v2`.

### 7.1 Terminate, drain and terminal ack

The launch child sets `PR_SET_CHILD_SUBREAPER` before the Host spawns
copilot, so any orphaned descendant, including one that called `setsid`, is
re-parented to the Host rather than to init.

There is one shutdown routine. It runs on an authenticated `terminate`, on
`SIGTERM` to the Host (owner stop), and when copilot exits on its own:

1. If a `terminate` connection is active, it owns shutdown: the
   child-exit close path is suppressed until `X` has been sent on that
   connection.
2. Stop accepting connections, and start one shutdown deadline of 20 s.
   Steps 3 and 4 both run under it. Nothing in them waits without a bound,
   so a copilot that never finishes exiting cannot keep shutdown from
   reaching the deadline. New connections are refused, and an `attach`
   handshake that completes after this point is closed. An attached front,
   including one that sent an in-band `TERMINATE`, stays connected to
   receive copilot's final frames, and a `terminate` handshake already in
   progress is still answered with `X`.
3. Terminate copilot with the existing `_terminate_child`. Except under the
   `cli` lifetime policy (which awaits the child's own `terminate()`), that
   is an immediate SIGKILL of copilot through its retained asyncio process
   object, with no SIGTERM grace period; adding one is out of scope. The
   process object polls copilot's PID first and skips the signal once
   copilot has exited or been reaped. A v2 Host never takes the `/proc`
   descendant census that a v1 Host's tree kill signals, because a
   descendant reaped after the census can have its PID reused by an
   unrelated process before the signal arrives. Descendants are left to the
   drain in step 4. Under the `cli` policy, `terminate()` is awaited
   only for the remaining budget. Then wait for copilot through the asyncio
   process's `wait()`, also bounded by the remaining budget (a timeout
   abandons a shielded wait without disturbing the process's own
   bookkeeping). The Host never calls `waitpid` on the asyncio-owned PID.
4. Drain descendants concurrently with that wait. Repeatedly, until the
   deadline:
   - list the Host's direct children from every task's
     `/proc/self/task/<tid>/children`, and exclude every process the
     launch holds by its asyncio process object (copilot, or the
     attestation wrapper that execs it) until that object's `wait()` has
     completed. Any doubt about that
     listing (an unreadable, missing or malformed file, or a task set that
     changed while it was read) falls back to a `/proc` scan for
     `ppid == self`. In the scan only an entry that has disappeared is
     skipped; an entry that cannot be read or parsed makes the listing
     fail, which counts as described below. The scan also fails when
     `/proc/self/mountinfo` cannot be read or parsed, or shows a `/proc`
     mount with any `hidepid` other than `0`/`off`, because hidden
     entries would look absent;
   - SIGKILL each listed child and reap it with `waitpid(pid, WNOHANG)`.
     The Host never calls `waitpid(-1)`. A listed child is the Host's own
     and stays unreaped until the drain or the periodic reaper reaps it, so
     its PID cannot be reassigned before the signal. Listing, signalling
     and reaping in one pass do not yield to the event loop, and the
     periodic reaper runs on that loop. Asyncio's child watcher waits only
     for the held PIDs, which the listing excludes until their `wait()`
     has completed. The kill is also pinned: it opens a pidfd on the PID,
     checks in `/proc/<pid>/stat` that the Host is still the parent, and
     signals through the pidfd. A child whose parent cannot be read, or a
     kernel without pidfds, gets a plain `kill(pid)`, which is safe only
     because nothing else can reap that PID;
   - a periodic reaper also reaps inherited zombie children by PID;
   - after the last reap, list again.

   The drain is complete only when copilot's `wait()` has completed and the
   list is empty. Anything still outstanding at the deadline makes it
   `incomplete`. A copilot whose `wait()` has not completed, for example
   one in uninterruptible sleep (`D`), counts as one remaining process, as
   does each listed child.
5. If the drain is complete, the drain-complete function removes the
   registration file and then the claim, relative to the held dir fd. This
   is the only code that removes either file. It runs only after this
   launch published its registration; a routine that starts before the
   publication ends in the failure teardown below with the claim kept.
6. If a `terminate` connection is active, send `X` with `complete` or
   `incomplete` and the remaining count. The write has its own 2 s bound;
   if it does not complete, the connection is closed without `X`.
7. Exit without waiting for an unfinished copilot wait. The kernel
   re-parents a copilot that is still present, and because the drain was
   `incomplete` the claim and registration stay in place.

The Host closes only after the routine has ended, every owed `X` has been
written or abandoned, and the reader has relayed copilot's final output.
The reader forwards copilot's last frames to an attached front and then
its exit code and terminal liveness. A front that is slow to read holds
the close until the shutdown deadline, not beyond it, and the exit relay
ends by the deadline plus the 2 s `X` bound.

A Host that is not a child subreaper cannot list the descendants it would
have inherited, so its drain counts one remaining process for that and is
never `complete`; a failed child listing counts the same way. `--launch-v2`
refuses to start a Host that cannot become a subreaper.

**Failure teardown.** A Host that fails is shut down the same way, but is
never `complete`. While it serves, a failure of its child-output reader,
an early end or failure of its drain watch, and a shutdown routine that
raises all mark the Host failed. A reader failure starts the routine and
discards copilot's remaining output, so copilot cannot block on a full
pipe. A failed routine still terminates copilot, drains and answers each
`terminate` connection, but answers `incomplete` with at least one
remaining process and never runs step 5. A front's own failure ends only
that connection. Every failure after the claim, from copilot's spawn and
attestation through the bind, the registration write, serving and the
routine itself, then ends in one failure teardown in the launch child:

1. If the foreground is still waiting, reply with the error code.
2. Close the Host, then reap copilot through its process object (a kill,
   then closing the Host's pipe ends after 5 s, so a descendant holding
   copilot's stdout cannot postpone it).
3. Drain inherited descendants as in step 4 above, until the routine's own
   deadline or, if no routine ran, 20 s from the start of the teardown,
   and always for at least the 2 s `X` bound.
4. Exit without the drain-complete step. The claim, and any registration,
   stay: the launch is spent (section 10).

**Custody.** Every process the launch spawns is held by its process
object from the moment the spawn returns until that object's `wait()` has
completed, and is recorded before anything that can raise (the
attestation, a reap, a timeout). The drain never signals or reaps a held
PID before then, because an asyncio watcher may reap it at any moment and
its PID could be reused; a held process whose `wait()` has not completed
counts as one remaining process. No path gives up custody on a timeout: a
refused or timed-out attestation first reaps its wrapper itself (a
SIGTERM, then a kill, each bounded at 5 s), and if that reap expires the
wrapper stays held, so this teardown keeps waiting on its process object
until the deadline while it drains what the wrapper started. If a spawn
raises after its process may have started (for example when the stderr
capture fails), the process object is lost and an asyncio watcher may
still reap that PID. The teardown then kills only through a pidfd whose
parent check passes and never falls back to a plain `kill(pid)`, so a
child it cannot pin stays counted as remaining. Until the ready reply is
sent, a `SIGTERM` cancels the launch into the same teardown: the owner stop
is installed only after the reply. The registration is written only while
no shutdown routine has started, and the routine's drain-complete step
refuses to remove files before that write; both run on the loop without
yielding, so a routine that starts during the bind (an owner stop, or the
Host's own reader or drain watch) makes the write fail into this teardown
instead of publishing a registration for a Host that has already drained.
The write, the reply and the install do not yield, so a `SIGTERM` that
arrives during them, or that asyncio read earlier and handles only after
them, reaches the owner stop and ends in a complete shutdown. Once the
teardown begins, `SIGTERM` is ignored, because its default action would end
the Host mid-drain and leave the descendants it inherited running. An owner
stop whose routine raises no longer calls `os._exit` itself. It leaves the
exit to this teardown, and the owner-stop bound below still ends the Host.

The shutdown deadline (20 s) plus the `X` write bound (2 s) stays below the
existing owner-stop bound (`_OWNER_STOP_BOUND_S = 30.0` in
`host_custody.py`, which arms `os._exit(143)`), leaving 8 s of margin. A
test asserts `shutdown_deadline + x_write_bound + margin <= owner-stop
bound`. If the bound fires anyway, `os._exit` leaves the claim and
registration in place, which is the safe outcome.

Only a MAC-verified `X complete` is proof P1. If `X` is lost after step 5,
recovery can reach the same conclusion through the fence (P4), because the
claim disappears only after a complete drain.

## 8. Positive proofs and the release rule

A v2 reservation is released only on one of these proofs. Each names the
authority it rests on.

| Proof | Event | Authority | Conditions |
|---|---|---|---|
| P1 | MAC-verified `X complete` for the recorded launch | the Host | purpose `terminate`; `mac_t` verified |
| P2 | the far side rebooted (mesh only) | kernel boot id | the SSH host key matches the fingerprint pinned at launch; `machine_id` is non-empty and equals the recorded value; `boot_id` is well-formed and differs from the recorded value |
| P3 | the runtime reports the Host's environment gone | the pinned container engine or CodeSpace API | section 8.1 |
| P4 | the bridge won the claim fence for the recorded launch id | exclusive create on the same instance | `--fence-launch` returns `fenced` and its `instance_check`, computed in the same exec, is the same instance as the record (section 5.1). Accepted as a proof (Q5). |
| P5 (F5) | the crash census proves the Host's session empty | `/proc` on the same instance | section 9 |

P2 is mesh-only because container and CodeSpace images can fix
`/etc/machine-id`, so an equal machine id proves nothing there. An empty or
unpinned identity component counts as unknown.

Everything else is `pending`: the reservation stays, recovery retries with
backoff, and the session reports the reason. That includes:

- a refused connection, timeout or reset;
- a MAC mismatch (something else holds the port);
- no hint, or a malformed or unreadable registration;
- an unreachable transport, or ssh, container or API errors;
- runtime states listed as non-proof in section 8.1;
- `X incomplete`;
- a v1 Host answering a v2 client;
- a fence result of `claimed` or `unknown`;
- a session whose new launch reported `busy` (section 6.1): the fence
  settles only that launch record, and the session stays reserved and
  blocked;
- any instance or identity mismatch (T4, T7).

P3 is used only for records with `p3_eligible = true` (section 6.1, steps
3 and 7). For a `launching` record, P3 releases only when `instance_scope` is
`"start"`; then a delayed launch (T8) that reaches a later container start
is refused by the launcher's `init_start` check. Under `"weak"` scope a
`launching` record needs P4, because the instance check may not see the
restart; P3 alone leaves it pending. P2 covers delayed launches through the
`boot_id` check in every case. A `live` record's launch command has
already run (the bridge received its ready line or a hint from its Host),
so no delayed launch remains for it; P3 alone releases it under either
scope.

### 8.1 Runtime proof P3 (typed and pinned)

Today `ContainerTransport.is_running()` returns one boolean that conflates
"not running", "a different container now has this name" and "inspect
failed". The CodeSpace transport's `is_running()` is `state ==
"Available"`, and its `reconnect_allowed()` raises for inconclusive
states. v2 adds one typed query per runtime transport:

```text
runtime_state() -> RuntimeState(kind, detail)
    kind in {"running", "stopped", "removed", "restarted", "unknown"}
```

Containers:

- The bridge reads these through the agent-containers provider's
  `session-host-state` command. Today it returns only `name`, `running`
  and `container_id`, with no engine identity. F4a extends it
  additively: `name`, `running` and `container_id` keep their current
  meaning, because an older bridge deployed independently of the provider
  still reads them (`ContainerTransport.is_running()` requires `name` and
  `running is True`, and matches `container_id` by prefix). The reply gains
  `engine_id`, `started_at`, `status` and `pid_mode`, and `container_id`
  becomes the full 64-hex id, which still satisfies the older prefix match.
  The provider reads the engine `info`, then `inspect`, then `info` again,
  and fails if both reads answer with different engine IDs, so the reply
  describes one engine. The two `info` reads share one short time budget,
  so they add at most a few seconds to the inspect's 30 s bound and cannot
  push the reply past the bridge's 45 s provider deadline by themselves. A
  read that fails, times out or does not fit the budget leaves `engine_id`
  out, which makes the reply `unknown`; it never fails the reply. A new bridge treats a reply without the new
  fields (an older provider) as `unknown`, never as a proof.
- At launch the bridge records the engine ID, the full container id,
  `State.StartedAt` and `HostConfig.PidMode`, read before and after
  `--prepare-launch` and again after the handshake (section 6.1, steps 3
  and 7). `PidMode` feeds
  `instance_scope` (section 5.1).
- A container that a runtime driver owns, rather than the Docker engine,
  has no pinned engine query. Its reply carries no `engine_id`, so it is
  `unknown`.
- Queries go to the same engine endpoint, by the recorded full id, never by
  name. A response counts only if its engine ID equals the recorded one.
- `stopped`: status `exited` or `dead` with the recorded `StartedAt`.
- `restarted`: `StartedAt` differs from the recorded value, so every
  process from the recorded start is gone.
- `removed`: the pinned engine answers "no such container" for the full id.
- `running`: running with the recorded `StartedAt`.
- Never a proof: `paused`, `restarting`, `created`, `removing`, a daemon
  error, a different engine ID, or an unexpected shape. These are
  `unknown`.

CodeSpaces:

- At launch the bridge records the numeric codespace id and the owner's
  user id from the codespace API.
- Queries use only the account that launched the codespace. The existing
  `_read_state` fallback to other keyring accounts after a 401, 403 or 404
  is not used for P3. The query reads the authenticated user's own
  codespace endpoint (`/user/codespaces/<name>`), so it answers only for a
  codespace that user owns; any other account gets a 404, which is
  `unknown`. A response counts only if it names the recorded numeric id
  and its owner equals the recorded owner.
- `stopped`: `Shutdown` or `Archived`. `removed`: `Deleted`.
- Never a proof: `ShuttingDown`, `Rebuilding`, `Unavailable`, `Failed`,
  `Moved`, `Starting`, `Provisioning`, any other state, a 404, absence from
  a list, or an answer for a different account. These are `unknown`.

A v1 launch has no `--prepare-launch` and no handshake. From F4a it reads
the identity before its launch command and again after readiness, and
records it only when both reads return the same complete identity. The
reads around `--prepare-launch` and after the handshake arrive with the v2
launch (F3a).

P3 holds for `stopped`, `removed` and `restarted`. Recovery must not wake a
stopped runtime just to look (existing `can_inspect_without_wake`).

### 8.2 Recovery outcomes

`session_host_recovery_outcomes._apply_outcome` currently sends both `dead`
and `missing` to `_apply_absent`, which fences, retires and releases the
container and CodeSpace locks. `missing` means "the far-side authority
file was not found", so on dev a missing file releases a reservation.

- F6 changes the v1 mapping: `missing` becomes pending, together with
  `dead` (the verified stop from #15677), which keeps releasing until
  then. They change together because a pending v1 record needs a
  settlement route, pinned P3 or `forget`, and neither exists before F6.
  The v1 failed-launch rollback also deletes the authority file after its
  own verified stop. Until F6 makes that rollback pending (section 13), a
  later `missing` for a session with no index row is often that verified
  stop's result, and holding it would strand the session.
- v2 records get their own outcome type, which has no `missing` member:

  ```text
  Decision = Live(record) | Release(proof: P1..P5, evidence) | Pending(reason)
  ```

  Only `Release` reaches `_apply_absent`. A test asserts that a v2 record
  with no registration and an unreachable target stays pending.

## 9. Crash path: census (F5)

The census runs when the fence answers `claimed` for the recorded launch,
the Host does not complete an authenticated handshake, and no other proof
holds. The Host has crashed, been killed, or hung. This is the only negative
proof left, and it lives in one module, `host_census.py`, shipped in the
bundle as `--census --session <sid> --launch-id <id> --host-pid <pid>
--start-ticks <t> --host-sid <s>`. Its inputs come from the record, or for
a `launching` record from the claim body.

- In the same exec it recomputes the `instance_check`. The bridge requires
  the same instance as the record (section 5.1); any mismatch is `unknown`.
- It reads `/proc/<pid>/stat` and parses the fields after the last `)`.
- It reports `occupied` if `host_pid` exists with the recorded start ticks
  and is not a zombie (`Z`) or dead (`X`). That is a hung Host.
- Otherwise it scans `/proc` twice. A process is a member if its session id
  (stat field 6) equals the recorded `host_sid` and its state is not `Z` or
  `X`. A same-uid process whose readable `/proc/<pid>/environ` contains
  `AGENT_BRIDGE_LAUNCH_ID=<launch_id>` is also a member. An unreadable
  environ does not count either way, because non-dumpable processes such
  as `ssh-agent` would otherwise block forever.
- It reports `empty` only if both scans succeed, agree, find no member, and
  every `stat` read either succeeds or fails with `ENOENT` or `ESRCH` (a
  process that just exited). Anything else is `unknown`: `EACCES`, a
  parse failure, disagreeing scans, or `/proc` mounted with `hidepid`.
- The bridge parses the reply with one strict parser and defaults to
  pending.

`empty` is P5. The residual risk is a descendant that left the Host's
session (it called `setsid`) and either cleared its environment or made
its environment unreadable by becoming non-dumpable (for example
`ssh-agent`, which a tool may start detached), and was re-parented to init
after the Host died. The
subreaper (section 7.1) covers that case while the Host is alive. After a
crash it is an orphan process, not a second Session Host writer: copilot
has `PDEATHSIG` and does not call `setsid`. The residual is documented, not
engineered around.

The census never runs for a v1 record, or for a launch whose fence answered
`fenced` (that is already P4).

## 10. Flows

### 10.1 Normal stop

Handshake with purpose `terminate`, then wait for `X`.

- `X complete`: release (P1).
- `X incomplete`: pending, then settle (10.4).
- Connection lost before `X`: settle (10.4).

### 10.2 SSH drop while the bridge is alive

The forward's ssh exits and the front sees EOF. The bridge keeps the
reservation and the record, and retries with backoff. Each attempt:

1. Re-establishes the `LocalForward` to the recorded port. A failure means
   the transport is unreachable: stay pending and retry. An unreachable
   machine is never treated as a dead Host.
2. Runs a handshake with purpose `attach`, with the expected identity from
   the record, then ATTACH with `last_acked`. The Host replays buffered
   frames. Done.
3. If the forward is up but the handshake fails (refused, reset or MAC
   mismatch), settles (10.4). A settle that ends pending leads to the next
   attempt.

The Host's port is fixed for its lifetime, so there is no retry on another
port.

### 10.3 Bridge restart: rediscovery (G2)

For each v2 HostRecord in the index, the bridge rebuilds the transport and
forward from the endpoint descriptor (`ssh_config_from_endpoint`,
`forward_from_endpoint`; unchanged) and runs `--list-registrations` for the
session. That one exec returns the far-side `instance_check` and the hints.

- A different instance: go to settle (10.4), starting with P3 or P2. A hint
  from a different instance is never used.
- `live` record:
  - Check `runtime_state()` without waking. P3 releases (only when the
    record is `p3_eligible`); `running` or `unknown` continues.
  - Handshake `attach` on the recorded port with the recorded identity,
    then adopt. A hint for the launch id that disagrees with the record is
    logged and ignored. A missing hint changes nothing.
  - On failure, settle (10.4).
- `launching` record (intent recorded, no ready line seen):
  - A hint with the recorded launch id: forward to its port and handshake
    with the hint's values as the expected identity (the MAC binds them),
    re-read the runtime identity as in section 6.1 step 7, then adopt and
    move to `live`.
  - No usable hint: settle (10.4). Before settling, a `claimed` fence with
    a `host` body gets a bounded window of hint retries, because the Host
    may be mid-start.

The registration file is how a bridge that missed the ready line, or lost
its connection, finds the Host again. The secret in the index is what lets
it trust what it finds.

### 10.4 Settle (Host not answering)

Steps run in order and stop at the first conclusive result:

1. `runtime_state()`, only when the record is `p3_eligible`. P3 releases a
   `live` record. For a `launching` record it releases only when
   `instance_scope = "start"`; otherwise continue to step 3.
2. Mesh only: `--identity`. P2 releases. A host-key or `machine_id`
   mismatch means pending, flagged for operator attention (T4).
3. `--fence-launch`, after the record's `fence_token` is durable in the
   index (a retry reuses it). `fenced` on the same instance releases (P4);
   `unknown` means pending; `claimed` continues.
4. The F5 census, with the recorded `host_pid`, start ticks and `host_sid`
   (taken from the claim body for a `launching` record). `empty` releases
   (P5); anything else is pending.
5. Pending: retry with backoff, log at a bounded rate, and surface the
   reason in session status and `doctor`.

### 10.5 Unknown launches

A session dir can hold claims or hints whose launch id is neither in the
index nor in the index's per-session tombstones (section 11). That happens
when the index is lost or restored from an older copy. Without the secret,
the bridge can neither adopt nor stop such a launch, and there is no
reservation to release. The danger is a second Host for the same session.
Before a new launch, an incomplete `--prepare-launch` enumeration (section
5.4) blocks it. Otherwise, for each foreign launch id from the
`--prepare-launch` reply, including the ids of entries it could not read:

- `--fence-launch` for that id, on the same instance, with a token the
  bridge first stores durably in the session's index entry (so a retry
  after a lost reply recognises its own fence). `fenced` is fine: the
  foreign launch never started or drained completely, and now it never
  can, which also blocks a delayed foreign launcher (T8).
- `claimed` with a `host` body whose instance fields match the current
  instance, and a census (F5) answering `empty` for that body: fine.
- Anything else blocks the new launch: `unknown`, `claimed` without F5, a
  claim body from another instance, an unreadable claim body, or a census
  answering `occupied` or `unknown`.

On one kernel the session lock also excludes a second Host after index
loss. Across kernels, a session dir on a network filesystem is refused
outright (section 5.3), so a launch still in flight to one machine and a
new launch on another cannot both start. Within those bounds, admission
must still never read an entry it could not see as absent.

A block returns a value-free error that names the session and the operator
action. The operator either stops the orphan Host on the target, or runs a
documented `session-host forget-orphan` command on explicit request. That
command sends SIGTERM to the hinted PID after checking its start ticks and
instance, then fences the launch id.

## 11. Bridge-side storage

`HostRecord` gains:

- `protocol_version=2`;
- `launch_id`;
- `launch_secret`, declared `field(repr=False)` and excluded from logs,
  status output and diagnostics bundles;
- `launch_state` (`launching` or `live`);
- `instance` (the `instance_check`), `instance_scope`, and for mesh the
  pinned host-key fingerprint;
- `runtime_identity`: the engine ID, full container id, `StartedAt` and
  `PidMode`, or the numeric codespace id and owner user id;
- `p3_eligible` (false when a container runtime-identity read around
  `--prepare-launch` or after the handshake saw a change; section 6.1);
- `fence_token`, set before the first `--fence-launch` for the launch;
- `host_start_ticks`, `host_sid` and `host_generation`.

When a v2 record is released, the index keeps a tombstone for its session:
`{launch_id, proof}`. Tombstoned launch ids are not foreign in section
10.5, so a claim left behind by a crash or restart that was already settled
does not block the session's next launch. Tombstones are kept until the
session itself is retired from the index; there is no other pruning,
because far-side claims are never removed (section 5.3) and a pruned
tombstone would turn a settled claim back into a foreign one. Each is
about 60 bytes. `doctor` reports the tombstone count per session.

The index file is already written with mkstemp (0600) and `os.replace`. F3a
adds tests that the secret never appears in `repr`, status JSON or log
records, and that the index directory is 0700. Every rewrite of an index
that holds a v2 record, or a row the writer cannot decode (it may be one),
fsyncs the file and its directory and keeps the root private, whichever
operation rewrites it, so a v1 write never weakens a v2 journal (I5). A
reservation that creates the root, or any of its ancestors, first fsyncs
the parent of each directory it created, deepest first, so the journal's
directory entries are as durable as the journal itself.

Until F3a adds these fields, F4a carries a v1 launch's `runtime_identity`
in `HostRecord.extra`. The index does not type-check that entry, so each
reader validates it as a complete pinned identity first, and an invalid
one is `unknown`. A record rebuilt from the far side cannot know the pin,
so the index keeps it with the rest of the launch posture: a replacement
for the same nonempty nonce keeps the pin, and a different launch, or one
with no nonce, never inherits it. F3a's dedicated fields follow the same
rule.

The selector `far_side_protocol` (`1` or `2`) is a plugin setting, with an
environment override for tests only (Q3). It chooses the protocol for new
launches only. A resume that starts a new Host is a new launch; inspecting or
reattaching an existing Host is not. Each record carries its own
`protocol_version`, and every far-side code path dispatches on the record,
not on the selector. Any value other than `1` or `2` is read as `1`, so a bad
value never discards the rest of the configuration (appendix A.17).

## 12. Compatibility and switchover

- F1 to F5 land with the selector defaulting to `1`. v2 is reachable by
  opting in through the setting, and in tests.
- F4a also changes v1: new v1 launches start recording the pinned runtime
  identity (section 8.1). v1 `missing` keeps its dev mapping until F6
  (section 8.2).
- F6 flips the default to `2` and, in the same PR, retires the v1
  negative-release decision paths (section 13), after F5 has landed. Doing
  both together leaves no window in which v2 is the default while the v1
  `dead` release still exists.
- After F6, selector `1` remains a supported rollback. It still launches
  v1 Hosts, using the v1 launch and readiness code that section 13 keeps
  until F7b. Such Hosts accept the legacy cost: they are released only
  under the legacy rules below. F6 adds a selector-1 launch test (launch,
  readiness through the v1 state file, v1 ATTACH, and a stop that stays
  pending until P3), plus a v1 container launch that fails before ready
  and stays pending under `stopped`, `restarted` and `removed` until
  `forget`. Both run until F7b removes the fallback. The bundle is shipped
  per launch by the launching bridge, so a bridge still on a version
  before F6 also starts v1 Hosts.
- Legacy v1 records (from F6 on) are handled fail-closed:
  - reattach still works (v1 ATTACH with the stored nonce, unchanged);
  - a pending v1 record keeps its session reserved and blocks every new
    launch for that session, v1 or v2, with a value-free reason
    (`legacy-launch-unsettled`), as for unknown launches (section 10.5).
    A v1 Host does not hold v2's `host.lock`, so nothing on the far side
    would stop a second Host;
  - release only on P3, and only for records that carry the pinned runtime
    identity recorded since F4a. There is no legacy P2: v1 is container and
    CodeSpace only, and the v1 state file's `boot_id` is only a hint.
    Which P3 kinds release depends on whether the launch reached
    readiness:
    - A record that reached readiness (the bridge read the v1 state file
      and the Host answered) has already run its launch command, so
      `stopped`, `removed` and `restarted` release it, as for a v2 `live`
      record (section 8).
    - A record that never reached readiness is released by P3 only when
      P3 also excludes delayed execution. The v1 launcher has no instance
      check and no claim fence, so a launch command that arrives late
      (T8), after the reservation is released, could start a second Host.
      Only CodeSpace `Deleted` (pinned numeric id and owner, section 8.1)
      excludes it: the codespace and its storage are gone and cannot start
      again. This assumes the codespace service never gives a deleted
      codespace's name, which is how v1 addresses it, to a later codespace
      of the same owner; if that is not confirmed before F6, drop `Deleted`
      here too. Container `stopped` and `restarted`, and CodeSpace
      `Shutdown` and `Archived`, do not exclude it, because the same
      runtime can run a command that arrives later. Container `removed`
      does not either: v1 delivers the command over the container's SSH
      endpoint (host alias and port), not by container id, so a
      replacement container answering on that endpoint can receive it,
      and if it mounts the same home volume (T7) its v1 Host writes the
      same session state. Every other never-ready record stays pending
      until the operator runs `forget`;
  - explicit stop sends v1 TERMINATE (no ack), then stays pending until P3
    under the rule above or an explicit operator `forget`. A lost
    TERMINATE can leave the old Host running;
  - legacy records without a pinned runtime identity need operator
    `forget`. `doctor` reports how many there are, and F6 should wait
    until that count is zero on the machines that matter;
  - F6 validates the lost-TERMINATE case: a stop whose v1 TERMINATE never
    reaches the Host leaves the Host running and the record pending; a
    resume is refused with `legacy-launch-unsettled` and no far-side
    effect, and the session stays reserved; after P3 or `forget` the
    resume launches v2.

  No bounded legacy negative-proof path is kept. Each one we built is what
  the review rounds kept breaking.
- Retiring v1 takes two slices. The selector governs only new launches and
  F6 keeps legacy reattachment, so removing the v1 client while a v1 Host
  still runs would leave that session with no client able to reach it.
  - F7a disables new v1 far-side launches. Selector `1` is refused for a
    new launch with a value-free error, and the bridge no longer falls back
    to v1 for a far side that does not advertise v2; it refuses, as for
    Windows. Retained v1 records keep the legacy path above unchanged:
    reattach, v1 TERMINATE, pinned P3 and `forget`. `doctor` lists the
    retained v1 far-side records on each bridge with their settlement
    route: settlement by P3 or `forget`, or migration. Migration is an
    explicit stop, then settlement of the v1 record by P3 (under the rule
    above) or `forget`, and only then a resume, which starts a v2 launch
    from the session's persisted state. A resume while the v1 record is
    pending is refused with `legacy-launch-unsettled`, and the session
    stays reserved. F7a tests that a retained v1 record still reattaches,
    stops and settles while new v1 launches are disabled, and repeats the
    lost-TERMINATE case on the migration route.
  - F7b removes the v1 far-side client, the v1 launch and readiness code
    that section 13 keeps, and the far-side use of v1 PING and ATTACH auth
    in driver-core, only when all of these hold:
    1. The supported rollback window has closed. F7a's release has been
       promoted to every channel the fleet uses, and no release before it
       is still a supported rollback target, so no supported release or
       setting can start a v1 far-side Host. The release notes for F7b
       state that rolling back across it is not supported.
    2. `doctor` reports zero retained v1 far-side records on every bridge
       in the fleet: each has been settled or migrated.
    3. A retained-session compatibility test passes. A bridge without the
       v1 client, given a leftover v1 record, loads its index, reports the
       record, keeps the session reserved and blocks new launches for it
       until `forget`, and never releases the record or fails on it.

  The local Host keeps v1 until it adopts v2 separately.

## 13. What gets deleted

From dev (introduced by #15571, #15686 and #15677). F6 deletes only the
v1 negative-release decision paths. The v1 launch and readiness code stays
until F7b, because selector `1` still launches v1 Hosts during the
rollback window (section 12).

Deleted in F6:

- `session_host/remote_stop.py` (643 lines): the verdict, observe and load
  snippets and the stop-verdict parser;
- `session_host/ssh_probe.py` (490 lines): the mesh authority and `/proc`
  probe (`probe_host`, `parse_authority`, `host_liveness`). It has no
  production caller on dev. `checked_remote_path` already lives in
  `ssh_destination.py`; `ssh_endpoint.py` switches to importing it from
  there;
- the v1 negative-proof branch of `session_host/remote_reap.py`. The
  function and its signature stay, dispatching v2 records to the v2 flow
  and legacy v1 records to the fail-closed legacy path of section 12;
- in `spawner.py`:
  - the negative path of `_abort_remote_launch` (`remote_stop_command`).
    A v1 launch that fails before ready stays pending (section 12);
  - the shell `/proc` and boot-id probe and the stop verdict in
    `recover_record`;
- in `session_host_recovery_outcomes.py`, the v1 `dead` and `missing`
  releases: both outcomes become pending (section 8.2);
- the matching tests (`test_hosted_remote_stop.py`, and the verdict parts
  of the remote retirement tests).

Kept until F7b (v1 launch and readiness, used by selector `1`), and
covered by F6's selector-1 launch test:

- `_NONCE_ENV` in `build_remote_launch`, which hands a v1 Host its nonce;
- `_authority_path` and `_poll_state`'s authority read, which discover a
  new v1 Host's port, and the authority-read parts of their tests.

F7b deletes these together with the v1 far-side client.

Kept: the retirement and reservation bookkeeping from #15686 (only its
decision source changes); the endpoint descriptors, forward rebuild and
redaction work from #15677; and `LocalForward`.

From #15749 (not merged; to be closed in favour of this series):

- Not carried forward: `authority_read.py`, `far_side_fields.py`, the
  `parse_authority*` and verdict parsers, the authority-retirement work,
  and the TOCTOU hardening from rounds 9 to 18.
- Salvaged where they still fit, each re-reviewed in its new home:
  - `launch_stage.py` boundary gating, into F3a;
  - the ssh-manager `raw_stdout` opt-in, into F3a, only if the ready line
    needs it;
  - `strict_json.py`, the single strict decoder, into F2a for the far side
    and F3a for the bridge;
  - `unchained.py` (value-free errors), into F3a if still needed.

## 14. PR slices

Each slice is single-purpose and independently tested. Docs, `doctor`
output and settings land with the slice whose behaviour they describe.
Estimates are changed lines including tests.

| Slice | Content | Tests | Est. |
|---|---|---|---|
| F1a | driver-core: `host_auth.py` (canonical encoding, MACs, `C`/`R`/`V` frames); Host dispatch for v2 `inspect` and `attach`; pre-auth bounds; Linux peer-uid filter. The Host takes its key from an in-process argument; no launcher changes. | in-process Host over real loopback: good path, wrong key, replay, reflection, wrong port or PID in the bridge's expected values, truncated or oversized frames, wrong frame order, deadline, foreign-uid peer closed, v1 frames refused by a v2 Host, v2 frames refused by a v1 Host | ~550 |
| F1b | driver-core: subreaper; the single shutdown routine under one deadline (7.1); `terminate`, `X` ack; drain-complete callback; terminate owns shutdown until `X` is sent | Linux: child plus `setsid` grandchild drained; `incomplete` at the deadline; a copilot whose `wait()` never completes (and, under the `cli` policy, a `terminate()` that never returns) still reaches the deadline and sends `X incomplete` counting it; an `X` write that never completes is closed at its bound; `X` delivered while copilot exits; drain-complete callback runs only on a complete drain; shutdown deadline plus `X` bound below the owner-stop bound | ~500 |
| F2a | driver-core: `host_registration.py` (session dir, dir token via `link()`, `init_start` and `instance_check`, claim fence with body via `link()` decided by `st_nlink`, fence token, registration write and remove, reader); subcommands `--prepare-launch`, `--list-registrations`, `--fence-launch`, `--identity`; `strict_json.py`; bundle module list | fence race (two creators, one winner); fence retry with the same token answers `fenced`, a different token `claimed`; instance mismatch answers `unknown`; `init_start` `null` or the initial PID namespace yields weak scope inputs; malformed dir token is unreadable; malformed, oversized and symlinked entries skipped by `--list-registrations` but reported by id as unreadable by `--prepare-launch`, and an unlistable dir or unparseable entry name reported as incomplete; a session dir whose filesystem type is outside the local allowlist, or unreadable, answers `unsupported-filesystem`; no file is ever removed by these subcommands | ~600 |
| F2b | driver-core: `--launch-v2` (instance check, bounded stdin secret, single fork and `setsid`, session lock, claim by the child, environment marker, registration, ready line); wires the drain-complete callback to file removal | survival after the launching process group and stdio close; `getsid(host_pid) == host_pid`; ready-line contract; a fenced launch never starts; a second launch while a Host holds `host.lock` reports `busy` without a claim; on a non-local filesystem `--launch-v2` refuses before the lock or claim (combined T7/T8: a delayed launch onto a network-filesystem home never starts); a delayed launch with a stale `init_start` or boot id refuses; a noisy startup file still yields the ready line; a stdin-consuming startup file fails with `bad-secret` | ~500 |
| F3a | bridge: v2 client (`far_side_v2.py`: one strict parser per contract, handshake client); HostRecord v2 fields; selector; intent-before-effect launch in the spawner | end to end against the real bundle through a local subprocess transport (no ssh); the secret never in argv, environment, repr or logs; crash between intent and launch | ~750 |
| F3b | bridge: reattach and rediscovery (10.2, and the live and launching adopt paths of 10.3) | drop the forward mid-session, then ATTACH replay; bridge restart from the index; a `launching` record adopted from a hint; a hint from another instance ignored | ~600 |
| F4a | bridge and agent-containers: typed `runtime_state()` for containers and CodeSpaces with pinned identity (8.1); the provider's `session-host-state` contract extended additively (legacy `name`, `running` and `container_id` kept; `engine_id`, full `container_id`, `started_at`, `status` and `pid_mode` added) with the engine-ID bracket (a cross-plugin change); record the pinned identity on new v1 and v2 launches | every non-proof state listed in 8.1 stays pending; a different engine ID or account is `unknown`; engine IDs that differ across the provider bracket fail the query; a slow or failing engine-ID read omits `engine_id` and still returns the inspect result within the provider deadline; mixed versions: an older bridge's `is_running()` against the new provider reply still reports a running container, and a new bridge against an older provider reply gets `unknown` | ~600 |
| F4b | bridge: `Decision` type, proofs P1 to P4, the settle flow (10.4), stop, abort and recovery v2 branches, `reap_far_side_host` v2 dispatch (same signature), tombstones, unknown-launch blocking (10.5) | per-proof release; a property test that injects every failure at every step and asserts no release without a proof; no registration plus an unreachable target stays pending; a weak-scope `launching` record needs P4; a record with `p3_eligible = false` is never released by P3; a `busy` launch is fenced and the session stays reserved and blocked; shared home after index loss: an unreadable foreign claim or an incomplete listing blocks the new launch | ~750 |
| F5 | driver-core: `host_census.py` and `--census`; bridge: settle step 4 and the 10.5 census case | zombie Host, exited-but-unreaped member, start-tick mismatch, environment-marker member, `hidepid` or `EACCES` gives `unknown`, disagreeing scans, instance mismatch | ~400 |
| F6 | selector default becomes v2; delete the section 13 F6 items (v1 negative-release decisions only); legacy fail-closed v1 handling, including v1 `dead` and `missing` becoming pending (8.2); `doctor` v1 counts; docs | existing suites under the v2 default; the v1 missing-file case keeps the reservation; legacy release only on pinned P3, and a never-ready v1 record only on CodeSpace `Deleted` (a v1 container launch failing before ready stays pending under `stopped`, `restarted` and `removed`); a pending v1 record blocks new launches for its session; lost TERMINATE: resume refused until P3 or `forget`; selector-1 launch test (launch, v1 readiness, v1 ATTACH, stop pending until P3) | deletion-heavy; added lines ~300 |
| F7a | bridge: refuse new v1 far-side launches (selector `1` and the fallback for a far side without v2); `doctor` lists retained v1 records with their settlement route | a selector-1 launch is refused with no far-side effect; a far side without v2 is refused; a retained v1 record still reattaches, stops and settles by P3 or `forget`; migration with a lost TERMINATE: resume refused while the v1 record is pending, v2 launch only after settlement | ~200 |
| F7b | remove the v1 far-side client, the section 13 items kept until F7b, and far-side v1 auth; only under the three conditions in section 12 | retained-session compatibility: a leftover v1 record loads, is reported, stays reserved and blocks new launches until `forget` | deletion-heavy; small additions |

Size rule (revision 3.1): authority and concurrency PRs over about 400
changed lines have historically taken 9 to 12 review rounds. F3a and F4b
are therefore each delivered as two PRs, unless a split would leave a
half-wired path:

- F3a-1: strict parsers and the handshake client. F3a-2: HostRecord v2
  fields, the selector and the intent-before-effect launch. F3a-3: the
  `far_side_protocol` setting and the session manager passing the Host
  index to the spawner, so a new launch can select v2 (appendix A.14,
  row 14-10).
- F4b-1: the `Decision` type, proofs P1 to P4 and tombstones. F4b-2: the
  settle, stop, abort and recovery branches and the section 10.5 blocking.

Bridge-side slices from F3a onwards share files with an in-flight session
owner refactor; each rebases onto whatever part of it has merged before it
starts.

Dependencies:

- F1a, F2a and F4a are independent of each other and can start in
  parallel.
- F1b needs F1a. F2b needs F1a, F1b and F2a.
- F3a needs F2b and F4a (the launch records the pinned runtime identity
  and brackets it). F3b needs F3a.
- F4b needs F3a and F4a. F5 needs F4b.
- F6 needs F3b and F5. F7a needs F6. F7b needs F7a and the conditions in
  section 12: the rollback window has closed and no retained v1 records
  remain in the fleet.

## 15. Mesh SSH (pc-m) adoption

pc-m is re-cut after F4b on the same model. Dev already has the mesh
transport pieces without a production launch path: `MeshSshTransport` and
`far_side_ssh_supported` (`ssh_transport.py`), destination pinning
(`ssh_destination.py`: HostName, Port, User and HostKeyAlias forced on
every connection), and `identity_guard` (`ssh_remote_scripts.py`: machine
id and home re-checked inside every remote command). pc-m adds only:

- the v2 launch through `MeshSshTransport.run(..., input_bytes=...)`;
- far-side identity for P2: the existing pinned destination and
  `identity_guard`, plus the server host-key fingerprint recorded at launch
  (new). A host-key or machine-id mismatch is T4: pending, never a
  release;
- proofs P1, P2, P4 and P5. There is no runtime authority, so no P3. Mesh
  is always weak scope (the initial PID namespace), which costs nothing:
  P2 covers delayed launches through `boot_id`, and a `launching` record
  is settled by P4 or P2;
- the deletion of the then-unused mesh helpers that only served the v1
  authority probe.

Windows far sides need a different detach (no `setsid`), a job-object
drain, and `CREATE_NEW` for the fence. They stay a later tier.

## 16. Local Host follow-up

`retained_postload_completion` probes the local Host with v1 PING, which
sends the credential in clear over local loopback. It can adopt v2
`inspect` after F1a. This is tracked as a separate follow-up, not part of
this series.

## 17. Residual risks

- O4 processes and the census residual described in section 9.
- A CodeSpace rebuilt in place reports `Available`, which is not a proof,
  and its new instance fails the instance check. The record stays pending
  until the CodeSpace idles to `Shutdown` (P3) or the operator runs
  `forget`.
- Weak-scope `launching` records (always on CodeSpaces and mesh; on
  containers whose PID namespace is shared or PID 1 is hidden) cannot be
  released by P3 and need P4 (or P2 on mesh). Under weak scope a container
  restart leaves the instance check equal, so P4 stays available and the
  fence also blocks a delayed launcher in the same dir. A CodeSpace
  rebuild or restart that changes `boot_id` or `pidns` makes the fence
  answer `unknown`, so such a record needs operator `forget` (see Q6).
- A container launch whose runtime identity changed between the two
  bracket reads (section 6.1, step 7) is never released by P3; it needs
  P1, P4, P5 or `forget`.
- `/proc` mounted with `hidepid` makes the census `unknown`, so crash
  recovery on such hosts needs P1 to P4 or operator action.
- A lost bridge index blocks new launches for affected sessions whose
  claims cannot be fenced or censused (section 10.5) until the operator
  acts.
- Copilot or a descendant in uninterruptible sleep at the shutdown deadline
  makes the stop `incomplete` and leaves the claim, so the reservation stays pending until
  the census proves the session empty.

## 18. Open questions

- Q1. Answered: P3 pins the numeric codespace id and the owner user id
  (section 8.1). A 404 or list absence is never a proof.
- Q2. Decided: Unix-socket `LocalForward` endpoints are out of this
  series. The forward stays on TCP loopback; residual O3 is no worse than
  today. Tracked as a follow-up.
- Q3. Decided: the selector is a plugin setting, with an environment
  override for tests only (section 11).
- Q4. Resolved: there is no far-side garbage collection (section 5.3).
- Q5. Decided: P4 counts as a positive proof, under exactly the section 8
  conditions: the bridge won the fence for the recorded launch id, and the
  `instance_check` recomputed in the same exec equals the record. Its only
  false positive is deletion of the bridge's private far-side state by the
  far-side user (O1), which is out of scope.
- Q6. Decided: CodeSpaces stay weak scope (fail closed) until it is
  confirmed that a CodeSpace stop and start always changes `boot_id`. The
  series does not block on it. Follow-up: confirm the codespace service's
  documented behaviour; if confirmed, a later change may let P3 alone
  release CodeSpace `launching` records, as it does for `"start"`-scope
  containers.

## Appendix A. Design review findings

One independent critique of revision 1 returned 19 findings. All were
folded in. One was accepted in part. Where the second critique (A.2)
replaced a first-pass mechanism, the row says so; the rows record history,
and the sections above are current.

| # | Severity | Finding | Disposition | Changed |
|---|---|---|---|---|
| 1 | High | A delayed launch command (T8) could start a Host after P2 or P3 had released the launch's reservation. | Accepted. Added the `instance_check`, verified by the launcher before it reads the secret or claims, and a per-instance epoch on tmpfs (superseded in A.2 row 2-1 by `init_start` and `instance_scope`). A weak-scope `launching` record also needs P4. | 3 (T8), 5.1, 6.1, 8, 10.4 |
| 2 | High | P2 is unsound where `/etc/machine-id` is fixed by the image. | Accepted. P2 is mesh-only and needs a pinned host key and a non-empty machine id. | 8, 15 |
| 3 | High | Far-side startup garbage collection was unsound (clock steps, NFS ctime, shared homes). | Accepted. All far-side GC was removed; `doctor` reports counts. | 5.3, 18 (Q4) |
| 4 | High | The fence and census were not bound to the far-side instance (shared volume, sibling container). | Accepted. Both recompute the `instance_check` in the same exec; a mismatch is `unknown`. The census parses stat fields after the last `)`. | 5.1, 8, 9 |
| 5 | High | The double fork made the Host's session id differ from its PID, which broke the census. | Accepted. Single fork plus `setsid`; `host_sid` is recorded and used by the census; a test asserts `getsid(host_pid) == host_pid`. | 6.1, 9, 14 |
| 6 | High | P3 was not pinned to the runtime authority. | Accepted. Containers are pinned to the engine ID and full id; CodeSpaces to the numeric id and owner, with no account fallback. List absence, 404s and the `replaced` diagnostic were dropped. | 8.1, 11 |
| 7 | High/Med | Unknown launches could "otherwise proceed". | Accepted. Each foreign launch id is fenced, or censused when claimed; anything else blocks. Added per-session tombstones so already-settled launches are not foreign. | 10.5, 11 |
| 8 | Med | Host exit paths were inconsistent about claim removal. | Accepted. One shutdown routine; only the drain-complete function removes the claim and registration; the drain deadline stays below the owner-stop bound. | 5.3, 7.1 |
| 9 | Med | A claim could exist without a body. | Accepted. The secret is validated before the fork; the child creates the claim with its body via temp file and `link()`; added the environment marker for the census. | 5.3, 6.1, 9 |
| 10 | Med | A secret on stdin can be read or garbled by shell startup files. | Partly accepted. Exact secret format, never echoed; the ready line is the last marker line; tests for noisy and stdin-consuming startup files. Declined a second interactive exchange: startup files belong to the far-side user (O1), and a consumed secret fails closed. | 6.1, 14 |
| 11 | Med | The pre-auth bounds were loose. | Accepted. 512-byte frame cap checked before reading, exact frame order, one 5 s deadline, and a Linux peer-uid filter. | 7 |
| 12 | Low/Med | Handshake details: a port retry, and identity fields sent in clear rather than bound. | Accepted. Dropped the port retry; the version and port are in every MAC; `R` is slimmed and the bridge supplies the expected identity. | 7, 10.2 |
| 13 | Med | `X` could be cut off by the child-exit teardown. | Accepted. An active terminate owns shutdown until `X` is sent; added a test. | 7.1, 14 |
| 14 | Med | Drain mechanics conflicted with asyncio and misdescribed `_terminate_child`. | Accepted. No `waitpid` on the asyncio-owned PID; per-PID reaping; every task's children file; re-list after the last reap; `D` state means `incomplete`; subreaper set before copilot starts; G3 limited to descendants. | 2 (G3), 7.1 |
| 15 | Med | `(st_dev, st_ino)` is not a stable directory identity. | Accepted. Replaced with a random dir token, combined with the instance identity. | 5, 5.1 |
| 16 | Med | v1 compatibility gaps. | Accepted. v2 outcomes have no `missing`; the v1 `missing` fix moves to F4a; legacy release only on pinned P3; noted that older bridges can still launch v1 after the default flips (F6a then; F6 after A.2 row 2-3). | 8.2, 12 |
| 17 | Low | Non-proof runtime states were implicit. | Accepted. Listed them explicitly for containers and CodeSpaces. | 8.1 |
| 18 | Med | Slicing dependencies and placement. | Accepted. Re-sliced into F1a to F7 with explicit dependencies; F4 split; F5 before the default flip (F6 after A.2 row 2-3); docs with each slice; added the delivery tests. | 14 |
| 19 | Simplification | Several mechanisms could be removed. | Accepted. No GC, no port retry, no P2 for containers or CodeSpaces, single fork, no `replaced` state, no registration `created_at`. Also removed the `unverified` terminate status by requiring Linux for v2. | 2, 5, 7, 8 |

### A.2 Second review

A second, narrower critique of revision 2 checked whether any path still
released on absence and whether the first-pass fixes held together. It
returned 2 High, 3 Medium and 3 Low findings and three contradictions. All
were folded in. The tmpfs epoch was dropped instead of hardened, which
removed two findings' worth of mechanism. One suggested extra cover was
declined.

| # | Severity | Finding | Disposition | Changed |
|---|---|---|---|---|
| 2-1 | High | The epoch on `/dev/shm` did not distinguish container starts where `/dev/shm` is shared or persistent, so P3 could release a `launching` record whose delayed launcher then started in the next container start. | Accepted, modified. Dropped the epoch. `instance_check` uses PID 1's start ticks (`init_start`), which always increase across container starts within one boot. `instance_scope` is `"start"` only with a readable `init_start`, a non-initial PID namespace and (containers) a private `PidMode`; otherwise `"weak"`, and a weak `launching` record needs P4. CodeSpaces and mesh are always weak. Declined the suggested re-census of tombstoned claims: the launcher's `init_start` check refuses in later starts, and P5 already proved the session empty on its instance. | 3, 5, 5.1, 6.1, 8, 10.4, 15, 17 |
| 2-2 | High | The pinned runtime identity was not tied to the container start the launch actually reached. | Accepted for containers. The bridge reads the runtime identity before and after `--prepare-launch` (so the `instance_check`, and under `"start"` scope the launcher's `init_start` check, are tied to the recorded start) and again after the handshake; any change sets `p3_eligible = false`. The provider brackets `inspect` between two engine `info` reads. F4a extends the agent-containers `session-host-state` contract (cross-plugin). Not needed for CodeSpaces: their proofs (`Shutdown`, `Archived`, `Deleted` of the pinned id) cover any Host in that codespace. Dropped `IpcMode`. | 6.1, 8, 8.1, 11, 14 |
| 2-3 | Med | Separate F6a and F6b left a window with v2 as the default while the v1 `dead` release still existed. | Accepted. Merged into one F6. | 8.2, 12, 13, 14 |
| 2-4 | Med | Nothing stopped two live Hosts for one session on one instance (a second launch with a new launch id). | Accepted. Added `host.lock`: an `flock` taken by the launch child before its claim and held for the Host's lifetime; `busy` (exit code 4) otherwise. The bridge fences that launch id and blocks the session (reservation kept). The lock never releases a reservation. | 5, 5.3, 6.1, 8, 14 |
| 2-5 | Med | logind `RemoveIPC` deletes a user's `/dev/shm` files at logout, which would reset the epoch. | Resolved by 2-1 (no epoch). | 5 |
| 2-6 | Low/Med | A lost `fenced` reply turned the bridge's own fence into `claimed` on retry; `link()` results are unreliable on NFS. | Accepted. The fence body carries a token stored in the index first; a matching token answers `fenced`. `link()` success is decided by `st_nlink == 2` on the temp file. Foreign-launch fences store their token first too. | 5.3, 10.4, 10.5, 11, 14 |
| 2-7 | Low | Dir-token creation could race or leave a partial token. | Accepted. Temp file, fsync and `link()`; the loser reads the winner's token; readers require exactly 32 lowercase hex characters. | 5.1 |
| 2-8 | Low | Pruning tombstones when a claim is no longer listed could turn a settled claim back into a foreign one, and claims are never removed anyway. | Accepted. Tombstones are kept until the session is retired from the index; `doctor` reports counts. | 11 |
| 2-9 | Low | Contradictions: (a) section 8's `launching` sentence disagreed with section 10.4; (b) I1 and I2 did not name the census exception; (c) the census residual omitted non-dumpable `setsid` descendants. | Accepted. (a) rewritten; (b) I1 names P5 as the one negative proof and I2 says a hint can aim but never decide the census; (c) added to section 9. | 4, 8, 9 |

### A.3 Author consistency pass

| # | Change |
|---|---|
| 3-1 | A `busy` launch (section 6.1) is fenced by P4, which settles only that launch record. The session stays reserved and blocked, as in section 10.5. Before this pass, the text could be read as P4 releasing the session. |
| 3-2 | The container runtime identity is read before and after `--prepare-launch`, so the `instance_check` it returns is tied to the recorded start, and again after the handshake on every move to `live`, including adoption in section 10.3. |
| 3-3 | Section 8 now states why P3 alone may release a `live` record under weak scope: its launch command has already run, so no delayed launch (T8) remains. |

### A.4 Revision 3.3: reviews of F1a and of the landed note

| # | Finding | Resolution | Sections |
|---|---|---|---|
| 4-1 | The handshake text claimed that `mac_h` lets the bridge tell the expected process from a relay. A relay that passes `C`, `R` and `V` through unchanged still verifies, and the frames after the handshake are not authenticated. | Accepted. Sections 3 (O3) and 7 state what the handshake proves and what it does not; integrity after the handshake relies on the transport protecting the whole path to the Host. | 3, 7 |
| 4-2 | The 20 s drain deadline started only after copilot's unconditional `wait()`, so a copilot in uninterruptible sleep could keep shutdown from ever reaching the deadline or sending `X incomplete`. | Accepted. Termination, the bounded asyncio wait and the descendant drain run under one shutdown deadline; an unfinished copilot wait counts as remaining; the `X` write has its own bound; F1b tests a copilot wait that never completes. | 7.1, 14, 17 |
| 4-3 | A fleet-wide v2 default does not retire running v1 Hosts: the selector affects only new launches, and F6 keeps legacy reattachment, so F7 could remove the only client able to reach a running v1 session. | Accepted. F7 is split. F7a disables new v1 launches and lists retained v1 records with their settlement route. F7b removes the v1 client only after the rollback window has closed, no retained v1 records remain in the fleet, and a retained-session compatibility test passes. | 2, 7, 12, 14 |
| 4-4 | Section 13 deleted `_NONCE_ENV`, `_authority_path` and `_poll_state`'s authority read in F6. These are v1 launch and readiness dependencies, which contradicts section 12's promise that selector `1` still launches Hosts after F6. | Accepted: v1 launch is kept until F7b. F6 deletes only the negative-release decision paths, and adds a selector-1 launch test that runs until F7b. | 6.1, 12, 13, 14 |

### A.5 Revision 3.4: second review of the landed note

| # | Finding | Resolution | Sections |
|---|---|---|---|
| 5-1 | Pinned P3 cannot safely settle a v1 launch that never reached readiness. The v1 launcher has no instance check or claim fence, so a delayed launch command can arrive after the runtime restarts and the reservation is released, and start a second Host. | Accepted. A never-ready v1 record is released by P3 only when P3 also excludes delayed execution, which only CodeSpace `Deleted` does (under a stated name-reuse assumption). Container `stopped`, `restarted` and `removed`, and CodeSpace `Shutdown` and `Archived`, leave it pending until `forget`: v1 reaches a container through its SSH endpoint, which a replacement container can answer. F6 tests a v1 container launch that fails before ready. | 12, 14 |
| 5-2 | Migration started v2 before the v1 launch had settled. v1 TERMINATE has no acknowledgement, so if it is lost the old Host keeps running, and it does not hold v2's `host.lock`. | Accepted. A pending v1 record keeps its session reserved and blocks every new launch for it (`legacy-launch-unsettled`). Migration resumes only after the v1 record settles by P3 or `forget`. F6 and F7a test a lost TERMINATE. | 12, 14 |

### A.6 Revision 3.5: third review of the landed note

| # | Finding | Resolution | Sections |
|---|---|---|---|
| 6-1 | The extended `session-host-state` reply omitted `name` and `running`, which an older bridge deployed independently of the provider requires; a running container would look stopped. | Accepted. F4a extends the reply additively: `name`, `running` and `container_id` keep their meaning (the full 64-hex id still satisfies the older prefix match), and the new fields are added. A new bridge treats a reply without them as `unknown`. F4a tests both mixed-version directions. | 8.1, 14 |

### A.7 Revision 3.6: fourth review of the landed note

| # | Finding | Resolution | Sections |
|---|---|---|---|
| 7-1 | If `--prepare-launch` used the reader's skip policy, admission could not tell an unreadable foreign launch from an absent one. After index loss on a shared NFS home, that could hide a live Host, and a client-local lock on a `nolock` mount would not stop a second Host on another machine. | Accepted. Skipping is limited to rediscovery (`--list-registrations`). `--prepare-launch` reports unreadable entries by launch id and an incomplete listing; section 10.5 treats unreadable ids as foreign launches and an incomplete listing as a block. F2a tests the reporting; F4b's 10.5 validation adds a shared-home case. | 5.4, 6.1, 10.5, 14 |

### A.8 Revision 3.7: fifth review of the landed note

| # | Finding | Resolution | Sections |
|---|---|---|---|
| 8-1 | After index loss on a shared NFS home, a complete enumeration can miss a launch command still in flight to machine A, so machine B starts a Host and the delayed command later starts another on A. A's instance check passes, and `flock` on a `nolock` mount excludes nothing across machines. | Accepted, fail-closed. Cross-kernel shared homes become a declared non-goal with detection: `--prepare-launch` and `--launch-v2` accept only a session dir on a kernel-local filesystem type (allowlist) and otherwise answer `unsupported-filesystem` before any lock or claim. The launcher's check runs in the same exec that takes the lock, so a delayed launch onto a network home refuses too. Same-kernel sharing (sibling containers) stays covered by `flock`. F2a and F2b test the refusal, including the combined T7/T8 case. | 2, 3, 5.3, 10.5, 14 |

### A.9 Revision 3.8: F4a implementation

| # | Change | Sections |
|---|---|---|
| 9-1 | A v1 launch reads the pinned runtime identity before its launch command and after readiness, and records it only when both reads agree. The v2 reads arrive with F3a. | 8.1 |
| 9-2 | The CodeSpace query reads the authenticated user's own codespace endpoint, so the owner check compares the reply's owner with the recorded owner; another account's reply is a 404 (`unknown`). | 8.1 |
| 9-3 | A driver-owned container has no pinned engine query, so its reply has no `engine_id` and is `unknown`. | 8.1 |
| 9-4 | Until F3a adds the dedicated `HostRecord` fields, the v1 `runtime_identity` lives in `HostRecord.extra` and every reader validates it. | 11 |
| 9-5 | v1 `missing` becoming pending moves from F4a to F6. Before F6 there is no settlement route for a pending v1 record (pinned P3 has no consumer and `forget` does not exist), and the v1 failed-launch rollback deletes the authority file after its own verified stop. Holding `missing` in F4a would therefore strand a session whose resume attempts all failed with confirmed cleanup, with no route out. F6 makes `dead` and `missing` pending together, with P3 and `forget` in place. | 8.2, 12, 13, 14 |
| 9-6 | The provider's two engine-ID reads share one short budget and are optional: an unanswered read omits `engine_id` instead of failing the reply, so a slow `docker info` cannot push the reply past the bridge's provider deadline and hide a successful inspect. | 8.1 |
| 9-7 | A same-launch recovery keeps the launch-time pin. Startup recovery replaces the record with one rebuilt from the far side, which has no `runtime_identity`; the index now carries the pin forward for the same nonempty nonce, as it does for the other launch posture, and never to a different launch. | 11 |

### A.10 Revision history

| Revision | Change | Findings |
|---|---|---|
| 2 | First critique folded in. | A |
| 3 | Second critique and author consistency pass folded in. | A.2, A.3 |
| 3.1 | Open questions in section 18 decided. | 18 |
| 3.2 | The Host looks up the peer's uid differently (from F1a's review). | 7 |
| 3.3 | Handshake claims corrected; shutdown under one deadline; v1 retirement split into F7a and F7b; v1 launch path kept until F7b. | A.4 |
| 3.4 | A never-ready v1 launch is released by P3 only when P3 also excludes delayed execution; a v1 record settles before a resume starts v2. | A.5 |
| 3.5 | The provider keeps its legacy reply fields for mixed-version deployments. | A.6 |
| 3.6 | Launch admission no longer treats an unreadable foreign entry as absent. | A.7 |
| 3.7 | Session dirs on network filesystems are refused. | A.8 |
| 3.8 | F4a implementation notes; v1 `missing` becomes pending in F6, not F4a. | A.9 |
| 3.9 | F1b implementation notes. | A.11 |
| 3.10 | F1b review fixes: the close waits for the reader's final forwarding; an in-band `TERMINATE` keeps a v2 front; a child listing is never trusted on a read error or a `/proc` that may hide PIDs; a v2 Host never signals descendants from a `/proc` census. | A.12 |
| 3.11 | F2b implementation notes: launch order in the child, the accepted options, the error contract and the early dispatch; every failure after the claim, from spawn and attestation through serving and the shutdown routine, ends in one bounded failure teardown that drains descendants and keeps the claim; every spawned process stays held by its process object until its wait completes, and drain kills are pidfd-pinned; the registration is published only before a shutdown routine starts, and a `SIGTERM` before the ready reply ends in the failure teardown; v2 is advertised only where `--launch-v2` is routed. | A.13 |
| 3.12 | F3a-2 implementation notes: the launch intent is durable (file and directory fsync) and the index root private; reservation, launch, forward, handshake and advance outcomes, where everything after the intent is pending; a foreign claim or hint refuses the launch until F4b; the launch runs in a login shell with the secret on stdin; v2 records are hidden from every v1 reader; a failed or cancelled start leaves a journalled v2 Host to its journal (no stop, no v1 fence, never unsettled); the selector is not wired to new launches until F3a-3. | A.14 |
| 3.13 | F3a-2 review fixes: the `launching` record carries the route to the Host, with its ports marked unknown, so a lost launch can be found; every holder a failed launch keeps is stopped to its end, and a cancellation is raised once after all of them settle; every index rewrite that carries a v2 or undecodable row is durable and private. Rows 14-1, 14-4 and 14-8 are revised to match. | A.15 |
| 3.14 | F3a-2 second review fixes: a reservation that creates the index root publishes every directory it created; a holder's stop that a loop shutdown cut short is started again, so it ends even when the cleanup and its caller are both cancelled, while a stop that raises `CancelledError` itself is a failed stop, not a cancellation; a launch's own teardown stops every relay and then the forward, each to its end, before the bridge forgets them. | A.16 |
| 3.15 | F3a-3 implementation notes: the `far_side_protocol` setting (default 1, any other value read as 1); the session manager passes it and the Host index to the container and CodeSpace spawners for new launches and for resumes that start a new Host, never to startup recovery's inspect and reattach; a resume of a session whose launch is a v2 record still fails closed at admission until F3b; a session's front still attaches with v1 frames, which a v2 Host refuses, so the setting is a development switch until F3b. Row 14-10 is revised to match. | A.17 |

### A.11 Revision 3.9: F1b implementation

| # | Change | Sections |
|---|---|---|
| 11-1 | Stopping accepting closes the listener, so a new connection is refused rather than accepted and dropped. An attached front stays connected for copilot's final frames and terminal liveness, an `attach` handshake completed after shutdown started is closed, and a `terminate` handshake is still answered with `X`. | 7.1 |
| 11-2 | A connection holds the shutdown open from before its handshake until its `X` is written or abandoned, so the Host cannot close under an `X` it owes. The listener is closed when shutdown starts, so every hold began earlier and its handshake ends within the 5 s pre-authentication deadline. The routine's 20 s deadline plus the 2 s `X` bound still bounds the whole stop. | 7.1 |
| 11-3 | Draining starts once copilot's termination step has returned, or at the deadline, and then runs alongside copilot's `wait()`. Under the `cli` policy, copilot's own `terminate()` therefore runs without its descendants being killed underneath it. | 7.1 |
| 11-4 | A Host that is not a child subreaper, or whose child listing fails, counts one remaining process for what it cannot verify and never reports `complete`. A drain-complete step that raises also turns the result into `incomplete` with the files left in place. | 7.1 |
| 11-5 | When copilot exits on its own, shutdown starts at its stdout end-of-file. Its exit code and terminal liveness reach an attached front only if its `wait()` completes before the routine ends, and that relay has the same 2 s bound as `X`. A periodic reaper (every 5 s) reaps exited children by PID and starts shutdown if copilot exited without its stdout closing. It excludes copilot's PID and assumes copilot is the Host's only asyncio-owned child process. | 7.1 |
| 11-6 | Owner stop (`SIGTERM`) on a v2 Host runs the shutdown routine instead of the process-group kill and waits for any owed `X` before closing. The existing exit bound stays armed. An in-band `TERMINATE` frame from an attached v2 front starts the same routine, and once shutdown has started no front-loss reap decision is taken. | 7.1 |

### A.12 Revision 3.10: F1b review fixes

| # | Change | Sections |
|---|---|---|
| 12-1 | An in-band `TERMINATE` from an attached v2 front starts the shutdown routine and keeps that front connected, under every lifetime policy, so it receives copilot's final frames and terminal liveness. The `legacy` policy's disconnect after an in-band `TERMINATE` applies only to v1 Hosts. | 7.1 |
| 12-2 | The Host's close also waits for the reader to relay copilot's final output. A front that stops reading holds it only until the shutdown deadline, and the exit relay ends by the deadline plus the `X` bound, so the 8 s margin below the owner-stop bound is unchanged. Where the Host cannot verify a subreaper drain, a descendant that keeps copilot's stdout open can hold the close until the deadline; `--launch-v2` refuses to start a Host that cannot become a subreaper. | 7.1 |
| 12-3 | A child listing never treats a read error as an absent process. A per-task `children` file that cannot be read or parsed, or a task set that changes while it is read, falls back to the `/proc` scan. In the scan only a disappeared entry is skipped, and any other read or parse failure fails the listing, which keeps the drain `incomplete`. The scan runs only when the per-task files are unusable. | 7.1 |
| 12-4 | A v2 Host's termination step kills copilot only through its retained process object and never takes the `/proc` descendant census that a v1 Host's tree kill signals, so a descendant PID reused after the census cannot receive SIGKILL. The subreaper drain kills descendants instead, by the PIDs of the Host's own unreaped children. The v1 tree kill is unchanged. | 7.1 |
| 12-5 | The fallback scan reads `/proc/self/mountinfo` first and fails, keeping the drain `incomplete`, when it cannot be read or parsed or when a `/proc` mount has any `hidepid` other than `0`/`off`. From `hidepid=2` (and `invisible`, `ptraceable` or `noaccess`) other users' entries are absent rather than unreadable, so a re-parented setuid descendant could otherwise look gone. The per-task `children` files list every child regardless of its user and are unchanged. | 7.1 |

### A.13 Revision 3.11: F2b implementation

| # | Change | Sections |
|---|---|---|
| 13-1 | The child's order is: leave the launching session, apply the receiving policy, become a subreaper, take the lock, create the claim, then spawn copilot, bind, write the registration and reply. A policy or subreaper refusal therefore leaves only the session dir and dir token. A failure after the claim leaves the claim in place: that launch is spent, and the bridge settles it as in section 10. | 6.1 |
| 13-2 | The receiving policy is the one a v1 launch applies: with `--repository-policy-context`, the guest-owned receiving policy, then the checkout's own hosting policy for `--cwd`. It is checked again immediately before copilot is executed. An original-acquisition marker in the environment refuses, as the v1 command line does, because a far-side launch cannot validate local launch custody. | 6.1 |
| 13-3 | copilot is spawned before the bind, as v1 does, so the listener never accepts a connection without a child to attach to. The registration file and the reply follow the bind. | 6.1 |
| 13-4 | `--launch-v2` accepts only `--session`, `--launch-id`, the four instance fields, `--cwd`, `--repository-policy-context` and copilot's argv after `--`. A repeated or unknown option refuses with `bad-arguments`. v1's port, state-file, nonce, version, reverse-forward, reap, lifetime, mode, backend, attempt-directory and birth-evidence options are not accepted: a v2 Host runs headless under the `acp` policy, and the bridge keeps its reverse forwards in its own record (F3a). The child's stderr log and unset list still reach copilot through the environment, as in v1. | 6.1 |
| 13-5 | The foreground prints exactly one line: the ready line, or `{"contract":"copilot-driver.host-launch-error","error":<code>,"version":2}`. The Host writes one JSON line on the reply pipe and closes it. If the foreground has already given up (`EPIPE`), the Host carries on and the bridge finds it by its registration (section 10). | 6.1 |
| 13-6 | The descriptors the Host keeps (the session dir and the lock) are close-on-exec, so copilot does not inherit them. The lock stays held for the Host's lifetime. `host_start_ticks` in the reply, claim and registration is an integer. | 5.3, 6.1 |
| 13-7 | The bundle entry point dispatches the registration commands and `--launch-v2` before importing the v1 launcher, and the package's top-level names load lazily. The foreground therefore imports only the standard library and the registration module, and the Host's imports happen in the forked child. | 6.1 |
| 13-8 | `--launch-v2` is routed on every non-Windows platform but starts a Host only where it can become a subreaper; elsewhere it answers `no-subreaper` before the lock and claim. `--support-json` advertises v2 only for the current, non-legacy launcher on Linux, and only through the entry point that routes `--launch-v2` (row 13-10). | 2, 6.1 |
| 13-9 | A start that fails after copilot is spawned (the bind or the registration write) replies with its error code first, then reaps copilot through its process object and runs the subreaper drain under the shutdown deadline, so a descendant copilot left behind is killed and reaped. This teardown never runs the drain-complete step: the claim and any registration stay, because the launch is spent (row 13-1). Rows 13-11 to 13-15 extend it to every failure after the claim. | 6.1, 7.1 |
| 13-10 | Only the bundle and package entry point, which routes `--launch-v2`, advertises v2 in `--support-json`. A caller that runs the v1 launcher directly (the installed application, the headed bundle check and the bridge's compatibility shim) cannot route `--launch-v2`, so it declares v1. The installed application is not routed through the entry point yet: it holds a runtime retention lease that a forked v2 Host would inherit, and that lease's release by a detached Host is not designed. | 2, 6.1 |
| 13-11 | There is one failure teardown, and every failure after the claim ends in it: copilot's spawn or its receiving-policy refusal, the attestation, the Host's construction, the owner-stop install, the bind, the registration write, serving, and the shutdown routine itself. It replies with the error code if the foreground is still waiting, closes the Host, reaps copilot, drains under the routine's deadline (or 20 s from its own start, and at least the 2 s `X` bound) and never runs the drain-complete step. Each step runs even when an earlier one fails. | 7.1 |
| 13-12 | A refused or timed-out attestation reaps its wrapper with a bounded SIGTERM, kill and pipe close (at most about 15 s) and then raises into the failure teardown, whose drain kills and reaps whatever the wrapper started. Previously the wrapper's descendants outlived the Host. | 6.1, 7.1 |
| 13-13 | A child-output reader that raises (for example on an over-limit line) marks the Host failed and starts the shutdown routine. The rest of copilot's output is discarded rather than relayed, so copilot cannot block on a full pipe, and an attached front still receives copilot's exit and terminal liveness. The Host's drain watch is supervised the same way: an early end or failure marks the Host failed. A front's failure ends only that connection. | 7.1 |
| 13-14 | A failed routine is never `complete`: it answers each `terminate` connection `incomplete` with at least one remaining process, and never runs the drain-complete step. A routine that raises is answered `incomplete`, 1 rather than leaving the connection without `X`. After the routine, a failed Host leaves serving through the failure teardown, not the normal close. | 7.1 |
| 13-15 | Until the owner stop is installed, a `SIGTERM` cancels the launch into the failure teardown. From the start of the teardown, `SIGTERM` is ignored, since its default action would end the Host mid-drain. A v2 owner stop whose routine raises logs the failure instead of calling `os._exit`; the failure teardown drains the tree, and the existing 30 s owner-stop bound still ends the Host. | 7.1 |
| 13-16 | Every process the launch spawns is held by its process object from the moment the spawn returns until its `wait()` has completed, before the attestation or any reap can raise. The drain excludes every held PID until then and counts it as remaining, and a reap that times out keeps the process held, so the teardown waits on its process object until the deadline instead of signalling a PID an asyncio watcher may reap and the system may reuse. Every drain kill is pinned through a pidfd and a parent check. A spawn that raised after its process may have started limits the teardown to pinned kills only. Previously an attestation reap that expired dropped the wrapper's process object, and the drain could signal its PID after the watcher had reaped it. | 7.1 |
| 13-17 | The owner stop is installed only after the ready reply; until then a `SIGTERM` cancels the launch into the failure teardown. The registration write and the drain-complete step share one gate on the loop: the write is refused once a shutdown routine has started, and the step refuses to remove files the launch has not published. Previously the owner stop was installed before the bind, and a routine that ran to completion while the bind was pending (an owner stop, or the Host's own reader or drain watch) removed the claim, after which the launch wrote its registration and replied ready for a Host that had drained. Row 13-15's "until the owner stop is installed" now ends at the ready reply. | 6.1, 7.1 |

### A.14 Revision 3.12: F3a-2 implementation

| # | Change | Sections |
|---|---|---|
| 14-1 | The intent is written by `reserve_launch` on the index writer, under the cross-process index lock, and returns only after the index file and its directory are fsynced. Every rewrite of an index that holds a v2 record or an undecodable row is equally durable, whichever operation makes it (row 15-3); a rewrite of an index with only v1 rows keeps the existing atomic replace without fsync. A reservation creates a missing index root 0700 and tightens an existing root this user owns; a root with group or other access that another user owns is refused. | 6.1, 11 |
| 14-2 | Reservation outcomes. Nothing was written, so the launch is refused with nothing to settle, when the index lock is unavailable (`reserve-lock`) or the record is invalid (`reserve-invalid`). Otherwise the session stays reserved and the launch is pending (`reserve-<reason>`): another launch, v1 or v2, holds the session (`reserved`), its launch is retiring, the index or the session's row cannot be read (`read`), or a flush failed and may have left the record (`flush`). A retried reservation of the same launch id returns the journalled record. | 6.1, 6.3 |
| 14-3 | Until F4b, `--prepare-launch` output with any claim, hint or unreadable entry refuses the launch with `foreign-launch`, and an incomplete listing with `incomplete`, before the intent. The section 10.5 unknown-launch check (fencing a foreign launch with its own durable token) arrives with F4b. A `busy` or `fenced` launch stays `launching` and pending; its P4 fence also arrives with F4b. | 6.1, 10.5 |
| 14-4 | After the intent, every outcome other than a proven Host keeps the `launching` record and is pending (a `RemoteSpawnCleanupPendingError`, so the caller retains the session): an exec failure (`launch-exec`), a launch error line or an unparseable ready line (`launch-<code>`), a forward failure (`forward`), a handshake that is not `responsive` (`inspect-<state>`, which separates a reply that does not parse, `invalid`, from a well-formed reply that fails verification, `rejected`; neither proves anything), and an advance refusal (`advance-<reason>`). An unexpected exception is pending `internal`. A cancellation is re-raised once, after the forward, if any, has been cancelled once and its ssh process has settled, and also keeps the record; a cancellation that lands while a failure's holders settle is raised the same way, chained to that failure (row 15-2). | 6.1, 6.3 |
| 14-5 | The launch command runs in a login shell (`bash -lc`), as v1 does, so copilot resolves on the far-side user's `PATH`. The secret is passed only on stdin. `--prepare-launch` runs without a login shell: it needs only the bundle's standard library. | 6.1 |
| 14-6 | The pinned runtime identity is read before and after `--prepare-launch` for any transport that has one (container and CodeSpace). It is recorded only when both reads agree and are nonempty, and `p3_eligible` is set only then. After the handshake it is read again; a different reading clears both `p3_eligible` and the recorded identity before the record goes `live`. `instance_scope` treats a container as a private PID namespace only when its pinned `PidMode` is empty. | 6.1, 8.1 |
| 14-7 | The `live` record is committed by `advance_launch` before the spawner returns, so launch custody never registers a v2 Host again. `abort_spawned` returns false for a v2 Host and never stops it: the v1 rollback does not apply to a journalled launch. | 6.1, 10 |
| 14-8 | A credential relay that must be ready and is not keeps the `live` record. The relays are stopped and the forward is cancelled once, each to its end, the Host runs on, and the launch is pending `relay`. An optional relay that fails to start is stopped to its end and the launch continues without it, unless a cancellation lands meanwhile (row 15-2). | 6.1 |
| 14-9 | A v2 record decodes only for the v2 journal readers (`reserve_launch`, `advance_launch`, `v2_launches`). The cache, reattach, prune, recovery, abandon and every v1 fence keep it as an undecodable row, so each fails closed on that session (a read fence, or a hold) and none of them removes or overwrites it. A strict inventory that claims process custody refuses an index that holds one; a storage-only read accepts it. The secret is never in a `repr`, a log record or the exit-history settlement digest, and status and diagnostics output, which read the cache, never see a v2 record. | 10, 11 |
| 14-10 | `resolve_far_side_protocol` chooses v2 only when the setting (or the test-only `AGENT_BRIDGE_FAR_SIDE_PROTOCOL` environment value) asks for it, the boundary is a container or CodeSpace, and the `--support-json` reply offers v2 auth and registration. The spawner launches v2 only when it is also given the Host index as its journal. F3a-3 adds the setting (default 1) and passes the journal to the container and CodeSpace spawners for new launches and for resumes that start a new Host (appendix A.17), so production launches stay v1 unless the setting is 2. Before v2 is enabled outside tests, the session's front must attach through the v2 handshake (F3b, row 17-5), a pending v2 record needs F3b and F4b to be settled (every v1 path holds it, row 14-9), and the index cache's consumers (idle detection, liveness and reattach) need a view of `live` v2 records. A mesh ssh target launches v2 only with pc-m. | 11, 14, 15 |
| 14-11 | A journalled v2 launch belongs to its journal, so launch custody only closes this bridge's holders when the start fails or is cancelled. This covers a failed ACP start, and a failure or cancellation after registration, in both owned and unowned launches. The bridge closes its streams, its socket, the forward and the relays. It never sends `TERMINATE`, calls `abort_spawned`, retires the launch through `LocalRetirement` or a v1 launch fence, or adds the session to the unsettled launches. `UnownedLaunch.register` returns the journal's `live` record. A failure or cancellation then settles the launch as `{"journaled": true}`: an exception is still reported as pending, so the caller keeps the session's targets, and the next launch for the session is not refused by the custody. An owned relaunch reaches the index through `_retire_before_owned_spawn`, which fails closed with a `read` launch fence on a v2 row (row 14-9). Settling or stopping the Host is left to F3b and F4b. | 6.1, 10 |

### A.15 Revision 3.13: F3a-2 review fixes

| # | Change | Sections |
|---|---|---|
| 15-1 | The `launching` record carries the route to the Host before any remote effect: the endpoint descriptor that a `live` record has, with the SSH target, transport extras and intended reverse forwards, and with `remote_port` and `local_port` both 0, which no forward connects to and which marks them unknown. `advance_launch` fills in both ports. Validation type-checks the route before any lookup: `kind` is the record's boundary, the SSH target has a nonempty host alias and well-typed fields, the reverse forwards are strings, and `remote_port` equals the record's port. A `launching` record must have both ports 0 and a `live` one both set. A descriptor that cannot be built refuses the launch (`route`) before anything runs; one that does not validate is `reserve-invalid`. So a bridge that loses a launch after its exec still knows how to reach the venue and where to look: F3b rebuilds the forward and reads the registration for the session and launch id. | 6.1, 10.3, 11 |
| 15-2 | Every holder a failed or cancelled launch still has (the forward and each credential relay) is stopped by one routine: each stop runs to its end even if a cancellation lands, and every later stop still runs. A cancellation is raised once, after they all settle. An ordinary failure keeps its classification as the cancellation's cause; a cancelled launch raises its own cancellation, never a second one. This covers an optional relay's failed start, which used to suppress a cancellation and return success, and the cleanup after a relay or launch failure, which could abandon a stop part-way and report a cancellation as pending `relay`. The spawner's preparation relays use the same routine. | 6.1, 6.3 |
| 15-3 | Every rewrite of an index that holds a v2 record or an undecodable row (which may be one) fsyncs the file and its directory and keeps the root private, as a v2 commit does. A v1 registration, removal or prune no longer replaces such an index without fsync, so a power loss cannot lose the journal or its secret. | 11 |
| 15-4 | Not changed here: the v1 launch's own forward and relay cleanup in the spawner still suppresses a cancellation that lands during a stop. It is a separate follow-up; this revision changes the v2 launch and the spawner's shared preparation-relay cleanup only. | 6.1 |

### A.16 Revision 3.14: F3a-2 second review fixes

| # | Change | Sections |
|---|---|---|
| 16-1 | A reservation that creates the index root creates each missing ancestor too, and before the index is seeded it fsyncs the parent of every directory that was missing, deepest first, including one a concurrent provisioner created. A power loss after the far side runs therefore cannot drop the root's directory entry, and the journal and its secret with it. The root is still created 0700; an existing root is unchanged (row 14-1). | 11 |
| 16-2 | Each holder's stop runs as its own task, and the caller holds a cancellation until that task ends. A loop shutdown cancels every task at once, the stop and its caller included. A stop it cuts short, or cancels before the stop began, is started again as a new task that this shutdown does not reach, at most three times in all. So the stop runs to its end, every later stop still runs, and only then is the cancellation raised (row 15-2). A cleanup that may not repeat once it has begun (`run_owned`) is still started again only if it had not begun. Only a cancellation that reached the caller counts. A shutdown cancels the caller as well, so a stop that ended cancelled while the caller was not cancelled raised `CancelledError` itself: that stop has failed. It is logged, is not started again, and is not reported as a cancellation, so the launch's own error (for example a pending identity cleanup) is kept. | 6.1, 6.3 |
| 16-3 | A launch's own teardown (`SpawnedHost.aclose`) stops every relay and then the forward through the same routine, and raises a cancellation once, after they all settle. A rollback of a journalled v2 launch therefore stops every relay and the forward before it removes them from the bridge's maps and settles the launch as journaled. The same applies to every other caller: the abandon path of a registered launch, and the hosted launch's connection close. | 6.1, 10 |

### A.17 Revision 3.15: F3a-3 implementation

| # | Change | Sections |
|---|---|---|
| 17-1 | `far_side_protocol` is a service setting, `1` or `2`, default `1`. A `before` validator reads any other value as `1` and logs a warning, including the string `"2"`, a boolean and `null`, so the configuration loader never falls back to defaults because of it. The test-only `AGENT_BRIDGE_FAR_SIDE_PROTOCOL` value still overrides the setting (row 14-10). | 11 |
| 17-2 | The session manager keeps the setting and passes it, with its Host index as the journal, to `build_container_spawner` and `build_codespace_spawner`, which forward both to the spawner. This happens at a session's first launch and at `_resume_via_new_remote_host`, which starts a new Host. Startup recovery's spawners, which only inspect and reattach existing Hosts, get neither, so they never launch v2. | 6.1, 11 |
| 17-3 | A resume whose session's launch is a v2 record fails closed before it can reattach or relaunch: `resume_session` admits the launch with a strict read, which raises a `read` launch fence on a v2 row (row 14-9). So with the setting at `2`, a v2 session whose connection drops stays reserved until F3b reattaches it; with the default `1`, nothing changes. | 10, 11 |
| 17-4 | The setting is documented as experimental in the configuration reference, with the same limits as row 14-10 and row 17-5: a session cannot yet connect to a v2 Host, and the bridge does not yet reattach or stop one. | 11, 12 |
| 17-5 | The session's front connection still uses the v1 ATTACH with the launch nonce, and a v2 Host closes on a v1 first frame (F1a). So with the setting at `2`, a new session starts and journals its v2 Host but fails at the attach step; the launch custody leaves the Host to its journal (no stop, no v1 fence), and the session stays reserved until F4b can settle the record. The setting is therefore a development switch until F3b moves the front attach, first and repeated, to the v2 handshake (`open_attach`, purpose `attach`). | 10, 11 |
