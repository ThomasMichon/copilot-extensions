# ssh-manager

Shared SSH ControlMaster connection multiplexer for Copilot CLI plugins.

Provides a single `ConnectionManager` that owns one SSH ControlMaster
connection per remote host. Plugins that need SSH (agent-bridge,
agent-codespaces) import this library instead of spawning SSH directly.

Bounded `exec_command(timeout=...)` uses the selected command budget for
OpenSSH connection establishment as well as command completion, rather than
silently retaining the base 15-second connection cap. The subprocess deadline
still bounds the whole command. Unbounded commands and other operations retain
the base connection policy. `build_remote_exec_args(connect_timeout=...)`
also accepts an explicit establishment budget for one-shot probes; its default
remains 15 seconds. OpenSSH's integer-second budget rounds up; the caller's
outer process deadline remains authoritative.

Callers with a total wall-clock budget must reserve the public
`EXEC_COMMAND_CLEANUP_TIMEOUT` (10 seconds) for command cancellation cleanup,
in addition to the selected execution timeout. Owned Windows Jobs are closed
before waiting for exit, so descendants retaining redirected pipes cannot
block their own retirement. Roots without an owned Job use `taskkill`, bounded
to 3 seconds, followed by up to 5 seconds of exit wait and 2 seconds after
forced kill. Registered proxy cleanup runs alongside root retirement and is
joined before cancellation returns. Proxy writers drain concurrently with
child retirement, so their two-second allowance does not extend that budget.
Children without a confirmed exit remain registered to their connection.

## Features

- **Connection multiplexing** -- one ControlMaster per host, all commands
  share the same TCP connection
- **Pluggable config sources** -- `ConfigSource` protocol for SSH profile,
  CodeSpace, or custom SSH configurations
- **Health monitoring** -- `ssh -O check` with structured status reporting
- **Platform-aware** -- Unix sockets on Linux/macOS/WSL, direct-SSH fallback
  on native Windows
- **Async-first** -- built on asyncio, matches agent-bridge patterns
- **Owned Windows proxies** -- native proxy children run behind a per-SSH
  loopback broker with explicit no-window flags and byte-transparent pipes
- **Dial log** -- each connection attempt (`gh codespace ssh --config` fetch,
  ControlMaster start, direct-mode exec or stdio channel, health reconnect; dedicated
  port-forward and relay-channel ssh processes aren't logged yet) is one structured,
  redacted JSON line in a bounded per-target log under
  `~/.ssh-manager/dial-log/` (`SSH_MANAGER_DIAL_LOG_DIR` overrides it): kind,
  outcome (a direct-mode stdio channel records `spawned`: only its ssh start is
  known there, so it is neither `ok` nor a failure), elapsed time, attempt, account `pinned`/`ambient`, and a short
  stderr tail; user-only (0700 directory, 0600 files) on POSIX, one file per exact
  target (a readable prefix plus a digest). Recording is best-effort and never raises into a dial (on an event loop's thread it does no file I/O: a bounded background writer appends the line, dropping it when saturated);
  `ssh_manager.dial_log.summary()` counts dials per outcome over the last 10
  minutes and hour. File locks work from an empty lock file, without an
  unowned seed-byte write on Windows. Lock contention retains the two-second
  best-effort deadline; admitted records remain serialized without interleaving.
- **Safe carrier startup diagnostics** -- failed framed-HELLO negotiation reports
  its stage, exception type, observed pre-cleanup exit code (or unknown), and an
  allowlisted stderr reason. Stderr is drained concurrently with raw protocol
  stdout, including after successful startup; raw stderr, arguments and request
  payloads are never included in these diagnostics. A reason is a diagnostic
  hint, not proof of the remote failure's cause. `carrier.diagnostics()` adds
  `startup_failure` after failure and clears it on successful negotiation.
  Cleanup bounds the final stderr drain and closes its owned read transport
  even when a descendant keeps the remote pipe open; it does not change
  process-tree ownership. An exited transport is retired under the failure lock
  with its epoch invalidated before a replacement opens. Requests are registered
  only after startup and bound to that transport's epoch and output queue.
  Retirement fails the old transport's outstanding requests with the existing
  transport-loss error, including requests without a timeout; it neither fails
  fresh startup waiters nor resubmits operations on a replacement. Ownership
  metadata lasts only as long as the corresponding pending request. Retirement
  uses the existing transport-failure path, preserving subscription termination,
  eligible subscription restoration, reconnect backoff and automatic recovery.
  Existing reconnect/idle-retirement ownership is established before cancellable
  process cleanup so interruption cannot orphan live owners.
- **Opt-in value-free diagnostics** -- `LocalForward`, `SupervisedRelayForward`
  and `create_ssh_subprocess` accept `redact_diagnostics=True` (default off;
  with it off, diagnostics are unchanged). Under the policy their log records,
  their background tasks' outcomes and every exception leaving their public
  operations carry no ssh argv, destination, profile, stderr or exception
  text. A failure leaves as `ssh_manager.redaction.RedactedSSHConnectionError`
  (`RedactedSSHLaunchError` for a launch), naming only the stage and the
  original exception type, with no cause, context or traceback chain from the
  original. Timeouts and the other control-flow types callers match on keep
  their type as fresh, argument-free instances; `CancelledError` propagates
  unchanged. While a launch runs, asyncio's debug record of the program it
  starts shows `<redacted>`, and an agent-procutil Job-helper failure record
  carries only a fresh, argument-free instance of its exception type. Use it
  when the destination or its ssh configuration must stay out of logs.
  `ConnectionManager(redact_diagnostics=True)` applies the same policy to
  every host it manages; `ensure_connected`, `exec_command` and `disconnect`
  also accept it per call, and once used for a host key it stays on for that
  key, so a later reconnect, retry, `disconnect` or `disconnect_all` by
  another caller stays value-free too. The policy is read as each diagnostic
  is written, so a call already running when another caller opts the key in
  is value-free from then on, including its retry warnings and its exit; an
  ssh launch already under way keeps the mode it started with, and records
  written before the opt-in are not rewritten. Under it the manager's own log records
  show `<redacted>` for the host key, destination, ControlPath, argv, command
  and ssh output, the dial log is not written, its ssh launches use the
  `create_ssh_subprocess` redaction, a ControlMaster that never comes up
  fails without reading its stderr, and failures leave as above
  (`RuntimeError` and `TimeoutError` keep their type as fresh, argument-free
  instances, including when the ssh launch itself raised them, so they are
  not retried as connection failures). The ssh process-tree cleanup the
  manager starts after a failed command is value-free too: its task stores
  only a fresh, argument-free error, so an event loop that reports it on its
  own (for example during `asyncio.run()` shutdown) shows no value. Stdio
  channels and carriers are outside the policy.
- **Exact local forwards** -- `LocalForward(exact_forwards=True)` (default
  off) opens only the forward it was asked for. It first freezes its config
  once (`freeze_ssh_config`, below) and runs every attempt from that private
  `-F` copy, so a `Match exec`, an `Include` or a profile edit is not
  evaluated again when ssh starts, and it refuses a route through a
  `ProxyJump`, `ProxyCommand` or tunnel device, as well as a final command
  line (`extra_options` included) that adds one, a `Match`, an `Include` or a
  second `-F` (`require_frozen_argv`, below). It is refused on Windows until
  the frozen store is ACL-checked. Before each attempt it
  resolves its own ssh command's effective configuration with `ssh -G`
  (bounded at 15 s) and refuses to start ssh unless that configuration has
  exactly the one requested `LocalForward` and no `RemoteForward`,
  `DynamicForward`, `Tunnel` or `ClearAllForwardings` added by the profile
  (`forward.forwards_only_one_local`), and that it runs unshared and in the
  foreground: no `ControlMaster`, shared `ControlPath`, `ControlPersist` or
  `ForkAfterAuthentication`. It forces `ForwardAgent`, `ForwardX11`,
  `ForwardX11Trusted` and `PermitLocalCommand` to `no` ahead of the profile
  (`forward.EXACT_CHANNEL_OPTIONS`). The refusal is a `ConnectionError` that
  names no value, redacted as above when the forward redacts diagnostics. It
  cannot be combined with `reverse_forwards` (`ValueError`).
  `await ssh_manager.prepare_exact_forward(config, redact_diagnostics=...)`
  runs the same freeze and check before the remote port is known, with the
  same refusals, and returns the frozen config; an exact forward built from
  it reuses that copy and still checks every attempt. Use it when the
  forward's connection must not open forwarding its profile would add.

## Usage

```python
from ssh_manager import ConnectionManager, SSHProfileSource

manager = ConnectionManager()
source = SSHProfileSource(host_alias="my-server")

info = await manager.ensure_connected("my-server", source)
result = await manager.exec_command("my-server", "uname -a")
print(result.stdout)

await manager.disconnect("my-server")
```

`exec_command(..., on_output=callback)` optionally delivers
`callback("stdout" | "stderr", chunk_bytes)` while the existing SSH command is
running, before its final `CommandResult`. Captured output and stdin behavior
are preserved. The existing command owner retains timeout/cancellation cleanup;
the callback does not create another transport, retry policy or process owner.
`exec_command(..., raw_stdout=True)` (default off) returns stdout exactly as
the command wrote it; by default trailing whitespace is stripped. Use it when
a reply must be the command's final line and nothing may follow it.

`direct_stdio_command(host, remote_cmd, port_forwards=(), cwd=None)` returns the argv and
environment for a stdio SSH client that another owner spawns and keeps. (A
Session Host is not such an owner: it runs on the machine of the agent it
hosts and never runs `ssh`.) Nothing is spawned or tracked by the manager: the
client disables the ControlMaster (`ControlMaster=no`, `ControlPath=none`), so
it survives `disconnect_all`. `remote_cmd` follows the destination after `--`,
so OpenSSH never reads it as client options, and `RemoteCommand=none`
overrides a profile `RemoteCommand` that would otherwise make OpenSSH refuse
it. The owner must spawn the command in the directory passed as `cwd`
(default: the current directory at the call): every `ssh -G` check, including
each `ProxyJump` hop and the `ControlPath` check, runs there, so relative paths
in the command line or the configuration (`-F`, `IdentityFile`, known-hosts
files, ...) name the same files when the client starts.

`port_forwards` is deliberately restricted to what a self-contained client needs:
loopback TCP remote forwards, `-R [bind:]port:host:port` with an optional
`127.0.0.1` or `[::1]` bind address, a `127.0.0.1` or `[::1]` host and explicit
ports 1..65535. Local (`-L`) and dynamic (`-D`) forwards, Unix-socket paths,
wildcard or non-loopback binds, port 0 and any other form raise `ValueError`.
The client owns exactly these forwards, never the connection's own: a far-side
port that the connection's configured remote forwards name, or an earlier
request, is reserved, and requesting it again raises `ValueError`, because the
duplicate bind would fail and leave the client riding the manager's listener
only until `disconnect_all`. Configured ports are read as OpenSSH reads them
(leading zeros and TCP service names included), and a configured forward whose
listener cannot be read (an unknown service, an out-of-range port, a `${VAR}`
expansion or an unrecognised entry) makes every request raise `ValueError`.

Forwards the configuration itself declares (the profile file, an `Include` or
a `Match` block) keep their usual best-effort semantics, as with a plain
`ssh <alias>`: the client binds them as configured but neither owns nor
guarantees them, and a listener already held elsewhere (for example by the
manager's ControlMaster, which reads the same profile) only draws OpenSSH's
usual warning. The command line is resolved once with `ssh -G` without the
requested forwards to see them (`ssh -G` folds a declared forward identical to
a requested one into a single entry, so a resolution that carried the requests
could hide one), and the client's forwarding options follow from what it
shows, ahead of every profile option:

- No declared forwards: `ExitOnForwardFailure=yes` and `ClearAllForwardings=no`,
  so the client ends when a requested forward cannot be established and the
  profile cannot clear the requested forwards. When forwards are requested and
  the profile sets `LogLevel QUIET`, the client also gets `LogLevel=FATAL`, so
  the refusal that ends it is still logged (see below).
- Declared forwards and no requested ones: `ClearAllForwardings=no`; the
  forward-failure setting is left to the configuration.
- Declared and requested forwards on distinct far-side ports: both are kept
  and the forward-failure setting is left to the configuration. Requested
  forwards are still owned and reserved, but a requested forward that fails to
  bind is not detected at launch; it surfaces later, for example as a failed
  credential request. Declared local, dynamic and socket-path forwards cannot
  contend with a requested TCP remote port.
- A declared TCP remote forward on a requested far-side port -- identical to
  the request or not, whatever its bind address or spelling (`ssh -G` prints
  the port numerically) -- is refused with `ValueError` under either plan.
- A configuration that clears all forwarding (`ClearAllForwardings yes`) is
  kept as configured when nothing is requested, and refused otherwise:
  clearing hides the forwards the profile declares, so overriding it could
  silently re-enable them.

The final command line (including any Windows profile resolution) is then
resolved again and checked against that configuration (`ssh -G`, run locally
without connecting). The client is refused with `ValueError` unless its
forwards are exactly the declared forwards the plan kept plus one remote
forward per requested port, it disables multiplexing, holds the planned
forwarding options, does not silence every log message while it owns
requested forwards without declared ones (a `-q` on the command line cannot
be overridden, so it is refused), and stays a foreground stdio session. A configuration OpenSSH cannot resolve is
refused too. `ssh -G` evaluates `Match exec` commands, as the client itself
would. Callers choose listeners that are free on the far side and tell the far
side where they are.

A route to the destination must be independent too, because a hop that rides
one of this manager's ControlMasters ends when
`ConnectionManager.disconnect_all()` closes it. The manager creates its
sockets only in its private socket directory (`~/.ssh-manager/sockets`), so a
hop can depend on one only if its own effective `ControlPath` points there.
On POSIX, proxy routes are therefore kept exactly as configured. Each hop of
the destination's `ProxyJump` chain, nested jumps included, is resolved with
`ssh -G` the way OpenSSH's implicit `ssh -W` hop command runs it, and the
launch is refused with `ValueError` when a hop's `ControlPath` lies inside
that directory (a symlink to it included) or the chain is longer than eight
hops or cyclic. A hop that multiplexes over a socket of the user's own keeps
working when the manager is torn down.

A `ProxyCommand` body is not parsed: an `ssh` that a `ProxyCommand` runs with
a `ControlPath` inside the manager's socket directory is not detected. That
requires a configuration that deliberately points into the manager's private
directory.

On Windows, a `ProxyCommand` or `ProxyJump` must run behind a loopback proxy
broker owned by the process that launches the SSH client, never as a program
OpenSSH starts itself (see `create_ssh_subprocess`). A self-contained client is
spawned by another owner that hosts no such broker. Given `broker_python`, a
Windows route whose effective configuration selects a `ProxyCommand` or
`ProxyJump` returns the brokered helper's command line instead (see
[Windows proxy lifecycle](#windows-proxy-lifecycle)); without it such a route
raises `ssh_manager.self_contained_launch.ProxiedRouteUnsupportedError` (a
`ValueError`). On every platform an explicit programmatic `proxy_command` is
passed to OpenSSH ahead of the configuration, unless `extra_options` selects a
`ProxyCommand` or `ProxyJump`; `none` therefore disables a route the profile
selects, and such a Windows launch is accepted. Preparation and
verification failures (an unresolvable profile, an `ssh` that cannot run or
does not answer in time) raise `ValueError` without echoing configuration
values on every platform.
A client that ends because the server refused a requested forward exits with
status 255 and logs `Error: remote port forwarding failed for listen port
<port>` to stderr (`Warning:` instead, at INFO, for a best-effort forward).
`ssh_manager.forward_failure.failed_requested_forwards(stderr, requested)`
returns the requested `"-R <spec>"` strings that stderr reports refused, in
request order, matched by far-side port; `remote_forward_failures(stderr)`
returns every refusal (port or socket path, fatal or not). Portable OpenSSH
and Win32-OpenSSH log the same text. The message does not say whether another
process holds the port or the server forbids the forward. A caller that
redirects the client's log (`-E`, `-y`) must read it there instead.
`ssh_manager.forward_ownership.owned_forward_port(forward)` takes the whole
`"-R <spec>"` string (for example `"-R 20417:127.0.0.1:9857"`, as passed to
`self_contained_launch`), not the bare spec. It returns the far-side port of an
accepted forward, or `None` for any other form, including a bare spec.
`ssh_manager.config_sources.resolve_effective_config(argv, env=..., timeout=...)`
returns the `ssh -G` key/value pairs for an exact command line. It raises
`SSHProfileResolutionError` for a command line that already requests `-G`,
read as OpenSSH reads it: options count after the destination too, up to the
first remote-command word, unless `--` precedes the destination. Output that
is not valid UTF-8 is an `SSHProfileResolutionError` that names no value.

`ssh_manager.freeze_ssh_config(config, timeout=..., resolved=None)` resolves
a config's command line once with `ssh -G` (or takes `resolved`, a view the
caller already read with `resolve_effective_config`, so it can derive other
values from the same answer) and returns the config with a private `-F`
copy of that view: a `0600` file named by its digest in the fixed per-user
store `~/.ssh-manager/frozen` under the real home directory, with no override.
The store is opened by walking its path from `/` without following links:
every directory above it must be owned by this account or root and not group
or world writable unless sticky, and the store itself is made `0700`; any
other path is refused. A path value holding whitespace (an `IdentityFile`,
say) is written back quoted. With `-F`, OpenSSH reads neither `~/.ssh/config`
nor the system configuration, so every process started from the returned
config runs the vetted view; command-line `-o` options still win. One
`timeout` bounds the whole freeze (both `ssh -G` runs, or the one round
trip when `resolved` is given); running out raises
`subprocess.TimeoutExpired`. It raises `UnsupportedSSHPlatformError` on
Windows, before running anything, until the store's access control lists are
checked; `UnsupportedSSHRouteError` for a `ProxyJump`, `ProxyCommand` (the
config's own `proxy_command` included) or tunnel device (a hop's own client
would read the profile again); `SSHProfileForwardingError` when the view
opens any forward; and `SSHProfileResolutionError` when it cannot be
resolved, stored privately or resolved back to the same view. All subclass
`SSHProfileResolutionError`.

The returned config is marked with the store it was written to
(`SSHConfig.frozen_store`), and only a marked config is frozen
(`is_frozen_config`); a config whose file merely has a digest-like name is
ordinary. Every ssh process ssh-manager starts for a frozen config
-- the control master, its commands, `-O` controls,
health checks and local forwards -- first passes
`ssh_manager.require_frozen_argv(argv, config)` on its final command line. It
raises a value-free `UnsupportedSSHRouteError`, before anything starts, for a
command line that names any `-F` other than the frozen file, adds a
`ProxyJump`/`ProxyCommand` (`-J` included) other than `none`, a `Match`, an
`Include`, a tunnel device (`-w`, `Tunnel`), backgrounding (`-f`, or a
`ForkAfterAuthentication` other than `no`), or carries a `-o` it cannot
read as a bare keyword and value. The frozen file must be a digest-named
copy in the store recorded on the config.

`SSHProfileSource` raises the public `SSHProfileResolutionError` when OpenSSH
is absent, rejects the selected profile, or returns no effective configuration.
It remains a `RuntimeError` subclass for existing callers; consumers can
translate these operational refusals without hiding unrelated programming
errors. OS errors and an explicitly bounded resolver's
`subprocess.TimeoutExpired` retain their existing types.

## Optional finite reverse-forward selection

`ssh_manager.reverse_candidates.FiniteReverseForward` subclasses the existing
`SupervisedRelayForward` process and monitor owner; it does not start a second
keeper. Existing fixed-port consumers and their constructor remain unchanged.
This opt-in boundary is for the constrained reverse-SSH grants described in
`docs/patterns/service-transport.md`, not ordinary local service allocation.

Supply a unique tuple of one to sixteen `ReverseEndpoint(host, port)` values,
an explicit printable `request_id`, and async
`observe(ReverseAttempt) -> ReverseEvidence`. Endpoints are exact `localhost`,
`127.0.0.1` or `::1` literals and positive TCP ports. Their spelling is
preserved in SSH arguments, not treated as interchangeable permission grants.
Both `permitlisten` and any peer `permitopen` must already be authorized by the
existing enrollment/policy owner. This parser and the observation callback do
not create that authority.

Each real SSH attempt has a distinct `attempt_id`, the original request
correlation, endpoint, target port and owned process PID. `process_settled`
reports only the existing settle check, **not SSH acceptance or authenticated
readiness**. The trusted observer must independently bind server-side ownership
and end-to-end serving to that actual attempt. It returns the same attempt ID
with `ready`, `occupied`, `refused` or `unknown`. A TCP accept, an alive SSH
process, or a caller-supplied generation alone is insufficient evidence.
Evidence may additionally carry an allowlisted reason: `collision`,
`authentication`, `host-key`, `permission`, `transport`, `readiness` or
`unclassified`. Arbitrary exception/credential text is not accepted as a reason.

Only a positive owner classification of `occupied` **and** SSH's failed-forward
result advance to the next candidate. Exit255 and OpenSSH's generic failure
warning cannot distinguish collision from permission refusal, so they do not
permit rotation by themselves. The successful SSH process/listener remains
held throughout observation and return. No free-port probe is closed and later
rebound. The existing target-port resolver, headless proxy owner, process-tree
cleanup and reconnect gate are reused.
The default local target remains the initially supplied target port when the
remote listener changes; a failing/invalid explicit resolver is refused rather
than silently forwarding to another candidate port. Every monitor-driven
candidate rechecks the reconnect gate. A stopped venue retires the owner;
an inconclusive gate defers connection through the existing backoff.
The finite owner bounds each gate wait by the available operation budget,
accepts only actual boolean results and redacts provider exceptions in its
diagnostics. Invalid gate data remains unknown rather than becoming a truthy
permission or a false stopped-venue report. A synchronous target-port resolver
must supply an immediate local value, not perform blocking I/O.
The existing fixed-port gate also omits raw provider exception values from its
warning, without changing that path's routing or retry behavior.
Late failure parsing retains a hidden, untrimmed 128-character carry and inspects
at most sixteen additional 4 KiB stderr chunks within the remaining deadline.
This preserves markers split across settle/read boundaries without logging or
exposing the raw diagnostic in the result.

`establish()`/`start()` retain their awaitable shape; inspect immutable
`reverse_status` afterward. `ready` supplies the exact attempt for the existing
fleet owner's generation-checked discovery publication. A dead/retired process
cannot retain a ready status. Exhaustion yields `ReverseForwardError` with
`status.state == "unavailable"` and `reason == "candidates-exhausted"`.
Other bounded result states distinguish refusal, stopped ownership and unknown
outcomes; raw adapter errors are not rendered in their messages.

An observer error, timeout, wrong correlation or interruption latches `unknown`
under the original request. The existing monitor stops rather than allocating
another candidate; `stop()` cleans owned transports but does not settle that
unknown. The caller must reconcile through its original operation/authority
before any replacement request or instance. Every non-cancellation observer
exception, including a provider-raised `ReverseForwardError`, is normalized to
the original operation's unknown result rather than trusted as local control
state. The observer verifies readiness only; fleet publication remains outside
this callback. Interrupted spawn ownership is
retained through eventual cleanup, with a separate five-second cleanup wait;
pending cleanup remains explicitly owned rather than discarded at that wait.
The operation itself has one finite deadline across all candidates.
Retirement, candidate establishment and monitor-driven replacement share one
task-owned lifecycle boundary. A concurrent caller receives an explicit
`unavailable/lifecycle-busy` error without altering the active operation's
status; it does not install a replacement during another attempt's cleanup.
Stored readiness is invalidated before an exited transport is replaced.
`stop()` cancels an in-flight owner operation and waits for its owned cleanup;
an interrupted attempt remains unknown, not a fabricated successful release.
Concurrent stops join the same shutdown completion rather than cancelling
another shutdown's caller. Cancellation is reserved for establishment or
reconnect work, and `stop_nowait()` cooperates with an already-running shutdown.
Shutdown waits for lifecycle ownership to be released, not for the entire caller
task to finish: that caller can safely join shutdown from its own `finally`.
For generation-bound consumer cleanup, use `await stop_attempt(attempt_id)`:
the match and local retirement share that lifecycle boundary. A stale attempt
returns `None` without stopping a reconnected successor. A matching attempt
returns its final `ReverseStatus`, including any still-unknown observation.
If unconditional shutdown is already running, attempt-specific cleanup joins it
before acquiring lifecycle ownership, then rechecks the attempt. A caller's
fenced `finally` cleanup cannot block the shutdown it is joining.
This local fence does not replace the fleet owner's publication/enrollment
generation checks; unconditional `stop()` remains explicit owner shutdown.
All detached cleanup stays tracked until it finishes. A `stop_nowait()` followed
by `start()` is refused with `cleanup-pending` while old retirement could still
sweep descendants. Cancellation during refusal cleanup latches unknown, and a
late-spawn process whose termination fails remains referenced so a later explicit
stop can retry its owned cleanup. Completing that cleanup does not settle an
unknown remote observation or publication.
Retirement is confirmed only when the captured process has an observed exit
code. A helper returning without raising is insufficient; an unconfirmed exit
keeps the process reference, records unknown and prevents replacement.

This library supplies no authenticated production observer, enrollment
projection, fleet publication ledger, installer or adoption. Local socket and
process tests qualify resource retention/cleanup, **not OpenSSH permissions,
remote authentication or deployed recovery**. Real OpenSSH qualification needs
an explicitly supplied isolated fixture with existing credentials; no key or
system sshd configuration is provisioned by this API or its tests.

## Windows proxy lifecycle

Managed commands, forwards, and probes use
`ssh_manager.proxy.create_ssh_subprocess`. On Windows, a configured
`ProxyCommand` runs in an owned loopback broker. OpenSSH launches a windowless
binary stdio client, which authenticates to that broker using a per-launch
capability. HostName, Port, credential-path expansion, and host-key checks stay
unchanged. The client and broker forward opaque bytes without a terminal or
text decoder.
Native Windows OpenSSH and Git for Windows retain their respective proxy-command
quoting and shell semantics.

Profile-derived Windows `ProxyJump` chains are resolved before transport starts.
Each hop uses the selected SSH executable and its own configured account, port,
identity and host trust, behind the same owned byte-transparent broker.

Each Windows launch starts inside a kill-on-close Job. By default a failed
Job assignment is logged and the process still runs. `require_job=True`
(default off) makes containment mandatory for the client and for every
process its broker starts, including ProxyCommand programs and nested
ProxyJump hops. A process whose assignment fails is killed and settled
before it ever runs: the launch raises, or the broker refuses that proxy
connection.
Comma-separated and profile-nested jumps are supported; cycles, malformed
specifications and chains exceeding eight hops refuse before a transport starts.
Hop configuration reads use the existing bounded profile resolver. Resolved
direct stages explicitly disable native proxy execution, so a later config read
cannot reintroduce an unowned jump. POSIX retains native jump handling.
Explicit `-J` and `-o ProxyJump` options are consumed into the owned route
before adding its `ProxyCommand`; other options and remote-command arguments
remain intact. Destination overrides retain SSH's first-value precedence and
`HostName` expansion of `%h` and `%%`, including options after the destination
but before the remote command. Cycle identity uses declared aliases, not resolved addresses,
so different network scopes may legitimately reuse an endpoint.
CLI `ProxyCommand`/`ProxyJump` selection retains its first-selected precedence.
Jump host/user tokens share the proxy token expander: `%%`, `%h`, `%n`, `%p`
and `%r` use the destination identity before hop-profile lookup. URI components
are decoded before token expansion, and earlier comma-separated hops receive
the same destination context before passing to the next stage.
Every Windows launch resolves its effective root through the existing
bounded selected-client resolver using the original argv, even with a cached
config and unchanged filename, or a plain programmatic configuration without
an explicit file. The implicit native profile can still supply routing for
that plain configuration; partial CLI overrides are not proof of a direct route.
Native profile matching and explicit overrides remain authoritative; every hop
uses the selected configuration file. This adds one fresh local root query per
Windows launch, including plain programmatic configurations.
With an unchanged profile selection, explicit programmatic fields and proxy
options remain overrides rather than cached file values. CLI selections take
precedence; choosing another `-F` file does not resurrect the previous
profile's programmatic overrides.
The imported runtime advertises this bounded selected-client probe contract as
`ssh_manager.proxy.WINDOWS_OWNED_PROBE_VERSION = 1`, independently of its package
version. Older consumers retain their existing API; a new Windows probe caller
must refuse an unavailable contract rather than guess that an older lookup/
launcher enforces it. Other commands and POSIX operation remain available.

Windows SSH roots and broker-owned proxy children omit Win32-OpenSSH's inherited
`c28fc6f98a2c44abbbd89d6a3037d0d9_POSIX_FD_STATE` environment key. That metadata
describes an ancestor's file descriptors, not the new redirected handles; passing
it through can silently break SSH stdio. All other ambient or explicitly supplied
environment entries are preserved without modifying the caller's environment.
An explicit empty environment stays empty. When the descriptor-state key is
absent, the original environment argument is left unchanged, including ambient
inheritance. POSIX environment handling is unchanged.

The broker lives in the calling process and closes with its SSH root.
`terminate_ssh_process_tree` also awaits broker cleanup on timeout or
cancellation. No persistent broker service or cached loopback port is created.
The Windows client requests strict GUI selection from `agent_procutil`.
Renamed or relocated physical GUI targets are accepted based on that selection
intent, not a filename check; an unavailable GUI interpreter is refused rather
than substituting the ordinary console fallback.
POSIX transports retain native ProxyCommand execution.

A self-contained client (`direct_stdio_command`) is spawned by an owner that
hosts no broker. On Windows, passing `broker_python` -- an interpreter that can
import `ssh_manager` -- makes a proxied route return
`<python> -P -m ssh_manager.brokered_launch <spec>`
(`ssh_manager.brokered_launch.brokered_command`). That helper launches the
verified client through `create_ssh_subprocess` with its own stdin, stdout
and stderr, so the broker lives in the helper for exactly the client's
lifetime and the owner exchanges bytes with it as with `ssh`. The helper never
writes to stdout and exits with the client's status (`128 + N` for a signal);
a malformed spec exits 2 and a launch failure 255, each with a value-free
message on stderr. On cancellation, or a POSIX SIGTERM, SIGINT or SIGHUP, it
stops the client's process tree and closes the broker first. The helper
takes its streams from the inherited operating system handles, not from
`sys.stdin` and `sys.stdout`, so a windowless `pythonw.exe` helper works
with piped stdio. On Windows it launches with `require_job=True`, so the
client and every broker child run in kill-on-close Jobs the helper holds,
and ending the helper ends them. A failed assignment exits 255 before
the client runs. Closing the client's stdin only sends EOF to the remote
command, so the session ends when that command exits; a command that
ignores EOF keeps it running. End the helper to stop the session
unconditionally. The spec carries only the argv and routing fields: no
environment (the helper and its children inherit the owner's) and no broker
capability, which the helper generates. Spawn the helper in the launch's
working directory with its returned environment. Its command line must fit
the Windows limit, or `brokered_command` raises `ValueError`.

The opt-in actual-client visibility and retirement lane is documented in
[the testing guide](../../docs/testing/optional-owned-windows-jump-probes.md).
Source contracts and a selected-client lane do not establish an installed rollout.

## As a Dependency

In your plugin's `pyproject.toml`:

```toml
dependencies = [
    "agent-ssh-manager @ file:///${PROJECT_ROOT}/../../libs/ssh-manager",
]
```

Or install both libraries into a development virtual environment:

```bash
uv pip install -e libs/agent-procutil -e libs/ssh-manager
```
