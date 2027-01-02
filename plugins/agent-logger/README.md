# agent-logger

The six declared command gates share fixed `agent-logger` command-evidence
identity, with native admission failures and same-interpreter application
forwarding through packaged support. Windows entry/report scopes are supported;
the POSIX automatic report worker stays disabled. Missing evidence assets warn
and retain the original dispatch path without provisioning. Records exclude
session contents, arguments, input and diagnostic values; application entry
does not establish sync or cold-store acceptance.

Reusable Copilot CLI **session logging** for the GitHub Copilot CLI,
packaged as a copilot-extensions plugin. It factors the reusable ends of a
session-to-log pipeline out of any single bespoke service:

- **Segmenter** — collate one Copilot session into context-ingestible
  Markdown digest chunks (`collate-session`, `read-session-digest`,
  `prepare-session-log`), and **ramp up into a dormant session**
  (`ramp-up-session`) — discover a worktree's most recent session, collate it
  ephemerally, and print a takeover brief so a fresh session can pick up the
  torch of one that can no longer be resumed.
- **Log renderer** — one voice-neutral, read-only `session-log-writer` agent
  that turns a manifest of 1..N sessions into structured Markdown artifacts
  for its caller to validate and persist, plus the
  `log-session` (interactive) and `process-backlog` (local batch) skills
  that drive it. Personality is never built in; repository organization config
  can declaratively supply optional voice-seam instructions
  (see [`docs/manifest-contract.md`](docs/manifest-contract.md)).
- **session-sync** — push raw session data to a configurable target: a
  `local` dotfolder, `onedrive`, `ssh`/`ssh-tunnel`, or a generic `ingest`
  endpoint. By default it archives only Copilot session state, can scope by repo
  allow/deny lists, and can fire a target-independent best-effort HTTP notify
  after a successful push. `session-sync health` classifies freshness and
  repeated partial passes for one machine or a filesystem-backed fleet, with
  JSON output and alert-friendly exit status. A bounded detritus policy detects
  Chromium-family user-data roots captured under session `files/`, excludes
  them from every transport, and removes stale copies from filesystem-backed
  targets without deleting the local source evidence. Its `rescue-push` source adapter validates
  provider-owned rescue captures, accepts only independently complete sessions,
  and projects them into the same target layout under stable venue keys, with
  host-authoritative generic per-session provenance. Configure with
  the `session-sync-setup` skill; run on demand, explicitly opt into a 4-hourly
  Scheduled Task (Windows), or deploy a systemd user timer (Linux).
  The provider-first [typed worktree-state collection library](docs/worktree-state.md)
  separately supports explicitly admitted owner exports, optional complete
  contributor provenance, fresh local readback, passive exact-repository
  provider discovery and policy-first managed export composition. Its existing-tick
  leg requires a separate explicit machine opt-in; remote archive acknowledgment
  and installed/native qualification remain open.
- **Background chronicling core** (`agent_logger.chronicle`) — an optional
  `agent-logger chronicle status | scan | tick` pass over a *synced* corpus. It
  discovers settled sessions, routes them by recorded origin, groups them into
  compact daily digest manifests, and reserves segment identities in SQLite so
  racing passes do not double-log. The plugin does **not** install a chronicle
  scheduler or job lease by itself; a host/runner owns scheduling and, when it
  wants real logs rather than manifests, runs the `session-log-writer` agent,
  persists its render bundle, and applies the configured landing policy.
- **Usage evidence and historical estimates** — scheduled sync preserves
  bounded per-session accounting; the read-only `agent-logger usage` pipeline
  extracts count-only transcript features and fits session-held-out calibration
  with explicit empirical uncertainty and unknowns. See
  [usage evidence](docs/usage-evidence.md) and
  [transcript estimation](docs/usage-estimation.md).

## Foreground command admission

The six payload-local commands select a completed owning runtime read-only,
then admit its exact interpreter through PATH-resolved UV with managed-only
selection, project discovery disabled and downloads forbidden. Ambient Python,
virtual environments and UV Python selectors cannot redirect the application.
Missing UV or admission support refuses before application Python and requires
explicit setup. The native installation-context evaluator, command/module
allowlist, scoped installation environment and existing first-use eligibility
remain authoritative. This exact-runtime admission is not the complete
independently declared project/environment launcher contract.

## Windows scheduling

The task enters the canonical native GUI finite-task host, then the
installation-local PowerShell binstub. It selects the completed runtime
read-only and admits that exact interpreter through setup-bound absolute UV,
with downloads and project discovery disabled. Missing preparation refuses
before application Python; neither Python nor UV needs to be on the scheduler's
PATH. This legacy exact-runtime admission does not yet implement independent
declared project/environment selection.

The native host suppresses console allocation, reports the sync command's exit
code and streams the latest run's output to
`<install-root>/logs/session-sync.log`. The existing 25-minute work allowance,
15-second cleanup reserve, 30-minute scheduler cap and four-hour cadence remain.
Explicit scheduling and task-only retirement recognize both legacy GUI-Python
and current native bindings without overriding independent disables or foreign
actions.

Install/update preserve Windows scheduling by default: a missing task stays
absent, and existing/custom triggers, actions and enablement are not rewritten.
No ScheduledTasks module, local-account setup or administrator rights are needed
for this default. On-demand `session-sync run --prune` remains available; this
does not disable logging or introduce a replacement scheduler.

The installation's own `<runtime>/config.yaml` can set
`windows_scheduled_task: preserve` (default), `enabled` (explicit 4-hourly
scheduling), or `absent` (retire only the owned task registration during
install/update). This field is installation-local, not a layered repository
preference. Invalid values and explicit scheduling query/removal failures are
errors. Existing disabled tasks are held, never reenabled by this policy.

For registration-only retirement without installing or selecting incoming code:

```powershell
pwsh -File plugins\agent-logger\scripts\install.ps1 task-retire -InstallDir <runtime>
```

`-DryRun` previews this action. Missing tasks are idempotent. Exact task name
(including the scoped-install suffix), root task folder, and the installation's
supported launcher action must match; foreign/ambiguous/legacy unsupported
actions are refused. A disabled task is retained because removing it would lose
its independent hold. Retirement neither stops a running sync nor removes
runtime generations, configuration, databases, logs or credentials. Full
`uninstall` remains a separate operation. Deliberately configured custom
scheduling remains operator-owned.

## Linux scheduled sync ingress

The systemd user service enters the installation-local `bin/logger-sync.sh`.
Explicit install/update binds absolute UV and publishes the native support;
ordinary starts inspect the existing completed-generation resolver and admit
that exact interpreter through managed-only UV with downloads disabled.
Missing preparation refuses before application Python rather than provisioning
or discovering Python/UV on PATH. This is legacy exact-runtime admission, not
the complete declared project/environment launcher contract.

The existing oneshot timeout, timer cadence, sync arguments, configuration
trust checks and working directory are unchanged. Unit serialization retains
literal installation roots, including spaces, quotes, dollars and percent
characters; uninstall recognizes the old and new owned service forms.
These source controls do not establish installed-host adoption.

## Rotating oversized event logs of inactive sessions

Copilot rotates a session's `events.jsonl` into `events.<n>.jsonl` archives
only while the session runs with `COPILOT_SESSION_EVENT_LOG_ROTATION_BYTES`
set. `session-sync rotate-events` applies that rotation to idle sessions that
grew large before the variable was set. It lists sessions at or above
`--threshold-mb` (default 100) and, with `--apply`, loads each one in a
headless `copilot --acp` with plugins disabled and re-selects its current
model. That makes no model call; it adds a few session events and lets the
runtime rotate the log itself. Sessions that are locked by a live owner or
written within `--min-idle-seconds` (default 1800) are skipped. The runtime
may decline to rotate a session whose history it cannot checkpoint; those are
reported as `declined` and left unchanged. Use `--session` and `--limit` to
narrow a run and `--json` for a machine-readable summary.

### Offline bounded chunking with verified ZIP backups

`session-sync chunk-events` splits oversized `events.jsonl` logs of idle
sessions offline without launching Copilot CLI. It streams the original lines
verbatim into bounded `events.<n>.jsonl` segments (default `--max-chunk-mb 100`)
and writes a compact standalone head `events.jsonl` starting at the latest
`session.context_cleared` or `session.compaction_complete` boundary. The head
retains every prior durable root `session.context_cleared` and reduced
`session.compaction_complete` marker (plus minimal post-clear recovery
witnesses when a compaction boundary follows the last clear), required session
state, anchored inline skill bodies, and binary assets, and verifies window
ordinal parity against `recovery/agents/*/checkpoint.json` before publishing.

By default, before mutating any session, `chunk-events --apply` writes and
SHA-256-verifies a lossless ZIP backup of the untouched `events.jsonl` under
`<agent-logger-home>/events-backups/<session-id>/` (override with
`--backup-dir`, or opt out with `--no-backup`). Keeping backups outside
`session-state/` and `archived-sessions/` prevents `session-sync` or `compact`
from overwriting them. Roll back a session to its untouched pre-chunk state
with `session-sync chunk-events --restore <backup.zip> --session <id> --apply`.

To repair already-chunked idle sessions whose head `events.jsonl` is missing
prior durable root `session.context_cleared` / `session.compaction_complete`
markers (while preserving every byte of post-chunk appended turns verbatim),
run `session-sync chunk-events --repair` (dry run by default; pass `--apply`
and optionally `--session <id>` or `--session-state-dir <path>`).

Chunking targets Copilot CLI startup/resume latency and memory by shrinking the
active head `events.jsonl`. It does not reduce total on-disk `session-state`
size today because archived `events.<n>.jsonl` segments stay uncompressed on
disk (plus the pre-chunk ZIP backups); use `session-sync compact` for
cold-session disk reclamation on old untracked sessions.

## Design principles

- **Personality- and layout-neutral.** Voices, output path templates,
  repo-local Markdown skeletons, and machine naming are configuration, not
  hard-coded. The plugin ships **no persona** — a repository opts into styling
  through manifest fields in its organization config.
- **Standalone runtime.** The plugin does not require a repo to be registered
  as an agent-worktrees harness. A session-start hook submits a background
  `stamp` request for the self-provisioning binstub when hooks are available, and the
  operational skills include the same readiness path for hosts that only load
  skills.
- **Local state stays local.** The runtime home (`~/.agent-logger/`, or
  `$AGENT_LOGGER_HOME`) holds digests, sync locks, deployment metadata, and the
  optional chronicle SQLite DB. It must never be a cloud-synced folder.
- **Three deployment topologies** from one plugin — see
  [`docs/deployment-topologies.md`](docs/deployment-topologies.md).

`install.ps1 uninstall` / `install.sh uninstall` removes the owned sync task or
timer, compatibility commands, runtime generations, payload snapshots and
generated dispatchers. Digests, configuration, session state, databases and
unrecognized root content remain for reinstall. `-DryRun` / `--dry-run`
previews removal without deleting those artifacts. The installer transaction
lock remains in place; uninstall does not purge the runtime home.
Removal requires the deployment manifest to identify Logger, or a Logger
project snapshot addressed inside that runtime home's snapshot directory.
Missing, malformed, foreign or externally redirected ownership refuses removal
before changing the task or commands.
Legacy removal also rejects installation-cell/managed metadata and a different
command source or lifecycle owner. It disables new scheduled starts, refuses
an active sync task/service or runtime process, and removes generations under
construction/retention custody. Persistent snapshot coordination inodes remain.
Validated stamped-only ownership is recorded in the existing deployment
manifest before destructive cleanup; ownership metadata is removed last so a
partial removal can be retried without requiring the deleted snapshot.
Uninstall helpers/interpreters must be outside removable content (the retained
installer staging area is allowed). Linux checks full current-user command
lines and refuses ambiguously attributed Logger processes, including PATH
launches through symlinked virtualenv interpreters; unavailable native process
inspection refuses removal.
Removal Python comes from the prepared exact UV-managed installer request,
never ambient Python, launcher registrations or an application runtime.
Missing UV, interpreter or bootstrap support refuses without acquisition.
Its executable and prefix/base-prefix closure must remain outside the removal
root, including lexical and resolved paths.
Actual legacy removal currently requires Linux or Windows process inspection;
macOS preserves state and refuses that unsupported inspection path.
Uninstall roots cannot contain `..` components. Relative selections are bound
before installer staging (and against PowerShell's provider location on Windows).
POSIX removal children use the shared finite-process supervisor so timeout
settlement completes before the caller releases its install/generation custody.

## Source-qualified runtimes

The legacy/default-root session bootstrap uses its packaged installation Driver
foundation, without requiring Python, `uv`, or Manager on the caller PATH.
First use submits `stamp`; deployed-runtime drift submits `install`, retaining
the canonical four-hour sync/prune task or timer reconciliation. `provision`
remains service-less and is not the bootstrap drift action. Healthy runtimes,
selected installation contexts and the shared bootstrap killswitch remain
non-publication no-ops. No-self-provision and pinned-context controls defer
publication; missing/skewed helpers, unsupported publication scopes and managed
deployment report explicit readiness failures without a direct installer fallback.

The 15-second hook returns one `{}`. Its launch acknowledgement names the
Driver diagnostic log, not a durable receipt or installation success. The same
ordinary queue/result records acceptance and the eventual outcome after the
caller exits; no separate bootstrap lock or age-based process reaper remains.
Cold-store provider registration (10 seconds) and exact-session guidance
(45 seconds) retain independent hook ownership and exact payload command identity.
The POSIX provider hook and both guidance wrappers inspect the declared prepared
uv-managed bootstrap interpreter. They never acquire Python or fall back to an
ambient interpreter; unavailable prerequisites quietly defer the hook with one
`{}`. The PowerShell provider writer remains native. Canonical unmaterialized
source references can use repository bootstrap support; incomplete shipped
payloads cannot borrow it. Windows guidance selection and its bounded UTF-8
writer reuse the existing hidden capture owner and share one deadline inside
the unchanged hook limit.
Git Bash enters the corresponding native PowerShell hook: provider registration
stays Python-free, while guidance uses the same managed selector and capture
owner as ordinary Windows invocation.

Native `stamp`, `provision`, `install` and `update` admit publication before
creating or reclaiming staging directories. An available bootstrap Python uses
the [shared source-qualified lifecycle](../../libs/payload-invocation/README.md#source-qualified-command-binding),
including live management-purpose custody and revalidation by the staged child.
POSIX legacy deploy-manifest refreshes also use its canonical manifest writer,
preserving and completing the original source's command reservation and binding.
PowerShell accepts `-BootstrapPython` to select an existing absolute interpreter.
Otherwise publication inspects the exact prepared uv-managed installer request,
without consulting ambient Python or launcher registrations. Absent preparation,
the canonical native deployment probe preserves missing-policy
and explicit standalone stamping and refuses managed or invalid policy without
installing an interpreter. Staged probes revalidate the original payload's
source and the canonical addressed root, including relative and trailing-slash
spellings. No environment boolean or staged-origin hint grants management
permission. Scoped installations check their own addressed root; command
catalogs and non-publication actions retain their existing contracts.
Waiting supervisors release replaceable payload working directories and script
handles while retaining the launch project's read context. Windows Bash retains
its existing requirement to launch outside the payload (for example from HOME);
the unsafe payload-CWD form refuses before staging, rather than pinning an
outer shell throughout installation.
PowerShell captures its filesystem provider location before rerooting, including
interactive `Set-Location` and relative install roots. Bash retains the exact
selected Python and Bash executables as absolute paths before leaving the launch
directory; a relative `PATH` entry cannot silently select another interpreter.

After publication admission and payload self-staging, explicit `install`,
`update` and `provision` prepare the exact managed installer Python through the
shared UV bootstrap provider.
Missing UV uses Astral's user-local prerequisite setup; no Python fallback or
Manager installation is required. Source identity, manifest and construction
supervision reuse that selection, independently of the application interpreter.
`stamp` only inspects prepared prerequisites when its source readers need Python;
`status` and removal do not acquire them. Raw source resolves the canonical
repository bootstrap support; materialized payloads use their own declared
copies. Existing native captures retain their finite selection/setup deadlines.
Package-only snapshots materialize the bootstrap provider, exact request and
native capture closure before rewriting their installer includes, so they do
not borrow support from the original checkout. Plain legacy stamping retains
its Python-free manifest/version comparison when no helper is prepared.
Application construction uses the shared managed-only Python 3.11 constructor,
independently of the exact installer request. Its construction-scoped bootstrap
environment excludes inherited Python selectors and unrelated UV project/config
selection; the caller's dependency-install environment and working directory
remain intact. Signed-base selection and completed-slot reuse are unchanged.
Feed discovery uses prepared installer Python and the canonical index reader,
not ambient pip/Python or a second configuration parser. Explicit UV choices,
caller-relative configuration and site prefixes retain canonical precedence.
Completed-slot reuse does not read dependency-feed configuration; malformed
configuration still refuses fresh dependency installation.
Snapshots include that reader's policy closure. Scheduled sync and removal
retain their separate contracts.

Both native installers accept a canonically prepared `runtime-source.json`
payload. They pin its full identity before the installation lock and revalidate
it before construction, completion and activation. Source generations are
non-editable, keyed by package version, full source commit and assembly hash;
ordinary package-only installs retain their existing version identity.

Deferred stamps retain the complete verified payload and vendor closure in an
immutable source snapshot, so first-use provisioning and the `session-sync`
command family remain usable after the publisher checkout is unavailable.
Legacy snapshots retain
[canonical frozen source evidence](../../libs/installation-context/README.md)
for fresh-process policy admission, including stamps made without Python.
The live deployment policy is never cached as permission in that evidence.
Generated compatibility wrappers and payload-local commands resolve a healthy
runtime before considering publication. Cold legacy commands submit the same
caller-independent Driver `provision` request and wait as observers; no outer
provisioning lock, status writer or foreground installer remains. The primary
and five auxiliary wrappers retain the exact selected snapshot, never an
arbitrary installed-payload fallback. The snapshot dispatcher and packaged
client must declare their queued-command support before cold invocation.
Publication and exact source/root/project are revalidated by the existing
canonical admission/execution owners.
Fresh legacy deploy-manifest publication uses the canonical command-binding
writer on both native paths, preserving the active lifecycle reservation
without an intermediate unbound manifest.
Reusing a completed package-version slot still health-checks and selects that
target, then reconciles its payload snapshot, command/task launchers and deploy
manifest. This also applies without source-qualified identity: a retry after
publication failure must refresh the receipt without rebuilding the immutable
slot. Publication refusals remain failures, not successful no-ops.

Healthy managed and installation-cell runtimes remain callable without
installer work, preserving the command's module arguments and exit status.
An auxiliary wrapper selecting an older dispatcher requires its existing
no-self-provision control and delegates in that explicit mode: the dispatcher
resolves its effective context/root, not the wrapper's global compatibility
root. A healthy cell remains usable
when the global runtime is absent; a healthy global runtime never authorizes
construction at a cold custom root.
Cold custom-root/cell construction remains explicitly unsupported through
this Driver recipe rather than silently using legacy-root policy. An older
resolver without the read-only contract or cold dispatcher/client without
queued-command support returns an explicit readiness error before state
writes; update/re-enable the plugin or use explicit installation management.
The bootstrap's drift `install` still reconciles task/timer registration;
command-side service-less `provision` does not register or start periodic
session processing. The manual `logger-commands` Windows/Ubuntu portfolio
qualifies actual emitted wrappers, caller loss, source independence and safe
installed consumers separately from host rollout.
Identical inputs reuse snapshots and completion evidence. Recovery requires an
exact current or last-known-good selector rather than ordering source hashes.
`agent-logger version` reports the selected source generation without changing
package metadata or its commit/build fields.
Reselecting a retained source generation refreshes its deployment manifest
without replacing immutable completion evidence.
Fresh activation publishes its required resolver bundle only after the target's
isolated CLI `--help` health probe succeeds, and before committing selectors.
The probe exercises the real entrypoint rather than only the package initializer.
Healthy retained source retries also reconcile that bundle, including an
already-selected generation whose deployed resolver files are missing.
Package-only snapshot construction explicitly propagates preparation, copying
and materialization failures even under conditional Bash callers. A failed
candidate is not published and does not replace prior payload/stamp redirects.
Custom POSIX compatibility writers and unit-file publication also propagate
required I/O errors through conditional callers; warnings from optional config
discovery and the update path's best-effort manager reload retain their existing
semantics. Native Windows resolver replacement uses `File.Replace` with a true
null backup argument, preserving an old resolver on a real sharing violation.
Custom file publishers refuse directory and symlink-to-directory destinations
before writing peers, recheck before rename, and reject unexpected staging-file
types. A directory collision is an error, never an implicit move into that
directory.

Native source-adoption smoke and boundary contracts live in
`tests/test_source_runtime_install.py`. Their default lane uses small assembled
payloads with the real native installers and canonical source/construction
helpers; it checks deferred command publication, immutable snapshot reuse,
distinct source commits and refusal boundaries without repeatedly building the
complete dependency graph.

The full release-materialization, non-editable installation, source-removal and
command/reuse proof is an explicit T3 lane: set
`COPILOT_EXTENSIONS_SOURCE_INSTALL_FULL=1` and pass `--allow-explicit-tiers` to
the repository test runner. Source isolation/reuse and failed-candidate
preservation are separate tests sharing one real healthy installation per
plugin. Select both contracts for one plugin per bounded invocation with
`-k "(stamp_provision_reuse or failed_source_candidate) and agent-logger"` or
`-k "(stamp_provision_reuse or failed_source_candidate) and agent-vault"`;
the 240-second item and normal runner group budgets are unchanged.
Its isolated HOME is a sibling of the synthetic publisher marketplace, not a
descendant, and the entire original publisher is moved out of reach before
commands run. This preserves marketplace provenance checks instead of asking a
runtime snapshot to impersonate a declared marketplace payload.

## Status

**0.1.1-dev series — alpha.** Shipped and usable: the segmenter, session-sync
(5 targets + installers), the log-writer/ramp-up agents, the `log-session`,
`process-backlog`, `ramp-up-session`, and `session-sync-setup` skills, and the
optional background-chronicling core with its session-source + log-sink seams.

## Quick start

1. Enable the plugin in Copilot CLI. In a plain host, run `agent-logger version`;
   if the runtime was only stamped, the binstub self-provisions on first use and
   prints `::agent-provisioning::` while it builds.
2. For one-off logs, use the `log-session` skill for the current session or
   `process-backlog` for a local batch. Both hand a manifest to the neutral
   `session-log-writer` agent.
3. To archive raw sessions continuously, use `session-sync-setup`, choose a
   target in `~/.agent-logger/config.yaml`, verify with `session-sync doctor`,
   then install the 4-hourly timer (`scripts\install.ps1 install` on Windows or
   `scripts/install.sh install` on Linux/WSL).
   To publish host-side provider rescues through a single-writer,
   compare-and-set `local` filesystem target, see
   [Provider rescue source](docs/architecture.md#provider-rescue-source) for
   host-qualified publication and legacy compatibility.
   Use `--verbose` to see exact older/revalidation/rejected reasons. The
   checkpoint is `$AGENT_LOGGER_HOME/rescue-sync/checkpoint.json`; removing it
   resets ingest ordering without deleting destination evidence. Provider container renames
   intentionally create a new venue identity because the current key includes
   the provider-visible container name. Host-recorded capture provenance owns
   routing; rescued `origin.json` is retained only as `rescued-origin.json`
   evidence. Independently complete sessions may be accepted from a partial
   capture, while missing/invalid event streams are rejected visibly. Rescue
   capture-ID fingerprints remain as compact durable tombstones after provider
   retention, and checkpoint rewrites are size/record bounded before atomic
   replacement. A rescued `agent-worktrees.json` sidecar is accepted only as
   bounded schema-v1 data whose session ID matches its enclosing directory; it
   remains inert restored evidence at the destination. Invalid or newer
   sidecars are omitted without discarding the session, and every rescued
   session receives a restored-origin marker. Venue pushes remain isolated, but
   any target failure makes the
   final command nonzero. Rescue destination pruning is not yet wired to
   `sync.retention_days`.
   Use `session-sync health --max-age-hours 12 --partial-threshold 3` for one
   machine, or add `--fleet --json` on a filesystem-backed hub. Repeat
   `--machine NAME` to restrict a fleet alert to active machines. A fresh
   one-off partial result is degraded but exits successfully; stale metadata,
   unreadable/missing metadata, and a partial streak at the threshold are
   unhealthy and exit nonzero.
   `session-sync status` reports the number, size, and bounded path sample of
   generated browser-profile roots omitted by the latest filesystem sync.
4. For takeover, use `ramp-up-session`; it delegates the transcript-heavy read
   to the neutral `session-rampup` agent by default.

When agent-worktrees exposes a valid open effort binding, takeover is
effort-first: the effort README supplies the durable objective, plan, journal,
and completion gate. Session history is read only as needed to recover the
predecessor's immediate delta. Standalone worktrees retain the bounded
checkpoint-and-digest reconstruction path.

Payload commands retain legacy-mode compatibility when marketplace provenance
is unavailable: missing/default-false policy or an explicit global `false`
without marketplace overrides may use an active, untransferred legacy root.
Invalid policy, explicit installation contexts, scoped overrides, and ownership
tombstones remain blocked. The policy schema is documented in
[`docs/install-contract.md`](../../docs/install-contract.md#user-policy-schema).
The compatibility exception requires the resolver's explicit null tombstone;
an incomplete legacy status is not proof that ownership remains untransferred.
Policy read-back rejects null/non-object installation modes and reports read
failures without echoing policy contents.

## Documentation

- [`docs/architecture.md`](docs/architecture.md) — components + data flow
- [`docs/deployment-topologies.md`](docs/deployment-topologies.md) — local
  skill / local timer / fleet hub
- [`docs/manifest-contract.md`](docs/manifest-contract.md) — the log-writer
  manifest + closing-remark injection seam

## Configuration

Complete files, options, scopes and protected boundaries:
[configuration reference](docs/config-reference.md).

Layered: built-in defaults → trusted repo-local
organization config (`.agent-logger.yaml` / `.agent-logger.yml` /
`.config/agent-logger.yaml` / `.config/agent-logger.yml`, `log:` block plus
schema v3's single `sync.local_path` field)
→ trusted bound knowledge organization → `$AGENT_LOGGER_HOME/config.yaml`
→ owner-selected repository+machine organization
→ `AGENT_LOGGER_*` environment overrides. Repo-local config is only honored
for a checkout that is both a project registered with `agent-worktrees` and
currently on that project's registered default branch -- see
[`docs/manifest-contract.md`](docs/manifest-contract.md#trust-gate-only-a-registered-projects-default-branch-is-honored).
Inspect runtime config with:

```
agent-logger config
```

Inspect the repository organization fields exactly as they enter a writer
manifest with `agent-logger organization`.

Aggregate operational policy is a separate surface. Machine admission lives
under `aggregate:` in `$AGENT_LOGGER_HOME/config.yaml`; each admitted
authoritative checkout may publish
`.copilot-extensions/agent-logger/config.yaml`. Inspect the same compiled plan
used by aggregate diagnostics with:

```
agent-logger config --resolved --json
agent-logger doctor --json
agent-logger chronicle status
```

These commands are read-only. `config --resolved` and `doctor` exit non-zero
when the complete plan is unauthorized; `chronicle status` remains a successful
status read and exposes the decision under its `aggregate` field. Checkout
identity, default-branch state, declaration provenance, machine selectors,
normalized claims, resource readiness, and conflicts are resolved before any
later execution integration can perform side effects.

To inspect an explicitly selected synced corpus without changing configuration,
catalogs, or source files:

```bash
agent-logger corpus inventory --root /path/to/corpus
agent-logger corpus inventory --root /path/to/corpus --include-sessions
```

The root contains source directories, each with `session-state/` and/or
`archived/`, including legacy and qualified provider groups. JSON reports
per-source live/archive counts, total source-qualified observations, and errors.
`--include-sessions` adds session IDs and representation kinds; it does not emit
transcripts. Missing or unreadable roots and source validation failures set
`complete: false` and exit nonzero; counts in an incomplete report are partial.
An empty readable corpus is a successful zero-count inventory.

This is an explicit on-demand inventory, not a periodic refresh or index.
It uses the shared archive reader's live precedence and overlap validation,
without repository, settle-window, or already-journaled filters. Counts cover
primary session stores, not rescue snapshot versions; they do not claim logical
alias deduplication, full archive-content integrity, or available usage meters.
It is not a point-in-time snapshot: a concurrently updated corpus can change
during traversal. `complete` means the observed traversal finished without
errors, not that every session's content or concurrent publication was verified.
Ordinary single-archive discovery does not decompress transcript contents;
conflicting compressed representations still require shared content validation.

To measure one task carried by an ordered chain of sessions -- a session plus
the successors it handed off to -- from their event logs alone:

```bash
agent-logger metrics --json <session-id> [<successor-id> ...]
agent-logger metrics --json --until 2026-01-31T17:00:00Z <session-id>
```

The JSON report gives the kickoff, the wall-clock duration to the cutoff or the
last logged event, the agent's working time without time spent waiting on the
user (`ask_user` answers and permission prompts), and user and agent turn
counts, per session and in aggregate. Sessions resolve like `session-fetch`, so
live, archived, and synced sessions measure the same; no message or tool
content is read or emitted. A chain with an unavailable session, or without a
prompt, reports `status: unknown` with `null` metrics and exits 1 rather than
reporting a partial or estimated measurement. See
[`docs/session-metrics.md`](docs/session-metrics.md) for the measurement rules
and schema.

Repository files declare a `schema_version` (an omitted version is treated as
the current schema, 3 as of this release) and may set `log.root`,
`log.path_template`, `log.timezone`, `log.note_marker`, `log.template`,
`log.narration_style`, `log.exemplars`, and `log.closing_remark`. Schema v3
additionally allows a single `sync.local_path` (an absolute path, the same
value for every machine in the fleet) -- no other sync setting, machine
identity, or credential is ever repo-configurable. Invalid or unsafe
configuration fails explicitly instead of silently falling back.

### Discovering a fleet config repo for the scheduled sync

Accounting enumeration ignores dot-prefixed internal
metadata directories under `session-state`; invalid session identities still
fail explicitly.

Accounting capture reads at most 32 sessions per batch and splits batches that
exceed the existing per-read row budget. Large corpora therefore retain complete
per-session evidence without increasing read limits. A single session exceeding
that budget still fails explicitly; healthy sibling batches continue.

The scheduled sync (a systemd user timer on POSIX, a Scheduled Task on
Windows) uses its installation directory, not a caller's repository, so it can't
rely on CWD-based repo-local config discovery the way an interactive shell
does. To still pick up a fleet repo's schema v3 `sync.local_path`
declaration, set `config_repo: <name>` in
`$AGENT_LOGGER_HOME/config.yaml` at install time -- `<name>` is a project
name resolvable via `agent-worktrees repos find`. When set, the installer
(`install.sh` / `install.ps1`) resolves that project's checkout, validates
it against the same registered-project + default-branch trust gate as
normal discovery, and wires the resolved config file into the scheduled
unit/task as `AGENT_LOGGER_REPO_CONFIG`. Leaving `config_repo` unset (the
default) only omits *repo-local* discovery for the scheduled run -- the
generated unit/task still sets `AGENT_LOGGER_HOME`, so the scheduled sync
continues to read the machine-local `$AGENT_LOGGER_HOME/config.yaml` (and
any `AGENT_LOGGER_*` environment overrides) exactly as it always did; only
a fleet repo's own `sync.local_path` declaration is unreachable without it.

## License

MIT
