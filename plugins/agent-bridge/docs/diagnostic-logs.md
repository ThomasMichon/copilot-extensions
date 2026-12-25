# Application diagnostics and local discovery

`agent-bridge logs` returns read-only JSON discovery from the existing
`effective_config_dir()` and `install_dir()` owners. It creates no directories,
contacts no daemon, starts no worker and returns no log contents. Active and
UTC/unique archived application files live under
`<effective-config-root>/logs/diagnostics/daemon.jsonl`. Elevated/alternate config
roots stay distinct. Missing files and unknown write health are explicit.

The inventory also exposes known native stdout/stderr, lifecycle, boot-trace
(including its explicit override), reconcile and fallback locations, labeled
**not managed by this application handler**. Session/event databases and
ownership receipts are authoritative state, not log-expiry targets.

## Command-entry evidence

The required-context runtime gate selects its packaged `command-errors.pyz`
for ordinary commands. The existing same-interpreter entry owner retains
nonzero module exits, exception classes and explicit producer-shaped reports
without redirecting streams, spawning a supervisor or changing application
arguments. POSIX still replaces the shell with the selected interpreter.
The isolated versioned-readiness probe keeps its separate launch protocol.
Daemon identity checks recognize the fixed absolute archive entry and exact
Bridge protocol, not an archive name buried in another process's arguments.

This evidence is independent of daemon application logs:
`~/.copilot-extensions/logs/diagnostics/commands/command-errors.jsonl`.
The shared [command evidence contract](../../../libs/process-telemetry/README.md)
owns bounded `recent` discovery through the archive, privacy and retention.
Argument values, stdin, raw exception values and arbitrary console output are
not archived. Parser failures retain the actual nonzero result, not potentially
private diagnostic text. On Windows they additionally retain a fixed parser
classification. On that platform the archive's bounded
stdlib adapter also observes error-level logs, worker-thread exceptions and
unraisable exceptions as metadata, including exit-zero reports. Caught errors
without one of these reports still need their own explicit producer adapter.
POSIX automatic reports are not activated in this slice; it retains the
existing explicit/terminal evidence without changing native fork or signal
owners. Archive `recent` metadata makes that reader-platform support explicit.

An absent archive warns before invoking the original module. A failing archive
or application is never retried. PowerShell additionally retains its existing
native completion record, so a failed module can produce evidence at both
boundaries. Missing storage warns without replacing the primary error.
Abrupt process termination and unobservable interpreter/exec failures remain
incomplete coverage, not successful command evidence. No new receiver options
or service activation are required.

## Actual owner and compatibility

The explicit daemon `start` entrypoint adopts both existing Bridge logger
namespaces (`agent-bridge.*` and `agent_bridge.*`) after `uvicorn.Config` performs
its actual `dictConfig` boundary, which closes existing handlers. Installing the
writer before that boundary would leave a closed queue on a serving daemon.
Ordinary CLI invocations do not configure application files.

The entrypoint owns closure through its existing `try/finally`, including startup
failure. Logging initialization errors produce a bounded stderr warning without
replacing the primary startup result. No service/routing/activation/termination
authority changes. A closed writer still blocked in its sink is never replaced
with another owned worker.

Owned application loggers stop duplicating their records through the synchronous
root stream handler. Consumers of the former raw/text destinations must select
the new application files through `logs`. Native launch handles and their paths
are neither renamed nor truncated; stdout/stderr, third-party/root logging and
session-child diagnostics are not adopted by this change. No transparent text/
JSON compatibility or complete native capture coverage is claimed.

## Async producer and storage policy

The actual application adapter reuses the optional shared
`process_telemetry.diagnostic_logs` policy used by Dispatch, through the existing
bounded `BufferedSink`. There is no second collector, daemon or logging registry.

Producer work is bounded primitive copying and a nonblocking queue offer:
no handler mutex wait, message formatting, filesystem operation or history scan
runs on the asyncio serving thread. Nonprimitive arguments (including Path and
exception objects used by existing failure callsites) become explicit bounded
type placeholders, never repr/str/equality calls; long primitive arguments are
clipped to the copier's string limit. `argument_adaptation` records that context
loss without dropping the whole failure. Unsupported/oversized envelopes,
contention, overflow, callback failure and abandoned work are observable losses. The existing
queue holds at most 128 records plus one 32-record drain batch, with the copier's
primitive/string limits and 64 KiB per-record serialization estimate. These are
not heap-size or lossless-delivery guarantees. Worker formatting rejects dynamic
or over-512 field width/precision and over-8192-character results as failed
callbacks, rather than allowing a small format string to allocate unbounded output.
The validator parses every complete conversion and rejects nested-parenthesis
mapping keys before interpolation, rather than relying on a partial regex match.

The worker formats approved primitive arguments and writes UTC `ts`, service,
component, logger, level, PID, existing OS process-start token (null if unknown),
imported runtime version and actual interpreter prefix. Only explicit
operation/correlation/generation extras are copied. Exception diagnostics contain
the type and up to eight frame locations, without raw exception arguments,
exception objects or source-line reads. This is not a replacement for a full
native traceback or a generic redactor; caller-owned privacy adapters remain
authoritative.

Startup maintenance runs on that same worker before its first batch. Normal
maintenance uses its existing per-batch/idle iteration and existing stop wait:
no separate timer/task/thread and no change to the protected application heartbeat.
The worker debounces maintenance and applies the same exact
UTC 30-day record-age policy, cutoff equality, future/skew handling, interrupted
tail isolation, archive pruning and protected unknown timestamps as Dispatch.
Both active and archived application records are maintained while quiet.
The debounce includes failed attempts, so unavailable storage is not retried on
every idle iteration. Explicit owner force retry remains available off-path.

The consumer injects its existing operation lock. Its two-second retry deadline
is **worker-only**, not a serving-thread lock wait or a hard deadline on kernel
filesystem I/O. A slow/stuck storage call can occupy at most the existing worker;
producers continue with bounded loss. Closing rejects new work and abandons
queued diagnostics without join, flush or retained-descendant EOF waits.

On eligible maintenance, the same worker writes an ordinary application JSONL
record containing `diagnostic_buffer_callbacks` and the sanitized storage error
class. This keeps loss observations discoverable in the existing log output,
without a status registry, new endpoint or any change to the protected health
wire response. Counters include maintenance callbacks; successful callback
returns do not prove durable persisted records. The in-process owner also has
`logging_status()`/handler statistics. Read-only `logs` discovery cannot prove
another process's write health. None of these observations establishes serving
generation, activation success, process authority or rollout permission.

## Provider target refresh failures

If a stopped session's request overrides are missing or invalid, or the
provider target cannot be resolved, Bridge logs a warning and records a
`provider_target_refresh_failed` event in the session history. Provider
configuration details stay out of the HTTP response and event. If the running
runtime differs from the selected slot, or the session records a newer Bridge
version, the HTTP 502 and event name both versions and recommend running
`agent-bridge service restart`.

## Serving watchdog

An independently observed serving-watchdog stall remains a separate unresolved
boundary. These source tests prove the bounded logging path under controlled
contention/storage/history/shutdown cases; they neither identify that stall's
cause nor constitute a live fix.

The watchdog offers probe failures, replacement requests/outcomes and terminal
reasons to one explicitly owned emergency `BufferedSink`, initialized while
arming the watchdog. Producers only offer bounded primitives: event names are
clipped to 64 characters, details to 512; exception details contain the class,
not arbitrary exception formatting. The offer performs a bounded recursive
primitive copy, including UTF-8 encoding for size accounting, under a 16 KiB
copier budget; it performs no JSON serialization or I/O. This budget is not an
exact heap-size or persisted-file-size guarantee. Config/path resolution,
logfile JSON serialization and open/write/close all run on the writer, never
on the decision thread. The queue holds at most 32 records plus one in-flight
record. Missing/unavailable, invalid, full, contended or closed sinks are
lossy and never gate supervision, replacement scheduling or exit.

The worker appends to `<effective-config-root>/agent-bridge-watchdog.log`, with
the originating PID and epoch-nanosecond timestamp, and rotates that file in
place once it reaches the shared daemon-log size cap (default `10 MiB`, `3`
numbered `.1`–`.3` backups via `agent_procutil.log_rotation`). A replacement request is
**offered before launching** the replacement, but durable persistence before
replacement or hard exit is not guaranteed. Native stdout/stderr setup cannot
truncate this separate file; abrupt exit can still lose accepted records.
Terminal and replacement diagnostics perform no synchronous logging or stderr
flush before the lifecycle action.

The watchdog runner owns closure through `finally`, rejecting/abandoning queued
work without flush or join. Initialization is attempted once per process; no
closed, failed or blocked writer is replaced, even if its thread later stops.
A storage stall can occupy only that one writer while watchdog decisions
continue. No collector service/process is added. This emergency file remains
separate from the application queue, has bounded size-based rotation rather than
time-based age retention, and creates no missing parent. Discovery through
`logs` includes it (including rotated `.1`–`.N` segments via `*.log*`); its
existence does not establish a stall's cause or successful recovery.

Native `agent-bridge.log` and `agent-bridge-err.log` capture files (and the
elevated sub-daemon's `elevated-daemon.log`) are likewise size-rotated in place
(default `10 MiB` per segment, `3` backups `.1`–`.3`, configurable via
`COPILOT_EXTENSIONS_DAEMON_LOG_MAX_BYTES` and
`COPILOT_EXTENSIONS_DAEMON_LOG_BACKUPS`) both when `agent_procutil.spawn_daemon`
opens them at launch and periodically off the serving thread while the daemon
runs (independently of session-maintenance readiness or database reaping). Each
daemon role rotates only capture logs whose open stream descriptors it owns, and
rotations are serialized per path across threads and processes. `agent-bridge
logs` discovery remains read-only and enumerates rotated segments via the
existing `*.log*` patterns.

The generated Windows `start-agent-bridge.ps1 -ResolveOnly` prints its actual
selected interpreter and exits before PID handling, CWD/environment changes,
log setup or process startup. Normal scheduled and direct daemon startup use the
[platform Python cache policy](../../../libs/agent-procutil/README.md#platform-cache-provider-contract)
outside durable tool state and immutable slots; unsealed or older providers
disable bytecode writes.
The read-only selection observation does not prove service health.

## Deliberate retained-spool adoption

The direct Python `telemetry.make_retained_spool_sink(directory)` is an explicit
opt-in for an owner-provisioned **new** `directory/retained/` namespace. Existing
`make_spool_sink`, configured spool paths and the one-write append contract are
unchanged and unretained. The owner must exclude old/nonparticipating writers,
maintain quiet sinks and expose `sink.inventory()`. Missing parents are not
created. Producer fields and existing epoch-millisecond timestamps remain intact.
See the [shared API contract](../../../libs/process-telemetry/README.md).

## Remaining owners and activation

#8377 remains open. `service_process_cli._launch_bridge_daemon` still passes
`agent-bridge.log` and `agent-bridge-err.log` into `agent-procutil` native capture.
That lifetime owner must expose per-stream locations, timestamp coverage,
process/runtime identity, completion/protection and degraded capture before safe
age retention can be claimed. Prove dual-stream draining, inherited handles and
retained descendants; an application queue is not that adapter.

#8370 retains bootstrap/installer-attempt discovery and protected active/incomplete
attempt semantics; #6812 retains progress formatting. No interface implementation
from those owners is supplied or pre-patched here. Lifecycle/bootstrap, other
native/session writers and Fleet/container deployment sinks also remain open.

After release, only an explicitly authorized existing update and service
lifecycle flow may activate this source. Verify the actual imported process,
health counters and log readback. Source merge, a payload refresh or an HTTP
health response alone is not running-state qualification. Linux/macOS and live
external lanes remain separate where not exercised.
## Configured retained telemetry

An explicit alternative in the convention-located `telemetry.json` is:

```json
{"retained_spool": {"directory": "<absolute owner-provisioned base directory>"}}
```

Substitute an absolute filesystem path. The existing owner must provision a new
exclusive `directory/retained` first; neither the loader nor producer creates it.
Do not share this namespace with legacy/nonparticipating writers. The active
file is `directory/retained/agent-bridge-telemetry.jsonl`; UTC-named archives,
exact elapsed 30-day retention and record timestamps use the shared policy.
Missing `ts` becomes integer epoch milliseconds at bounded producer admission,
before any delayed draining; existing producer fields remain
unchanged. Unknown/out-of-range timestamps stay retained with degraded evidence.

The retained object accepts exactly `directory` and is mutually exclusive with
top-level `sink` or `spool`, even empty ones. Relative/empty/non-string paths and
mixed/unknown retained options are rejected with a content-free warning. Existing
zero-argument `sink` factories, legacy `spool` paths and failure/fallback behavior
are unchanged when the new key is absent. No legacy file is adopted or rotated.

The loader selects one existing owned `BufferedSink`. Its worker constructs the
retained sink, verifies the preprovisioned namespace, and performs startup and
busy/idle maintenance. `True` means selected/pending, not persisted or healthy.
Asynchronous initialization failure warns without replacing primary startup;
the optional buffer reports failed callbacks. Producers never wait on history,
storage or file custody. Clear/replacement rejects immediately without joining;
if a previous worker remains alive, replacement fails open instead of creating
a second one. Cleanup compares current configured ownership and clears it under
the existing slot configuration lock, never clearing a concurrently selected
legacy/custom replacement. Retry configuration after that worker exits. The daemon command
owner closes this configured buffer in its existing `finally`; embedded callers
must call `clear_telemetry_sink()` at their own lifecycle boundary. No captured
ASGI/wire owner or health response is changed.

`agent-bridge logs` includes a `telemetry` inventory from configuration and file
metadata only: active/archive locations, policy, namespace provisioning and
`write_health: "unknown-from-discovery"`. It never imports a custom factory,
reads event payloads, creates files or treats configuration as live proof.

### Native configuration-only preview and apply

The selected Bridge runtime exposes `agent-bridge telemetry capabilities`.
Its `process-telemetry.retained-configuration/v1` declaration supports preview
and confirmed apply; it does not advertise a running daemon's capabilities.
An older runtime may reject this new discovery command. Callers must then report
this optional configuration operation as unsupported, not write the file
themselves or replay an effectful fallback.
Both payload launcher variants resolve telemetry commands without provisioning.
A missing selected runtime refuses before installation or parser execution
(exit 1); unavailable or invalid installation-context support can refuse with
exit 126. Explicit installation management remains a separate operation.

```text
agent-bridge telemetry retained --directory <absolute preprovisioned base>
agent-bridge telemetry retained --directory <same base> --apply --confirm <preview confirmation>
```

Output is always JSON (`--json` is accepted). Preview reads at most 64 KiB of
strict UTF-8 object JSON, with duplicate keys and nonfinite values rejected.
UTF-8 BOMs and UTF-16/32 are rejected like the native loader, including when the
retained values otherwise match. It creates
no directories, lock files or spools. The configuration root and the complete
`directory/retained` path must already be plain, unlinked directories. Linked,
nonregular or multiply-linked configuration files are refused.

Apply binds confirmation to this runtime's native configuration target, current
file bytes and identity, directory identities, requested directory and current
environment sink. It rechecks those inputs under the existing native
`OperationLock` and writes atomically through the strict configuration I/O owner.
Other top-level configuration fields survive. Existing `sink`/`spool` declarations,
an environment sink or a different retained directory are preserved by refusal,
not overwritten. An unchanged retained configuration is not rewritten.
Concurrent participating writers use the same retained `telemetry.json.lock`;
this is not exclusion against arbitrary external editors or filesystem attacks.

The additive `input_fence: 1` capability admits repeated
`--if-input <absolute file> <sha256>` pairs. At most eight exclusive plain files
of at most 256 KiB each are read. Exact bytes, file and directory identities
enter the confirmation and are rechecked under the producer lock before its
write. No input is executed or modified. A consumer must discover this capability
on its selected runtime before using the option. Inputs that name or alias the
native configuration target or its writer lock refuse before confirmation or
lock acquisition. The original v1 declaration
without it does not support guarded adoption. This is a local write-boundary
check, not a transaction spanning independent input writers.

Exit 0 means previewed/configured; exit 2 means refused, invalid, stale,
contended or unsupported syntax. `activation: not-requested` and
`write_health: unknown-from-configuration` remain explicit. Apply never calls a
factory, selects a buffer, starts/reloads a service, creates a namespace, enrolls
a job or publishes telemetry. A later activation requires its existing owner
and independent authority. Configuration confirmation is not that authority.
An error before the atomic writer reports `write_outcome: not-applied`; an
exception after entering that writer reports `unknown`, since replacement may
already have occurred. Do not retry an unknown write blindly.

This is a provider-first additive boundary: existing loader, `logs` and legacy
factory behavior remain unchanged. No consumer is made to require this command
in the same release. Consumers select v1 support from the executable they
actually invoke and preserve a pre-effect unsupported result after rollback;
there is no older equivalent confirmed-write contract.
