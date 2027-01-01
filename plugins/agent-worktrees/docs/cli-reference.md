# Agent Worktrees -- CLI Reference

```bash
agent-worktrees <subcommand> [options]
```

If stdout fails, the byte count describes output delivery, not the operation's
outcome. Retry a read-only command in a fresh terminal. For a command that
may have changed state, inspect or reconcile its original result or receipt
before retrying, even if no output bytes arrived.

## Legacy management launchers

Legacy global management launchers select external Python bytecode through the
[canonical cache policy](../../../libs/agent-procutil/README.md#platform-cache-provider-contract).
An unchanged completed installation reuses its recorded namespace; changed
completion or distribution evidence selects another. Unsealed runtimes and
older providers use `-B`, without allocating an invocation cache. Native selector replies use
ASCII-safe JSON so Unicode paths do not depend on the console's encoding.
This changes no account/ownership
checks, command deadlines, runtime selection or immutable slot bytes.

## Worktree listing and archives

Ordinary `list` output excludes semantic archives, including archived records
whose checkouts remain. `--all` explicitly includes archived and missing
checkouts; combine it with `--tracking-status archived` for archive inspection.
Other status/platform/identity selectors retain their existing meaning.
This applies to plain, JSON, cached and current/feed listings. Listing does not
delete or rewrite archived identity, lineage or session history.

## Explicit status refresh

`worktree-status-bundle --worktree <id> --force-refresh --json` requests fresh
facts for one exact worktree. If resident Git observation is blocked and its
liveness fact is unavailable, the resident independently verifies the current
record's native mux and session locks. Only that fact gains fresh confirmation;
Git and other unavailable facts stay unconfirmed, and the resident cache is not
rewritten. A live or inconclusive native verdict still cannot authorize a cold
prompt. Ordinary cached reads do not perform this extra probe.
Bundles withheld by the resident Git observation scope include optional
`availability: {"status": "pending", "reason": "..."}` metadata distinguishing
cleanup pending, busy, retiring, and unavailable observations. The metadata
explains missing or last-known facts; it does not confirm liveness or identify a
specific worktree as the cause of project-wide cleanup. Consumers of older
responses without this metadata must still require explicit fact confirmation.
Forced and ordinary work are separated by the resident's coalescing boundary,
including callers that use the legacy shared request key. Worktree ACTIVE means
a live Copilot PID lock whose recorded session CWD is the checkout or a
descendant, with platform-appropriate path normalization. macOS identifies
the locked process through a bounded native per-PID argument query, not Linux
`/proc` or a child process. Unavailable identity remains unknown. Mux occupancy is a
separate fact: the selected `psmux` or `tmux` session listing is matched by exact
session name. An unrelated mux server process does not invalidate that listing.
Failed or malformed listing evidence remains unknown, not confirmed absence.
When registered Copilot ownership cannot be observed, rows publish
`session_lock_live: null` with `session_lock_observation_unavailable: true`,
not a confirmed negative. Known-positive sessions remain visible. Pickers do
not revive older activity hints, and Sync refuses unknown ownership before
advancing a checkout.
A mux-only worktree is not ACTIVE and may be logically finalized. Physical
removal still checks mux/process occupancy and retained data independently.
`finalize --retain-checkout` does not require mux absence; its source and
obligation checks still apply. Ordinary display helpers retain their existing
best-effort fallback.
Overlapping request and background refreshes use per-worktree publication
generations: an older computation may finish its own response, but cannot
replace a newer generation's cached or durable facts or renew their age.

## On-demand PR associations

Ordinary `worktree-status-bundle` responses add the optional
`companion_pr_observations` declaration: contract
`companion-pr-observations-v1`, version 1, option `--pr-associations`, and
passive snapshot schema `agent-worktrees.pr-snapshot`, version 1.
This is the executing CLI's support, not the resident's generation or fresh
provider evidence. Ordinary reads keep their existing six facts and omit
related-PR binding discovery.

After finding that declaration, a consumer may request
`worktree-status-bundle --worktree <id> --pr-associations --json`.
It retains the original cached/core bundle and adds the independently timed
`facts.pr_associations` fact. The version-1 `agent-worktrees.pr-associations`
value identifies the exact project, worktree and stored `creation_nonce`,
with `available`, `complete`, `associations` and `omitted`.
Each association retains its stored `pr_id`, `pr_revision`, `provider`,
target `repo`, `number`, `url` and `recorded_state`. Its separate `binding`
reports `available` and either the registered provider/repository,
configured `api_base` and effective `endpoint`, or a bounded reason.
Binding availability means that target can be selected for the existing read;
it is not authorization, provider reachability or observation freshness.

Discovery projects at most 24 associations, with explicit omissions, within
the existing 1 MiB body budget, measured using the actual versioned, indented
stdout envelope and newline. One invocation shares one fresh configuration
acquisition scope and one strict registry snapshot across association targets.
Concrete failed configuration acquisitions, including malformed related files,
suppressed related-overlay failures and failed/malformed/lossy committed inputs,
cannot qualify fallback bindings. Related-file diagnostics join the active
configuration acquisition without changing the loader's fallback values or
legacy exception behavior.
Classification fails closed: any indeterminate acquisition outcome, including a
malformed or unreadable installation context and any unrecognized failure
reason, makes the binding unavailable. Only recognized owner-provenance gaps,
where a value was acquired but its complete provenance cannot be proven, are
not configuration value failures.
It performs no credential/forge read, Git remote discovery,
Git fetch, service startup or canonical write of its own; the status command's
existing Git/liveness/bootstrap behavior is unchanged.
Duplicate YAML keys in record evidence and malformed or duplicate-key registry
sources remain unavailable; they cannot overwrite earlier evidence into an
empty success or silently select a related fallback. Hosting inputs use the
same surrounding-whitespace normalization as the existing snapshot fetch.
Deployment prefixes remain case-sensitive; repository URL components are
decoded separately without allowing encoded separators to change their
boundaries. Both encoded and legacy unescaped ADO repository names are supported.
Concrete initial/foreign configuration acquisition failures keep bindings
unavailable even if the loader returns usable defaults. A failed foreign
target cannot regain availability through the same invocation's cache.
Malformed `config.d` entries and indeterminate drop-in scans likewise keep
bindings unavailable, including scans that retain last-known configuration.
The owning configuration loader's ordinary valid-peer isolation is unchanged.
Genuinely absent optional registries remain compatible.
Incomplete owner-provenance diagnostics alone are not a malformed value.
The record is reread and checked against the selected worktree incarnation and
again after binding resolution. Changed, malformed, oversized or legacy
incarnation evidence remains unavailable, not an empty success.
An exact known empty list needs no binding discovery. Missing/legacy identity,
duplicate association IDs, incomplete targets and conflicting/unregistered
bindings cannot qualify a provider read. Configuration failure retains the
known associations with unavailable bindings.
If even the unavailable fact cannot fit beside the existing core within the
body budget, the optional response reports `availability.status: unavailable`
with reason `association-byte-budget`, without replaying the oversized core.
The original cache is unchanged; consumers retain independently obtained views
rather than treating this bounded failure as an empty core.
Oversized or malformed subject metadata instead yields the bounded
`association-metadata-overflow` availability reason without reproducing or
truncating the identity into another subject.

Claims and recorded `open`, `merged`, `closed` or other lifecycle state do not
establish current provider state, acceptance or claim release. This operation
does not acquire a snapshot or watch. Consumers using older/rolled-back CLIs
without the declaration retain their claim-only baseline and unknown PR state;
they must not guess the new option or fall back to a raw forge client.
Older readers can ignore the additive declaration/fact. Unknown arguments
remain rejected, and no existing form is retired.

## Repository PR census

`pr-sweep <owner/repository> [--fleet] [--include MACHINE/ENV]
[--exclude MACHINE/ENV] [--commands FILE] [--author LOGIN] [--json]`
reports provider-open PRs and original worktree claim paths. Start with
`--fleet --list-cells --json` to inspect configuration without probing.
See [one-shot scope, exact command inputs and partial-result semantics](pr-sweep.md).

## Fleet worktree inventory

`[--project <project>] fleet [--json] [--timeout N] [--tracking-status S]
[--all] [--refresh|--live]` reads one project's worktrees on every
Copilot-enabled, SSH-ready machine × environment in `machines.yaml`. Unless
`--refresh`/`--live` or `--all` is passed, it first checks the local resident
`status-monitor`'s `FleetMirrorStore` (`fleet-mirror-read`) passively and
serves remote peers whose `conn_state` is `"live"` directly from the local
mirror without SSH (including Windows `pwsh` peers keyed as
`<machine>:<env>`), preserving `conn_state`, `observed_at`, `availability`,
and `reporting_context` provenance. The local environment and any remaining
remote targets are probed concurrently with bounded parallelism, running
exactly one `list --json --passive` per probed target: the current environment
runs this runtime locally, and each remote one runs
`agent-worktrees --project <project> list --json --passive` over
`ssh -o BatchMode=yes`, so a host needs the owner command but no `<project>`
binstub.

`--json` prints `{"version": 1, "hosts": [{"machine", "env", "reachable",
"worktrees", "projection"?, "availability"?, "mirror"?, "reporting_context"?,
"reporting_context_error"?, "error"?}]}`.
Host-level `machine` / `env` identify the configured source route. An optional
version-1 `reporting_context` supplies the serving host's current descriptive
naming for its worktree rows; a rename appears on the next read, while explicit
unavailability withdraws row names without changing source freshness. Absence
in a successful response retains the older provider's row naming for presentation,
not current identity. Malformed reporting is a coverage gap,
not an authoritative empty inventory. The coordinator does not resolve its own
hostname for remote rows. Other fields remain the host's `list --json` record:

- **Live work** is the derived `state == "active"`. Lifecycle
  `status == "active"`, a nonempty `live_session_ids`, and `--glance` are not
  liveness signals: they can include idle rows and dead or retained sessions.
- Keep each row's `live_rest`, `fact_provenance`, and `observed_at` so a busy,
  live-idle, or awaiting-operator worktree stays distinguishable.
- Turn evidence is separate from Worktrees lifecycle and process presence.
  When `turn_state_source` is `registry`, JSON rows carry the exact Bridge
  registration's `turn_state` (`running` or `idle`), `liveness`, and numeric
  Unix-second `last_activity_at`, `registered_at`, and `updated_at` verbatim.
  `running` is not translated to `busy`; it is not an independent observation
  of model activity. Other supported sources (`registration`, `managed`, or
  `mux`) retain their existing state and ISO 8601 activity formats.
  `undelivered_inbox_depth` is a nonnegative integer when observed.
  `null` means unknown; `0` is an observed empty inbox. The fleet makes one
  bounded, best-effort Bridge read, matches the exact Worktrees head by
  project, execution machine, worktree, and native session, and does not
  start Bridge. Unavailable hosts, advisory rosters and ambiguous matches
  do not acquire a turn state from liveness or from another session. An
  explicitly unavailable machine identity cannot join via a hostname fallback.

Coverage is explicit, never inferred:

- **Selected project only.** `fleet` covers the current or `--project`
  project, not every repository registered on a host. For broader discovery,
  read each target host's registry with `repos list --strict --json` on that
  host, require `inventory_authority: "complete"`, and run one read per
  registered project. An error or a reply without that field, as from an older
  runtime without `--strict`, leaves the host's projects unknown.
- **Gaps mean unknown.** A target that is unreachable, times out, lacks the
  owner command, exits nonzero, or prints unparseable output becomes
  `reachable: false` with an `error` and `worktrees: []`. Report it as a
  coverage gap, never as zero worktrees. One failed target never drops
  another target's rows.
- **Registration is not checked per host.** Confirm that an empty list comes
  from a host that registers the project before counting it as empty.
- **Passive read.** `list --passive` makes one bounded attempt to read the
  host's status-monitor and never starts, recovers, waits for or wakes it, and
  records no list or producer demand, so repeated sweeps cannot trigger scans
  or hold off idle retirement. If the monitor does not answer, has not
  published the project, or predates the demand-free read and rejects it, the
  host returns its saved roster and the row carries `availability`
  (`status: "advisory"`) and
  `projection.observed_at`: saved rows that may be stale. A resident answer
  carries `projection.freshness` (`refreshed_age_s`, `bound_s`); when the
  resident has not republished the project within that bound (for example its
  demand lapsed, or its sweep loop stalled), the row is labeled
  `availability.status: "stale"`. A host with no saved
  roster, or an older runtime that rejects `--passive` as an unrecognized
  argument, becomes a `reachable: false` gap. A saved or stale roster never
  proves a delegate's caller gone or terminal: a caller missing from it is
  `unknown`, and the delegate is not finalizable (`host-roster-advisory`). A
  resident roster's proof also expires while the fleet probes later hosts:
  local time elapsed since its own probe started counts against `bound_s`.
  Any reachable roster the fleet cannot prove current when it evaluates the
  hosts -- an older resident's unlabeled reply, or a fresh one that expired
  while later hosts were probed -- is labeled `availability.status: "stale"`
  in the JSON row (an existing `advisory` or `stale` label is kept), so a
  consumer never reads it as current. The
  human view never prints a plain count for a roster it cannot prove current:
  a saved roster is suffixed `(saved roster)`, and any other unproven one is
  suffixed `(stale roster)`. Every child
  also runs with stdin closed and `AGENT_WORKTREES_NO_SELFPROVISION=1`, so a
  host without a usable runtime reports a gap instead of provisioning one.
- **Local deadline only.** `--timeout` bounds the SSH connect and the local
  client. Some SSH servers keep the remote command running after the client
  disconnects, so prefer this bounded reader to ad hoc remote scripts.

## Retired machine-record repair

`doctor --repair-machine-record <exact-id> --from-machine <old>
[--to-machine <configured-target>] [--fix] [--json]`, scoped with `-p <project>`,
returns a read-only compatibility notice in both report and `--fix` modes.
Canonical naming is derived live; no record, checkout, historical audit or
roster is inspected or rewritten. See
[retirement, JSON compatibility and ordinary writes](machine-record-repair.md).

Tracking-YAML corruption repair also omits legacy naming on an actual repair
write, through the guarded original-byte backup and replacement owner. Targeted
`--repair-record` and general integrity passes never migrate an already-valid
legacy record. Legacy repaired mappings may be reformatted while preserving
alias-referenced values; the exact original bytes remain in the private backup.
See [scoped repair and byte/data preservation](../skills/repairing-worktrees/SKILL.md).

## Orphaned-owner repair

`doctor --repair-orphaned-owner <exact-id> [--fix] [--json]`, scoped with
`-p <project>`, proves that a child's local owner worktree is permanently gone:
no record, lock or checkout remains, no branch or Git registration exists, and
there is no live session evidence. Report mode changes nothing. `--fix`
removes only the child's `owner_ref` under its record lock and writes a
private backup and audit file. Afterwards, plain `finalize` applies. See
[permanently gone parent](retired-owner-finalization.md#permanently-gone-parent).

## Disposable producer ownership

`resource-producer <capabilities|reserve|begin|complete|bind|inspect|close> --json
[--owner-ref REF]` exposes version-1 provider-neutral disposable ownership.
Except for capabilities, operations read exactly one JSON object from stdin.
See [the exact ABI and callback contract](resource-producer.md). These claims
cannot be settled through generic release, at-rest, sweep or abandon commands.

## Source-only destination allocation

Owner identity is resolved from the invoking CWD, or supplied with
`--owner-ref`; a destination `--project` does not change the creator's project.
Launch environments do not publish an owner identity. `create --no-owner`
deliberately creates a standalone worktree without a parent owner or session.

`run --owner-ref REF "<command>"` reserves and journals the produced resource
against that explicit owner; it does not export ownership into the command's
environment. If the inner producer runs outside the owner's directory and
requires creator context, pass its own supported owner argument explicitly.
Detached CLI sessions resolve their own worktree/head rather than inheriting
the launching session as owner.

`create [--machine EXECUTION_SPACE] [--repo REPOSITORY] [--creation-key KEY]
[--creation-request-id EXISTING_REQUEST]
--json` selects a destination while preserving the original CWD creator.
It launches no agent. Remote results distinguish durable receiving creation
from asynchronous origin linkage and retain the original retry key on uncertain
outcomes. An unresolved linked CWD refuses implicit ownership even when its
repository is unregistered; explicitly selecting `--no-owner` remains a local-only
standalone choice. See [capabilities, explicit refusals and recovery](worktree-allocation.md#ordinary-destination-selection).

## CLI mode (no project binstub)

The generic `agent-worktrees` command works without a project binstub. If
no project context is set it prints the command catalog and a recommended
next step rather than erroring. Target a project explicitly with
`--project <name>` (or `-p <name>`):

```bash
agent-worktrees --project my-control-harness worktree list
agent-worktrees -p copilot-extensions worktree create --json
```

Running a project binstub bare (e.g. `my-control-harness`) still launches the
interactive picker.

### Attended native CLI sessions

`copilot --worktree-id <id>` or `copilot --codename <name>` creates or rejoins
the selected worktree's mux in the current terminal. Windows keeps the caller
waiting for the attached client, with inherited input and output; POSIX replaces
the caller with that client. Detaching returns the terminal to its backing
shell. An attach-client failure is reported without terminating the mux server
or its conversation.

New native launches explicitly select the execution directory, including when
resuming a conversation originally created in an anchor or another directory.
A conflicting Copilot `-C` override is refused; a custom launcher's prefix
options (such as PowerShell's `-C` command abbreviation) remain unchanged.
Required option values remain literal even when they look like `-C` flags;
an end-of-options tail is not rewritten as directory selection.
Normalized PowerShell setup carries native argv in a checked argument envelope,
separate from setup parameters, preserving flag-shaped values and literal tails.
Direct PowerShell command-string launches encode the final native arguments
as quoted PowerShell literals, preserving spaces, apostrophes and literal
variable syntax through the command-source boundary. Opaque compound commands
require a launcher script.
Bash command-string templates using `copilot` or `exec copilot` are normalized
to forward their arguments explicitly; existing direct `copilot "$@"` forms
retain their command-name slot. Compound command strings require a launcher
script instead of silently losing the selected-directory argument.
Normalized setup passes the directory
through its own named parameter and constructs Copilot's native `-C` argument
only after shell parameter parsing, preserving Windows drive paths and spaces.
Both normalized shells place directory selection before the native argument
tail. Bash stops interpreting setup parameters at the tail delimiter.
Bash also consumes required native option/value pairs together, so a literal
prompt value cannot become a setup directory, recovery or executable override.
Launch mode and generated flags are likewise selected from actual native
options, not flag-shaped literal values or Bash command-name slots.
Generated launch flags and later resume/interactive-seed additions stay at the
native boundary before literal tails, including encoded PowerShell invocations
and the normalized argument envelope.
ACP keeps its existing workspace authority.

Rejoining an already-running mux does not relocate its process or rewrite
conversation history. Historical session metadata may still describe the
conversation's origin; use the actual tool/process working directory to
distinguish that record from the current execution context.

Project-only `get` scalars (`machine`, `platform`, `project`, `repo-dir`, `git-remote`,
`worktrees-root`, `src-dir`, and `config-dir`) read the layered project
configuration without scanning current worktree/session identity. Worktree-
scoped keys retain their binding and checkout resolution.
An explicit `--session-id` still selects the session's project before any
scalar read; the shortcut does not change that targeting contract.

`get git-remote` returns the active repository's layered `RepoConfig.remote`
name, defaulting to `origin`. It does not substitute the registry's canonical
URL (`get repo-remote`) or assume that the checkout has an `origin` remote.
SSH CLI discovery uses this read-only owner query before looking up the
selected remote's URL in the actual execution checkout.

`get execution-identity` emits the versioned
[configured execution-identity contract](execution-identity.md), rather than a
machine-name scalar. It distinguishes explicit registered authority from
hostname detection and unavailable/invalid bindings without introducing a new
configuration setting.

## Session machine identity

For entry-path-independent WSL installation identity, use
`doctor --guest-distribution "Example Distro" --json`. This is a targeted
report: it never enters general session/record repair. On Windows it checks
the designated name against the current user's WSL default; inside the guest
it checks the guest registration and reports host-default evidence unavailable.
`--fix` can enroll only a verified named direct guest entry. It is idempotent
from SSH once enrolled, never changes the OS default, and cannot be combined
with other doctor repair scopes. The shared
[guest-identity contract](../../../libs/installation-context/README.md#wsl-guest-identity)
owns enrollment, refusal and cross-runner mechanics.

The existing `instructions/agent-worktrees/session-guidance.instructions.md`
file in the exact Copilot session contains a compact **Current machine
identity** block. `hostname` is the observed OS hostname; `machine` is the
physical machine from the shared local execution context. `environment` identifies
the current execution environment, while `execution_machine` retains the compact
execution name, optionally customized by the machine map. `alias` is the selected friendly
display name; `platform` remains available for compatibility. Native and guest
environments may share one physical name without sharing execution authority.
Resolution status and source are separate contextual facts, never authorization.

The combined startup lifecycle resolves and writes this block before
worktree registration and other slower reconciliation. Fresh and resumed
launches replace the exact-session snapshot. A HOME-cwd resume that recovers
its project during registration refreshes the identity from that project's
registry before final guidance is read. Native context rollover reads
the same file through the existing session-guidance pointer. No machine
inventory or machine-specific value is checked into plugin rules.
An absent, empty or unrelated-only map does not make local identity unresolved:
the existing OS/substrate context supplies the physical and execution names.
Only the effective explicit configuration binding can customize that selection;
the detected `Config.machine` scalar is not promoted into an explicit binding.
Selected registry metadata may add a friendly name, but sibling-only metadata
does not become local customization. Invalid, ambiguous or conflicting maps
remain explicitly unresolved with a reason; an unavailable project likewise
does not claim a configured identity. An oversized combined guidance
file retains the bounded machine block and reports the omitted guidance.
The initial hook claims the launch under a per-session OS file lock.
Lifecycle rewrites check that same launch ownership, read current snapshots,
compose guidance and replace the file under the lock. A delayed prior launch
cannot overwrite a newer resume's
identity or command catalog. The launch marker is ordering metadata, not
authorization or evidence that the model read the file.

The legacy `machine-context` command labels the physical machine, observed
hostname, execution identity, environment and friendly name separately.
`System environment` retains descriptive OS metadata; `SSH alias` identifies
transport rather than an execution environment. It uses the same local context
without requiring registry enrollment; absent customization is not a warning.
Invalid topology or identity selection retains an explicit warning on stderr
and unresolved physical identity rather than emitting success-shaped metadata.
These presentation changes do
not rename records, IDs, paths or execution addresses; `get machine` still
returns the configured execution identifier.

## Exact durable record read

`agent-worktrees record --worktree-id <exact-id> --json` reads one durable
tracking YAML from the receiving project's configured tracking namespace.
Use the repository's binstub, its current directory, or explicit `--project`
to select that project. IDs are exact filename components, not suffixes or
codenames; the command never searches another project, enumerates other records,
discovers sessions, asks the resident, or computes live facts. A newly created record
is readable even before the resident publishes it. Ordinary `list` projection
authority and failure behavior are unchanged.
Membership is read from the selected project's machine-local repository
declarations and registered anchors, not from a global default project or
Git-backed repository policy. No plugin activation, policy overlays, or Git
probes are needed to identify these metadata records.
Validated operator-owned `config.d` YAML fragments merge in lexical order
beneath `config.yaml`, preserving ordinary repository-declaration precedence.
Managed plugin pointers are not activated by this metadata-only read.
Project selection for this command reads Git marker and common-directory files
without running Git or changing the caller's working directory.
Git-file layouts without a common-directory marker (including submodules and
separate Git directories) use the registered checkout root. Malformed or
unreadable selection metadata returns `project-unavailable` JSON with the
underlying diagnostic, not an unstructured traceback.
Registered bare anchors and their linked worktrees resolve the common Git
directory itself before considering a non-bare checkout's parent.

The additive `session_ids` field projects the identities already indexed in that
same durable record: an array when indexed, including `[]` for known empty
history, or null for unknown history. It is independent of `last_session_id`,
which can be null for yielded or concluded sessions that remain in history.
Consumers requiring exact native identity must treat a missing field from an
older provider as unknown support, not derive identity from the count or head.
`checkout_managed` retains its existing raw representation: null means the
stored default-managed field was omitted; explicit false remains unmanaged.

### Trusted initialization directory

The mutually exclusive `record --cwd <absolute-directory> --json` form resolves
an existing checkout in the selected project without enrolling it, contacting
the resident, starting a service or changing its head. It checks the actual Git
marker's registered project, finds an existing project-scoped tracking record,
then strictly re-reads that exact record and verifies its repository and root.
Recorded roots are matched canonically, so symlinked/junction worktree-root
spellings retain the same identity. Multiple records for the same canonical
checkout refuse as ambiguous rather than choosing by filename order.
An untracked linked checkout, a foreign project, a disappeared record or a
nested untracked checkout refuses; there is no cross-project or anchor fallback.

Success is `{"version":1,"ok":true,"context":{...}}`. The context has schema
`agent-worktrees.workspace-context`, version1, `project`, `anchor`, `root`,
`identity` and `worktree`. For a tracked checkout, `identity` is null and
`worktree` extends the ordinary record projection with `codename` and `head`.
The head's session, state, monotonic revision and pending-handoff ordinals derive
from the same parsed record, using existing asserted-head semantics, not a live
session scan or another stored pointer. Colliding IDs in another project are
never consulted. Consumers must still treat the observation as potentially
stale, not a lease or mutation authority.

At the configured anchor, `worktree` is null and `identity` comes from the
existing configured execution-identity reader. An unavailable configured
identity remains unavailable; it is not replaced with a detected hostname or
synthetic worktree. This read performs no Chat assignment, membership or native
admission. The exact `--worktree-id` response below remains unchanged.

Success exits zero with `{"version":1,"ok":true,"worktree":{...}}`.
The worktree contains `id`, `repo`, `path`, `branch`, `creation_nonce`, `status`,
`session_count`, `last_session_id`, `sessions_indexed`, `execution_leg`,
`execution_leg_opaque`, `execution_leg_live`, `session_backend`,
`session_backend_opaque`, `dispatch_attempt`, `dispatch_attempt_opaque`,
and raw historical `machine`, `platform`, `owner`,
`owner_ref`, `caller_worktree`, `parent_session`, `checkout_managed` fields
(absent raw fields are null). `session_count` is null when sessions have not
been indexed, not zero; an indexed empty list returns zero.
`last_session_id` uses the existing record-local asserted-head resolution,
including its transition ledger, without filesystem/session discovery.
Malformed present ledgers or session states return `record-malformed` rather
than silently deriving a legacy head. An absent or empty legacy ledger retains
the existing asserted-head fallback; an explicit null head transition clears it.
`execution_leg` uses the existing read-only legacy-backend compatibility view,
preserving an unrecognized explicit leg as opaque data.
`execution_leg_live` follows the roster row's rule (opaque bindings, or an
active/unknown derived leg, are live), so callers can judge a just-created
worktree before the resident republishes the roster.
An unrecognized legacy backend likewise remains visible as raw data with its
opaque flag; a null derived leg does not prove absence of a provider binding.
`dispatch_attempt` uses the canonical seven-field dispatch provenance parser.
An absent attribution returns null with `dispatch_attempt_opaque: false`;
an explicit null, incomplete or unrecognized attribution remains raw with
`dispatch_attempt_opaque: true`. Consumers must check that capability and
opacity before treating a record as unassigned.
YAML timestamp scalars, including those nested in opaque bindings or provider
blobs, are represented as ISO-8601 strings in JSON without rewriting the record.
Other values must be JSON-compatible: mapping keys must be strings, and
unsupported scalar types, non-finite numbers, and cyclic YAML are malformed.
JSON conversion is bounded to 64 nesting levels, 10,000 expanded nodes and
1 MiB of encoded data. Shared aliases count on every expansion; exceeding any
budget returns `record-malformed` rather than allocating unbounded output.
The same budgets are checked on raw record values before compatibility parsing
can stringify them, as well as on the returned metadata.
Keys are never silently coerced or collapsed during JSON conversion.
Recognized legacy backends use the existing parsed version-1 representation.
Explicit binding schema versions must be integers, not booleans, floats,
strings, or null; malformed versions return `record-malformed` before binding
interpretation. Unknown integer versions remain opaque, and an omitted legacy
version retains the existing version-1 compatibility behavior.
Durable `finalizing` and legacy `completed` statuses are returned unchanged,
like other recognized lifecycle statuses; reading them grants no execution
authority.

The stored ID must match the requested ID, the repository must belong to the
receiving project's configured repositories, and the stored path must be
absolute and non-traversing. Historical paths need not exist or be locally
executable, including paths recorded on another platform. No machine/platform
identity is rewritten, nonce backfilled, registration created, or process
started.

Failures exit one with `{"version":1,"ok":false,"worktree":null,
"error":{"code":"...","message":"..."}}`. Codes are `invalid-id`,
`project-unavailable`, `record-missing`, `record-unreadable`,
`record-malformed`, `id-mismatch`, `repository-mismatch`, and `path-invalid`.
Argparse usage failures exit two. Missing, unreadable, or malformed metadata
never means terminal/disposed, sessionless, or permission to allocate again.
Successful reading likewise grants **no local execution, takeover, mutation,
or launch authorization**. Actual launch APIs retain execution-space,
locality, head, duplicate and live-holder protections.

### Worker lifecycle observations

The separate `record --describe-closeout-contract` and
`record --describe-readiness-contract` forms describe only their executing
runtime's respective finalized-checkout and nonfinalizing readiness support.
Their explicit observation modes inspect current managed workspace/native
custody, unlike the metadata-only forms above; neither releases a task or
retires a process. See the [provider reference](dispatch-worker-closeout.md#read-only-owner-observation)
for exact arguments, version negotiation, preservation gates and failure
semantics. Existing record metadata is not readiness or finalization proof.

## State-root and paired-worktree resolution

`agent-worktrees state-root --json` resolves the repository that owns personal
state for the current project. `state-root --pair` is stricter: it resolves the
task-specific sibling of the current tracked worktree and exits `3` when no
pair is available.

The unpaired state-root read keeps the normal layered binding configuration
without composing foreign-repository PR overlays. Plain and JSON reads also
omit the knowledge repo's portable launch-preference overlay (profiles, profile
assignment, headless and auto-fast-forward preferences), which does not affect
state-location resolution. Committed repository policy, the knowledge binding,
registered checkout checks and binding errors remain unchanged. `--conduct`
and `--pair` retain their existing preference loading; ordinary configuration
and publication callers still load preferences by default. The state-location
query does not enumerate enabled plugins; publication commands retain their
normal PR-policy resolution.

From a registered repository anchor, `--pair` exits `3` because the anchor does
not identify one task-specific writable sibling. Its JSON result contains
`"paired": false`, `"error": "current directory is not a tracked worktree"`,
the independently resolved state root, checkout classification, and recovery
guidance. Plain output begins with the same error and reports the safe read-only
destination when available. The command never guesses among the anchor's
worktrees and never creates or selects a writable pair.

## Knowledge plugin composition

For an existing harness with a missing knowledge companion or pair link, use
[`knowledge repair-pair`](worktree-lifecycle.md#recover-an-existing-harnesss-missing-companion).
It inspects first and requires the inspected creation nonce for application,
without requiring a retained New prompt.

A stateless harness paired with a private knowledge worktree can compose the
operator's plugin settings into the harness worktree before Copilot discovery:

```bash
agent-worktrees knowledge compose-plugins [--json] [--cwd PATH]
agent-worktrees knowledge compose-plugins --harness-path PATH \
  --knowledge-path PATH [--json]
```

The command works from a neutral directory. `--cwd` activates the adopted
project containing that path before resolving its tracked pair; explicit
checkout paths bypass pair lookup. It writes the harness's gitignored
`.github/copilot/settings.local.json` and points
`directory`/`local` marketplaces at the paired **knowledge worktree** rather
than its anchor. It also carries operator-specific remote marketplace
declarations and enabled plugins. Committed harness settings remain the generic
base; already-provided base entries are not duplicated, and unmanaged local
settings are preserved. Exact managed values are recorded in the local file so
re-pointing can retire stale entries without deleting operator edits.

When a knowledge marketplace points to the harness checkout's GitHub origin,
composition can use a committed directory marketplace instead of registering
the remote. The local catalog must be inside the checkout and uniquely match
the remote marketplace name, using `manifestName` if set. A remote `ref` or
`sha` prevents substitution. A remote `path` must match the local directory.
Composition keeps operator settings and tool ownership in effect and only
enables plugins that the local catalog lists unambiguously.

The command is also the launcher's idempotent safety preflight. A stale,
missing, unbound, or binding-mismatched **tracked harness pair** retires only
marker-owned values that are still exact, preserves modified/operator values,
removes the marker, and returns success with `action: "retired"` plus the
original `pair_error`. An ordinary untracked or unpaired repo, or a legitimate
marker-managed anchor overlay without a pair identity, returns success with
`action: "no-op"` and is not changed. Malformed/unreadable settings or an unsafe
retirement return exit `3`; launchers surface that detail and stop before
Copilot starts.

The Worktree Picker launcher runs this command after resolving the selected
worktree and before starting Copilot. `--cwd` supplies the real worktree during
the deprecated advanced **Bare resume** recovery path, where the launch process
itself starts from the user's home. Prefer normal Resume; Bare resume remains
only as a temporary diagnostic fallback.

## Headless projects (CLI-only)

Adopt an external repo as a **headless** project to drive its worktree
lifecycle from another session without ever launching Copilot inside it:

```bash
agent-worktrees register copilot-extensions \
    --repo-dir ~/src/copilot-extensions --headless
```

A headless project records `headless: true` in its `config.yaml`. Running
its binstub bare lists worktrees and the available commands instead of
launching an interactive session:

```bash
copilot-extensions                      # lists worktrees + usage (no launch)
copilot-extensions worktree create      # create; print id + dir
copilot-extensions worktree push <id>   # squash + rebase + push
copilot-extensions worktree finalize <id>
```

This collapses the manual `git worktree add -> edit -> squash -> rebase ->
push -> remove` ritual into the same lifecycle commands, driven from your
existing (e.g. `my-control-harness`) session.

## Scripted orchestration (`job` and `space` NDJSON pipelines)

`agent-worktrees job` wraps outer orchestration scripts around the shared
SQLite-WAL `JobLedger` (`libs/cli-core`), propagating `CE_JOB_ID` and
`CE_PARENT_CLAIM_REF` so emergent child worktrees, pull requests, and tasks are
automatically recorded:

```bash
agent-worktrees job run --name sweep --idempotency-key daily-1 -- python sweep.py
agent-worktrees job status [JOB_ID] --format jsonl
agent-worktrees job artifacts [JOB_ID] --kind worktree --format jsonl
agent-worktrees job collect <JOB_ID> --json
```

`agent-worktrees space` provides composable `[DATA]` and `[PROC]` NDJSON
pipelines for fleet/worktree sweeps without per-item subprocess loops or
interactive TUI launches:

```bash
agent-worktrees space list --format jsonl \
  | agent-worktrees space at-rest --stdin --format jsonl \
  | agent-worktrees space finalize-batch --stdin --dry-run
agent-worktrees space join-prs --stdin --format jsonl < open_prs.jsonl
```

Both `job` and `space` are gated by KillSwitch GUID
`c3a9f418-7d2e-4b65-8e13-6a9c0f5b2d81` (`killswitches.yaml` / `CE_KILLSWITCH`)
for instant `<1s` runtime revert.


> **Choosing between headless, reference-only, or agent-exposed registration:**
> see [Cross-Repo Setup](cross-repo-project-setup.md) for a decision table
> keyed on what you're actually trying to do with the adopted repo (inspect
> its path only, launch interactive sessions in it, back another tool's
> binstub without a Terminal profile, or drive it entirely from the CLI).

## Worktree namespace

`worktree` groups the non-launching lifecycle verbs as a discoverable
alias over the top-level commands -- none of these launch Copilot. Use it
to create and manage worktrees from the CLI (e.g. to drive an external
repo's worktrees without opening a session inside it):

```bash
<project> worktree create [--json]      # create; print id + dir, no launch
<project> worktree list [--json]        # this project's worktrees
<project> worktree status <id>          # git status of a worktree
<project> worktree push <id> [--title]  # squash + rebase + push to default branch
<project> worktree finalize [id]        # validate on upstream, then clean up
<project> worktree cleanup              # remove orphaned/finalized worktrees
```

`worktree create` returns the new worktree's id and directory without
launching into it; it appears as `unused` in the project's picker/list
until it has commits or a live session. The equivalent top-level verbs
(`create`, `list`, `status`, `push-changes`, `finalize`, `cleanup`)
continue to work unchanged.

## Claims commands and worktree selectors

The executing runtime's `claims --help` advertises
`agent-worktrees.claims-cli/v1` and `explicit-worktree-selector-v1` when it
supports the explicit selector interface:

```text
claims show --worktree-id <id> --json
claims transitive --worktree-id <id> --json
claims retained --worktree-id <id> --json
claims release <claim-ref> --worktree-id <owner-id> --json
claims reconcile-at-rest --worktree-id <first-id> --worktree-id <second-id>
claims cleanup --worktree-id <source-id> --claim-ref <claim-ref>
```

`claims` and `claims show` without an ID inspect the current worktree. `show`
is an operation, never an implicit worktree name; inspect a worktree named
`show` with `--worktree-id show`. Unknown operation tokens produce syntax
guidance rather than a lookup for a fictitious worktree.

Worktree selectors accept one ID except for `reconcile-at-rest` and `cleanup`,
where the flag can be repeated. Cleanup's worktree filter matches
`source_worktree`, while `--claim-ref` matches the resource `ref`; supplying
both narrows to entries matching both filters. Preview/apply, custody,
incarnation and cleanup-safety gates are unchanged. A selector an operation
cannot enforce, or conflicting selector sources, returns exit 2 before effects.

The full ledger's `.outbound` array contains resources owned by the selected
worktree; `.inbound` contains best-effort Dispatch task metadata. `.owner_ref`
is its creator relation inside that same ledger, not the complete inventory.
Preserve the arrays when projecting metadata. `claims owner <kind> <ref>` is
the separate reverse resource-owner query.

### Provider-first compatibility and rollback

This receiver expansion retains deprecated positional selectors and the old
`--worktree` owner option for independently deployed callers. New examples and
callers use `--worktree-id`; legacy calls warn on stderr without contaminating
JSON stdout. The bare full-ledger compatibility form accepts only an existing
exact worktree record, so a misspelled operation is not mistaken for a missing
worktree. An unavailable legacy bare selector returns exit 2 with migration
guidance; an explicit but missing `--worktree-id` retains the ordinary
worktree-not-found outcome.

Discover support from the **selected runtime's** help, not a newer installed
payload or package-version equality. A supported older runtime uses the
equivalent legacy read (`claims <id>`, or bare `claims` for the current
worktree); it does not support `claims show` or the new selector flag.
Do not probe an effectful new invocation and replay an older form after an
uncertain failure.

Existing independently deployed Picker and Codespaces clients keep their
legacy baseline during this provider-first window. Positional compatibility
can be removed only in a separately announced contract revision after those
consumers migrate to capability-qualified explicit calls and their supported
provider-rollback window closes. This release neither retires those callers
nor assumes a simultaneous fleet upgrade.

## Session Lifecycle

> The end-to-end narrative — states, the two landing paths, held/follow-up and
> serial-vs-parallel PRs — is in
> [Worktree Lifecycle & Change Management](worktree-lifecycle.md). This table is
> the verb catalog.

| Subcommand | Description |
|------------|-------------|
| `resolve` | Interactive picker -- select or create a worktree, emit JSON launch plan. `--new` creates + launches a **muxed interactive** session (refused without a TTY). `--codename <name>` selects an existing worktree by its assigned public-safe codename, as an alternative to `--worktree-id` (effort `pr-attribution-codenames`); resolved locally first, then via a cross-machine SSH scan (Phase 3) -- a match on a different machine fails closed (reports the machine, does not attempt a remote launch) |
| `create` | Create a worktree **programmatically** -- no launch, no mux; prints id + path (add `--json`). The path for agents and daemons. Assigns the new worktree a random, public-safe **codename** (`codename.wordlist_path` configures a repo-declared vocabulary; falls back to a built-in neutral one) -- surfaced in the JSON output and usable later as an alternate lookup key via `list`/`resolve --codename`. Supports repeatable `--sparse-path <relpath>` and `--sparse-mode cone\|no-cone` (materializing via `git worktree add --no-checkout` + `git sparse-checkout set`), and automatically inherits sparsity when branching off a sparse anchor |
| `move` | Pure inactive-checkout inspection by default; `--check-live` explicitly enters bounded live admission and owner locks without copying or journaling, `--apply` transfers and rebinds a qualified checkout, `--abort` cancels before publication. Discover the selected runtime and additive live-admission capability with `get checkout-relocation` first. Live queries can refresh mux activity; apply always rechecks. See [scope, effects and original-operation recovery](checkout-relocation.md); not general inactive-session/WIP migration or finalization. |
| `push-changes` | Push worktree changes to remote default branch (squash, rebase, push). Aborts if the pre-squash fails (`--allow-unsquashed` to opt into individual commits) |
| `finalize` | Validate the branch's content is on upstream; for a merged PR with a missing cached head SHA, use a fresh provider-observed head only after the provider confirms the merge, and keep refusing when its boundary remains unverifiable; prune the worktree/branch only when idle (deferred while a session is live). The creating agent owns child cleanup; `--abandon` is refused without an operator-directed `--handoff-to <recipient-or-flow>`, recorded on each re-homed obligation |
| `mark-complete` | Manual recovery -- set tracking status flag only (hidden from help) |
| `get finalize-recovery` | Selected executable's additive finalization-recovery contract. Explicit [retired-parent recovery](retired-owner-finalization.md) preserves ordinary mutation refusal and independent finalization/removal gates. |
| `get finalize-retention` | Selected executable's `agent-worktrees.finalize-retention` version 1 contract. `finalize --retain-checkout` keeps the checkout and branch after all normal completion checks; physical cleanup remains separate. Older runtimes without support must not be retried with removing finalization. |
| `claims retained [--worktree-id ID]` | Bounded read-only known descendant view, including settled child edges across local projects. Without an ID, CWD must already resolve to a tracked record; an untracked linked checkout is not adopted. `--json` returns `agent-worktrees.retained-worktrees` version 1: nodes, edges, explicit unresolved observations and `removal_authorized: false`. Defaults: `--max-depth 8`, `--max-nodes 256`, at most 4096 claims observed. Limits, cycles, unavailable/remote or other-environment records remain incomplete, not evidence of no retained allocations. No remote provider queries, mutations or arbitrary-directory scans. Each owner's normal cleanup must revalidate a separately authorized target. |
| `claims` | The worktree's **resource-obligation ledger** (accountability for what it allocated; effort `resource-obligation-settlement`). `claims show [--worktree-id ID]` shows the full ledger; `claims owner <kind> <ref> [--json] [--all-states]` searches every registered project on this machine for the worktree(s) holding that outbound claim (held claims only by default); `claims add <kind> <ref> [--owner-ref <m/p/w>]` journals an outbound claim; `claims annotate <ref> --note <text>` attaches/updates a note on an already-existing claim (e.g. one an underlying tool auto-created) without release + re-add; `claims settle <ref> [--released]` marks it at-rest/released; `claims add derived <path> --creator <tool>` creates a derived output directory with a `.derived-claim.json` marker (worktree id + nonce) and opens a `derived` claim on it, refusing any path that already exists without a matching marker; `claims settle <path> --reclaim [--dry-run]` deletes exactly that one derived directory -- only when its marker/nonce match the ledger, it is inside this worktree's checkout, holds no Git-tracked files, contains no symlink/junction/reparse point and no live process uses it -- and then settles the claim (any failed check refuses and leaves the claim open; finalize and `claims sweep` never delete derived directories); `claims release <ref> [--remove]` retires one (for a derived claim the directory is kept); `claims handoff offer ...` offers exact held claims to another worktree, and `claims handoff accept <bundle-id>` atomically transfers them -- same-machine in-process, cross-machine by SSHing to the source machine's own project binstub for the source-side settle while the accepting machine commits the consumer-side ledger locally, fenced by the shared claim-handoff lease; `claims recover-custody <child-ref>` [recovers a retained child](#recover-ownership-of-a-retained-child-checkout) from a finalized parent; `claims sweep [--apply]` runs the never-wedge reclaim (flip a provably-gone+safe `active` claim → `abandoned`; dry-run default); `claims reconcile-at-rest [--worktree-id ID ...] [--apply]` is the dedicated legacy/GC close-out reconciliation command (`worktree-finality-and-obligations` design.md): releases lingering **at-rest-only** claims on existing records that predate/bypassed finalize's own automatic release-under-freeze, never an `active` one; no selector means every tracked record; dry-run by default; `claims orphans` lists the durable orphanage (obligations re-homed by a `finalize --abandon`); `claims cleanup [--worktree-id ID ...] [--claim-ref REF ...] [--apply]` is the acting consumer that reclaims matching orphaned resources (delete the CodeSpace, finalize the cross-repo worktree, release a PR only when its reference matches the configured provider and authority and the live provider confirms it merged) and drops settled entries. No selector means the entire orphanage. Same-machine, best-effort, dry-run by default; `claims transitive [--worktree-id ID]` lists every unsettled obligation anywhere in a worktree's whole subtree (itself + every worktree it created, transitively) -- a diagnostic convenience, never a substitute for the per-hop finalize gate; `claims history <ref>` prints the durable, ordered claim/release/settle/reassigned event history recorded for a claimed resource -- **today `pr`-kind only**, fed from the explicit claim-lifecycle write paths, `worktree run`'s own PR-claim persistence (both its live pending-ref settle site and its tested helper), an explicit claim-handoff bundle accept's transfer, plus a context-handoff cutover's implicit agent-bridge-style session reassignment (not yet an agent-dispatch task redrive -- an empty result is NOT proof nothing happened), locally plus, with `--remote`, merged with any mirrored remote events (`refs/agent-worktrees/claim-history/v1`, same shared store as the lease refs) -- an unreadable remote store warns on stderr rather than silently showing local-only history as complete |
| `follow-ups` | The worktree's **itemized follow-up ledger** (worktree-finality-and-obligations effort; replaces the boolean-only `follow_up` flag). `follow-ups [id]` lists items + the effective open count; `follow-ups add <summary> [--ref <kind>:<value>]...` journals a new open item (`--ref` is repeatable; kinds: `resource-claim`\|`dispatch-task`\|`issue`\|`pull-request`\|`file`\|`effort`\|`other`) and reopens a `finalized` owner; `follow-ups resolve <id> [--result-ref <ref>]` marks one done; `follow-ups dismiss <id> --reason <text>` marks one explicitly not requiring action. The reserved id `legacy` explicitly settles the old boolean flag: resolve requires `--result-ref`; dismiss requires `--reason`. See [legacy settlement](#legacy-follow-up-settlement) below. An open (or `pending-transfer`) item counts as an open obligation the same way `status --follow-up` did, and blocks `cleanup`/`gc` the same way a held claim does. Transfer (`offer`/`accept`/`decline`) is not yet implemented |
| `cleanup` | List and remove orphaned or finalized worktrees. Paired checkouts require `--worktree-id <harness-id> --paired`: both finalized members must pass the same lock-held cleanup operation with confirmed execution inactivity; `--force` is refused for this mode. Open/unconfirmed PRs and held outbound obligations block removal and archival, including `--force` and missing checkouts; see [cleanup safety details](../skills/worktree/references/cleanup-details.md). Before invoking unpaired, no-ID `cleanup --json`, probe the selected executable with `cleanup --capabilities` (`agent-worktrees.cleanup-preview-capabilities/v1`, `read_only_json_preview: true`); older runtimes reject `--capabilities` at argument parsing without running `git fetch` or writing sidecars (unlike running `cleanup --json` directly on an older runtime). When supported, unpaired no-ID `cleanup --json` emits a strictly read-only preview report (`agent-worktrees.cleanup-preview/v1`, skipping `git fetch`, sidecar persistence, and optional Git index locks) that separates `eligible` preview candidates, `held_or_unknown` reasons, `preserved` non-eligible content, and `disk_space` (refusing `--clean`, `--reconcile-prs`, and `--force`). |
| `dehydrate` / `rehydrate` / `hydration` | Reversible checkout storage (manual by default; automatic post-exit dehydration is opt-in). `dehydrate <id> [--plan]` removes a clean managed checkout (no `--force`) after writing `<checkout-parent>/.dehydrated/<id>.json`, keeping branch, record and agency; `rehydrate <id>` recreates it from the unchanged branch tip; `hydration --reconcile <id>` / `--recover [--apply]` / `--release-recovery-hold <id>` settle interrupted operations and lost tracking; `hydration --run-pending` runs one bounded opt-in automatic pass. `--json` and `--capabilities` on each. See [checkout dehydration](checkout-hydration.md) |
| `gc` | Garbage-collect this project's worktrees on this machine: **claim-history mirror sync** (opt-in, `--mirror-claim-history` -- pushes not-yet-mirrored `claim_history` events to the shared store; runs FIRST, before any step below can delete the tracking records a legacy event's eligibility depends on) + tracked reap (cleanup verdict) + **managed system/bridge leak sweep** (`--no-managed` to skip) + orphan-directory sweep + **orphaned launcher-shell reap** (`--no-reap-shells` to skip) + `git worktree prune` + optional **lease-ref squash** (`--lease-gc`). `--dry-run` lists without removing; `--json` reports the managed + orphan + shell + lease + claim-history-mirror sweeps. Also runs automatically on the no-daemon cadence (picker launch + session end) |
| `reap-sessions` | Reap leaked `wt-<id>` tmux/psmux sessions whose worktree is finalized/gone/untracked **and** idle past the grace window (spares attached/active/busy) |
| `reap-shells` | Reap **orphaned launcher shells** -- pwsh/python `-m agent_worktrees` scaffolding stranded by a force-closed terminal (parent exited, nothing running under them). Engineered to fail safe: **positive launcher-signature** matching only (a blank-command-line service can never match), session-0/service/ACP vetoes, a live-descendant spare (Copilot, Node, mux clients, and SSH/WSL transports, including through Manager intermediaries), self-preservation, and an idle gate. A remote session need not have a local Copilot or mux process to protect its transport's launcher ancestry. **Reports candidates by default; `--yes` terminates.** Reclaims the scaffolding only -- Copilot itself is handled by `reclaim`, mux sessions by `reap-sessions` |
| `reclaim` | Free the **exact** Copilot process(es) bound to a session/worktree, resolved from Copilot's own `inuse.<pid>.lock` claim -- precise, never splashing onto a sibling session or a worktree that merely shares a cwd. The primitive for **bare** orphans (a Copilot launched straight in a terminal, invisible to the `wt-<id>` mux fleet view; e.g. its terminal was closed/wedged). Target with `--session-id` / `--worktree-id` (infers from cwd) / `--all`, restrict with `--bare-only`. **Dry-run by default; `--yes` terminates.** Never reaps the process tree of the running command. Freeing an idle orphan loses nothing -- the session stays resumable |
| `remux` | Restore a running **bare** (un-muxed) Copilot to the worktree's mux fleet. On Linux/WSL, reparent it into the `wt-<id>` tmux pane via `reptyr`, preserving the live process. On Windows, where ConPTY cannot adopt an arbitrary running process, preview the precise reclaim-before-resume plan and pass `--yes` to retire only the confirmed Stop-unreachable owner; the structured result says to resume next through the normal PSMux launcher. Target with `--session-id` / `--worktree-id` (infers from cwd). The Pickers expose the combined preparation + launch path as **Restore**. |
| `backfill-sessions` | Explicitly scan legacy session state to populate empty registries and titles, derive legacy controller relations from authoritative creation fields, and inspect a bounded number of exact session projections (`--projection-budget N`). Local missing/stale projections are repaired; restored, foreign, ambiguous, colliding, and newer state remains report-only |
| `doctor` | Diagnose machine-wide Picker pivot hygiene plus this project's `config.d` and worktree/session **record + session-state** health: corrupt tracking records, empty session registries + missing titles, legacy controller metadata, bounded exact-ID projection drift (`--projection-budget N`), stale `active`+`completed_at` status, orphaned 0-user-message session shells (`--gc-sessions`, destructive), and cwd/path misalignment. `--fix` repairs local authoritative/controller/projection state but keeps restored, foreign, ambiguous, colliding, and newer state report-only. The legacy `--repair-machine-record <exact-id> --from-machine <old-label> [--to-machine <key>]` scope is retired: report and `--fix` return a read-only compatibility notice, never restamp records or inspect historical audits, and refuse combined repair selectors. Runs outside a project for machine-wide pivot diagnostics; project health/config is then explicitly skipped/absent. `--json` emits the exhaustive report |
| `hygiene` | Detect (and with `--fix`, remove) stale **global-Python editable installs** left by a manual `pip install -e .` against a worktree checkout (a real, empirically-hit hazard: #2726) -- a `.pth` file permanently pinned to one worktree that silently shadows whichever worktree an `import`/console-script invocation actually intends, even after that worktree is deleted. Machine-wide; no project context needed. `--json` emits the report |
| `status` | Show worktree git status; **write mode** (`--summary "<one-liner>"` / `--title "<headline>"` / `--follow-up` / `--resolved` / `--paused` / `--unpaused`) annotates THIS worktree's Picker disposition -- `--paused`/`--unpaused` is purely informational (never affects `finalize`'s obligation gate or any other gate, unlike `--follow-up`); **history mode** (`--history` `[--limit N]` `[--json]`) prints this worktree's durable disposition trajectory (summary/title over time). A `postToolUse` hook on write/shell tool calls nudges you to refresh it as work drifts (`AGENT_WORKTREES_NUDGE=off` to silence) |
| `recent-messages` | Show a worktree's latest session's last N message-bearing turns (`--worktree <id>` `--limit N`, JSON) -- the read-side companion to the disposition summary; includes per-turn `tool_names` plus an ending-state signal that distinguishes a cut-off assistant turn from a clean unanswered offer. Backs the picker's **Messages** viewer |
| `list-sessions` | List Copilot sessions with interface/origin metadata, append-only activation intervals, resolved head revision, numbered handoffs, and any bound profile-assignment metadata (JSON); `--worktree <id>` scopes to one worktree and `--all-projects` enumerates every adopted project. It scans session history, so an unscoped call can take over a minute on a host with a large history; use `fleet` or `list --json` for worktree inventory |
| `session-recovery` | Read one exact session's reciprocal projection and emit validated, machine-readable recovery state without changing bindings. Version-aware output includes schema version, history completeness, relation overflow (`omitted_relations` is `null` for v2 overflow), and tombstone-overflow diagnostics. `--stdin` accepts a sessionStart payload; `--emit-context` renders the bounded pointer used when startup cannot establish an authoritative worktree binding |
| `session-lineage` | Read one exact session projection and validate every retained worktree relation against authoritative records. Reports restored evidence, missing records, unsupported or invalid projections, schema/history completeness, relation overflow, full-key v1 or opaque-digest v2 tombstones, and tombstone overflow without enumerating the live session-state root |
| `head-session` | Project-agnostic replay of a worktree's monotonic head-transition ledger, including pending handoffs (JSON; fail-open when untracked) |
| `handoff-head-observation` | Optional passive comparison of actual consumption, durable head and sampled Picker target for one exact selected-project worktree; [discovery, limits and result semantics](handoff-head-observation.md) |
| `record` | Read one exact durable record in the current project (`--worktree-id <exact-id> --json`), without resident roster computation, session discovery, or lifecycle/launch authority |
| `worktree-observations` | Passively read one selected resident-roster observation or hold `--follow` updates, with explicit partial history and no host startup; [source contract and limits](worktree-observations.md) |
| `worktree-observation-history` | Read one bounded, generation-qualified retained observation page without consuming a live cursor; [source contract and limits](worktree-observations.md) |
| `worktree-lineage` | Project-agnostic, bounded graph of one authoritative worktree's sessions, transitions, handoffs, controllers, normalized reciprocal presentation, projection health, and explicit terminal/fork/cycle/missing-session findings (JSON) |
| `fleet` | Aggregate one project's `list --json` across every reachable machine × environment -- one SSH/local process per target, never per-worktree. `--json` returns host rows (`machine` / `env` / `reachable` / `worktrees`) and annotates delegate edges with `caller_state`, `delegate_finalizable`, and reverse `delegates` lists. Covers the selected project only; see [Fleet worktree inventory](#fleet-worktree-inventory) for liveness and coverage rules. |
| `reconcile` | Force-refresh PR state for every tracked worktree (including `finalized`) out of band, so `list` stays a pure file read |
| `delegates` | Focused cross-machine delegate/caller query built on the fleet snapshot, read passively like `fleet` (`list --passive --all` per host). Dry-run by default: reports every `caller_worktree` delegate plus whether its host is `resolved`, `gone`, `unreachable`, `ambiguous`, or `unknown`, and whether the delegate became finalizable because the host is `finalized` / `complete(d)` / gone. Only a host's current roster can prove that; a saved, stale, or unlabeled one leaves the delegate blocked (`host-roster-advisory`). `--execute` finalizes every currently eligible delegate through the owning host, re-checking the caller roster's freshness immediately before each one. |
| `conclude-session` / `link-succession` | Project-agnostic write primitives for explicit session conclusion and exact-token handoff succession links (JSON) |
| `resolve-handoff-successor` | Sanctioned repair for a terminal (`kind` managed, status finalized/complete/completed) worktree whose real handoff successor session ran to completion but was never `register-session`'d (a crash/race in that step), leaving `pending_handoffs`/`resolved_head_session` permanently wedged. `--token` names the still-`pending` handoff and `--successor` the NOT-yet-tracked session id; refuses unless the successor is a real, non-live, non-detached local session (`sessions.validate_session_id`) whose recorded cwd matches the worktree's `worktree_path` and whose transcript's first turn is itself a handoff-seed prompt with real turns beyond it (the same class-G evidence bar `repairing-worktrees` documents). On success it retroactively registers the successor, links the handoff, and immediately concludes it so the worktree lands back in the terminal shape gc already expects -- the sanctioned alternative to hand-editing tracking YAML |
| `conclude-disposable` | Project-agnostic, exact-id terminal conclusion for an explicitly disposable worker, regardless of CLI/ACP tracking metadata. Requires `--policy disposable-cli` (historical wire spelling) and `--owner`; preserves live sessions, all dirty work (including generated local overlays), local commits, follow-ups, claims, pairs, and open PRs. A clean branch with zero commits ahead of upstream may remain behind without being rewritten, then the command marks the record managed/final without changing its effective interface. `--remove` immediately runs the conservative managed-GC verdict for only that exact id, with fresh lifecycle/liveness checks; an already-removed id is idempotent success. |
| `session-transcript` | Emit a Copilot session's renderable transcript events by session id (JSON) |
| `session-tail` | Emit one Copilot session's last N message-bearing turns by session id (`--limit N`, JSON), including per-turn `tool_names` and an ending-state signal (`complete` / `assistant_turn_in_progress` / `assistant_offer_pending`) |
| `session-observations` | Read metadata-only recorded tool statistics and reported subagent lifecycle for one session (`<session-id> --json`); [versioned contract and coverage](session-observations.md) |
| `session-attention` | Read one root agent's last-reported busy, idle or awaiting-operator pulse (`<session-id> --json`), with explicitly unknown runtime continuity; [versioned contract and limitations](session-attention.md) |
| `session-binding` | Report one session's live mux binding (`found`, `worktree_id`, `mux_session`, `pane_id`, `pane_pid`, `copilot_pid`, ...) plus its recorded `terminal` identity (`--session-id <sid> --json`). `found` still means "a live mux binding exists"; `terminal` is present for any session whose start was recorded, muxed or not -- see [Terminal identity](#terminal-identity). For the separate telemetry projection, use `--telemetry-origin`. |
| `session-lock` | Write/remove a session-state lattice lock beside Copilot's session state (bridge/mux liveness marker) |
| `execution-leg` | Provider-neutral JSON process boundary for a worktree's externally owned execution identity. `get` reads the generic record (including the legacy `session_backend` compatibility view) and fails closed for opaque schemas. `reserve` atomically fences an `ensure` or `dispose` lifecycle operation as `unknown` under the record/finalize locks and records a bounded owner/token lease plus the prior binding; a live lease rejects competitors, while an expired unchanged lease is reconciled and safely taken over. Token-bound `set` commits it and `release` rolls it back without allowing revisions to move backward; stale tokens fail closed. Unreserved `set`/`clear` retain optimistic `--if-match-revision` fencing. The bare launcher consults `execution-leg get` only to resume an already-established AHP leg; creating a new AHP session now belongs exclusively to Worktree Manager |
| `reconcile-sessions` | Run one bounded record/session/projection reconciliation pass and emit machine-readable repair and conflict counts; suitable for an optional low-duty scheduled backstop |
| `status-segment` | Print a styled status-bar segment for the worktree at the cwd (for a tmux/psmux status line) |
| `status-context` | Print a styled left status-bar segment: machine, environment, and repo:id4 for the worktree at the cwd |
| `status-updater` | Background loop that keeps a session's `@aw_ctx`/`@aw_seg` status vars fresh **off the paint path** (no per-render binstub spawn) |
| `list` | List worktrees from tracking records. `--codename <name>` restricts to the worktree with that assigned codename, as an alternative to `--worktree-id` |
| `handoff-cutover` | Internal live-handoff primitive: spawn a seeded successor window, safely refocus an already-live successor with `--retry`, or retire an old pane |
| `embody` | Agent-facing primitive to create/resume a detached mux+Copilot session in a worktree. `--codename <name>` selects the target by its assigned codename (effort `pr-attribution-codenames`), same local-then-cross-machine resolution as `resolve`; a match on a different machine fails closed (reports the machine, does not attempt a remote launch). Optional `--copilot-process-launcher <absolute-executable>` binds a one-launch native wrapper without putting inference credentials in the manager/mux environment. It supports direct `copilot` templates or normalized setup; incompatible templates, missing executables and configured `copilot_path` overrides refuse. The attended `copilot` counterpart can also write a nonsecret create-or-resume receipt with `--launch-result-file <launcher-directory>/result.json` before attaching. Rejoining a running session does not use a new launcher or refresh its authentication. |
| `launch-seed-clear` | Explicit operator recovery verb to clear a confirmed-stale unconfirmed `launch-seed.json` state (`handoff_id` set) via the daemon-mediated `launch_seed_clear` verb (locked CAS) while preserving the worktree record. Accepts `--worktree-id <id>`, optional `--handoff-id <id>` CAS check, `--include-unclaimed` to also clear an unclaimed seed, `-n`/`--dry-run` for a read-only preview that creates no lock sidecars, and `--json`. |

### Recover ownership of a retained child checkout

```text
agent-worktrees claims recover-custody <child-ref> [--worktree-id ID | --owner-ref REF] [--apply] [--json]
```

Use this command when the original parent is finalized, its record still
exists, and its only claim on the child is `released`. Give the child as
`machine/project/worktree_id`. The recipient must be an active local
worktree in the same execution space. Run from the recipient checkout,
select its exact ID in the current project with `--worktree-id`, or name
it with a qualified `--owner-ref` (including across local projects).

The default preview changes nothing. With `--apply`, Worktrees verifies
the three records again, gives the recipient an active claim on the child,
and records the recipient as the child's new owner. It leaves the original
parent and its released claim unchanged. It does not change the child's
checkout, branch, dirty files or commits, and does not authorize cleanup.
`--json` reports the original edge, the selected recipient and whether
recovery was applied.

### Legacy follow-up settlement

`follow-ups resolve legacy --result-ref <ref> --worktree <id>` records accepted
completion or a tracked transfer of the old boolean-only follow-up.
`follow-ups dismiss legacy --reason <text> --worktree <id>` records an explicit
decision that it needs no further action. Both clear only `follow_up`, retain a
terminal `legacy` ledger entry with the supplied evidence, and leave the worktree
status, summary, sessions, claims and other follow-ups unchanged. Settlement
advances the existing record revision that protects the boolean from stale
full-record saves. A retry after successful settlement returns the retained
entry without another mutation while the flag remains cleared. If an owner
subsequently reasserts the flag, reuse of `legacy` is refused: the new obligation
requires its own owner reconciliation, not settlement with the old evidence.

An active effort binding or a frozen (`finalizing`/`orphaned`) owner refuses this
operation. Reconcile those through their own lifecycle first. Terminal managed
owners are supported without weakening `status`'s late-writer fence. Settlement
does not prove source landing, execution inactivity, task acceptance or cleanup
eligibility; all independent finalization and cleanup checks still apply.

Before using the reserved id, read `follow-ups <id> --json` from the selected
executable. `legacy_resolution_supported: true` declares this additive CLI
contract; absent metadata means that executable does not declare support.
Ordinary item-id operations are unchanged. The existing tracking-write
`follow_up_resolve` and `follow_up_dismiss` verbs advertise version 2 for legacy
settlement. New callers require that version only for `legacy`; an older resident
is never sent that request, and the existing pre-send, same-code locked fallback
handles it without restarting the resident. Ordinary version-1 callers remain
supported. A rolled-back executable without the declaration cannot settle the
legacy flag: retain it pending upgrade, rather than editing metadata or using
`status --resolved` as a bypass. No older command form is retired.

### Remote-free finalization

For a non-PR repository with no configured Git remotes, `finalize` verifies
that the actual clean checkout commit is contained in the declared local
default branch (`refs/heads/<default>`). It neither fetches nor rewrites refs,
merges local work, or invents an `origin`. Missing or unreadable refs,
uncontained commits and dirty content refuse finalization.
The default ref and ancestry are verified in the registered anchor's Git store,
not a separate checkout's store. Immediate and deferred cleanup preserve the
declared local default branch even when it was the finalized checkout's branch.
Checks ignore inherited Git repository selectors and enumerate untracked files
explicitly, regardless of `status.showUntrackedFiles`; submodule ignore settings
cannot hide dirty submodule content. Failed status reads refuse.

A failed remote inspection or fetch is not evidence that a repository is
local-only. Configured remotes and PR-mode repositories keep their existing
remote/PR requirements. Local containment is checked again after retirement
inspection, and all pair, claim, live-process and cleanup guards still apply.
Normal deferred cleanup rechecks surviving finalized local checkouts and
branches before removal; finalization does not authorize discarding content
added afterward. An already-removed checkout and branch may retire only after
the branch is positively observed absent, not after an unreadable observation.
`--dry-run` remains a plan, not proof of successful finalization.

The focused `tests/test_finalize_local.py` controls cover local containment and
refusals. The remote-free cases in `tests/test_paired_finalize_integration.py`
exercise the actual CLI and paired settlement; successful native Windows
retirement additionally needs qualified private PSMux observation.

### Detached embodiment versus current-terminal attachment

`embody` ensures a detached mux-backed process exists and returns JSON; it never
connects the caller's terminal. `copilot` uses the same creation/resume policy,
then connects this terminal and requires a controlling TTY. Neither command
opens an unrelated terminal window.

Both resume an existing worktree's head by default, with or without `--seed`.
On a cold launch, the seed becomes the next turn in that conversation.
`--fresh` explicitly selects a new conversation; `--new` selects a new worktree
with no prior history. `--resume-head` remains an explicit compatibility
spelling for callers using older providers. Raw explicit native resume arguments
retain their existing selection behavior.

An already-live mux wins: `embody` returns its existing session/pane identity
with `created: false` and does not inject a supplied or staged prompt; `copilot`
attaches to it without injecting a prompt. Even `--fresh` does not replace an
already-live mux. Use the existing message/input owner to address a running
conversation, or an explicitly authorized stop/handoff before cold creation.

On Windows PSMux, `embody --worktree-id <id> [--resume-head]` checks exact pane
liveness before reusing an occupied `wt-<id>` session. If pane liveness is
unknown or ambiguous, `embody` fails closed (exit 3) rather than falsely
reporting reuse. If every pane in `wt-<id>` is positively dead, no clients are
attached, worktree-to-mux incarnation provenance and PID exit verification
succeed, no live CLI/Bridge/checkout process holds the worktree, and no
unresolved launch seed exists (never inferred terminal from age), seedless
same-head recovery retires the dead pane atomically via direct server TCP
(`respawn-pane` without `-k`) and launches the exact retained head UUID.
`embody --dry-run` reports `would: "recover-dead-pane"` and
`dead_pane_recovery: true` for a qualified dead pane, and refuses (exit 3)
when `--fresh`, `--seed`, startup-prompt arguments, conflicting session
selectors, terminal status, or any safety gate blocks recovery.

`restart <worktree-id>` stops the session and saves its Bridge driver label
when the mux can report it. If no label is available, the saved label stays
unchanged. The next cold `embody` or `copilot` launch for that worktree reuses
the saved label, as does native restart recovery. Pass `--driver <label>` to
`restart`, `embody`, or `copilot` to set the label, or `--driver ""` to clear
it. Attaching to an already-live session does not change its label. Ordinary
Picker launches through `resolve` do not import this saved label.

After startup-text preparation, the launcher revalidates the record, head,
liveness and mux under admission immediately before process creation. If another
owner won, it does not spawn or replay text. A prepared native seed is reported
with its `seed_id` and `seed_unconfirmed: true`; inspect the existing receipts
instead of assuming that joining an existing mux proves no preparation occurred.

The launch-default cutover is intentional: older `embody --seed` implicitly
started fresh. Automated new-task callers must now send `--fresh`; continuation
callers can send `--resume-head` to retain the same meaning on old/new providers
and rollback. Newly added attended-parser flags are unavailable on prior
providers and fail before effects; do not probe by launching and retrying.

Manager's legacy externally-created-pane callback explicitly opts into
`embody --deliver-pending-seed`. It only settles retained staged New text in an
already-created live mux and cannot be combined with a fresh/new/anchor launch
or a separately supplied seed. Ordinary calls never perform that settlement.
This callback requires the updated Worktrees provider; update the provider and
Manager adapter together before relying on legacy fallback. An old callback
against the new read-only default does not deliver its prompt; a new callback
against an old parser is unsupported. In either case staged text must remain
recoverable, not replayed through another delivery path on a guess.

### Ordinary embodiment state receipt

Ordinary `embody` always emits one JSON envelope on stdout (with or without
`--json`); diagnostics use stderr. Legacy `version: 1`, `created`, `resumed`,
`session`, `new_pane`, resume selection and seed fields retain their meanings:
`created`/`resumed` describe mux creation/reuse, not native conversation success.
Native restart retains its separately owned receipt and acknowledgement contract.

The additive `embody_receipt` descriptor identifies `schema:
"agent-worktrees.embody"`, receipt `version: 1` and
`supports_wait_session: true`. Receipt v1 is the only supported generation;
readers ignore additional fields. No prior fields or forms are retired.

| Field | Meaning |
|-------|---------|
| `worktree_id`, `work_dir`, `session`, `new_pane` | Resolved target and legacy mux/pane identity when available, including post-launch failures |
| `launch_action` | `create`, `resume` (cold launch of `resume_session`), `reuse`, `dry-run`, `attempted` (launch failed with possible effects), or `not-started` |
| `state` | `live` only with positive native-to-target-mux binding; otherwise `starting` (unregistered or old/incompatible head), `unknown`, `dry-run`, `not-started`, or `launch-failed` |
| `session_id`, `session_verified`, `session_reason` | Observed registered native head, positive confirmation and reason. Fresh launches do not report an incompatible older head as their new session. `resume_session` separately identifies a selected conversation, not proof it booted |
| `native_process` | Confirmed binding's mux/pane identity, pane/Copilot PIDs and process birth identities; `null` without confirmation |
| `session_wait` | `not-requested`, `confirmed`, `startup-in-progress` (exact cold-launch pane and launched process positively live at deadline), `timeout`, or `exited` for a confirmed launch exit before confirmation |
| `startup_in_progress`, `pane_observation` | Present when a bounded wait reaches its deadline without confirmation: whether positive exact-pane startup was verified, plus the sampled `(session_name, pane_id, window_pane, pane_pid, pane_start_time, status, launch_active)` evidence |
| `diagnostic_command`, `inspect_commands` | Present when a bounded wait reaches its deadline without confirmation: exact read-only inspection commands targeting the launched pane (e.g. `psmux capture-pane -p -t wt-<worktree-id>:<window>.<pane> -S -15` and `agent-worktrees head-session --worktree-id <worktree-id> --json`) |
| `exit_code`, `launch_log_path` | Present on `exited`: the observed native exit code and activity log path |

Default behavior does not sleep: it performs one target-local observation.
If `--new` allocates a worktree but seed staging fails before mux launch,
the legacy recovery payload's `created: true` still means worktree allocation.
The receipt reports `launch_action`/`state: "not-started"`, preserves that payload
and identifies the allocated target; do not repeat `--new`.
Only a compatible, positively live native candidate triggers the existing
process/mux binding probe; neither cached head/PID nor heuristic active pane
alone proves native liveness. Waited worktree launches check a bounded activity
log tail for an exit correlated by their own launch ID; they do not scan
historical sessions or write a separate launch journal. Anchor receipts remain
`unknown` because the ordinary worktree record does not establish their native
owner.

`--wait-session-timeout <finite-nonnegative-seconds>` opts into repeated
target-local registration/liveness checks up to an observation deadline
(90s is recommended for Windows cold starts with plugin loading; explicit caller
deadlines are always honored). Periodic single-line progress updates are written
to stderr during long waits without altering the single JSON receipt on stdout.
Zero retains one observation. For a compatible live candidate, an incomplete
process/mux observation is retried at most once per two seconds, not on every
registration poll. A known head replacement is not accepted. The deadline
bounds when observations can start or confirm success, not launch/preparation
time or how long an already-running identity probe takes to return.
This option cannot be combined with native restart, even when zero.
`--verify-timeout` remains mux-only.

When a cold worktree launch reaches the observation deadline without native
confirmation, `embody` checks the exact `(session, new_pane)` pane, its OS
process liveness, and positive ongoing launch activity (a live Copilot root
process or a live non-console-helper descendant under the wrapper pane). If that
exact pane is unambiguously live with ongoing launch activity (and no correlated
`pane_exited` event — zero or nonzero — exists), `embody` returns exit 0
with `ok: true`, `state: "starting"`, `session_verified: false`,
`session_wait: "startup-in-progress"`, `startup_in_progress: true`,
`pane_observation`, and read-only `diagnostic_command` / `inspect_commands`
targeting the exact `session:window.pane` without claiming native registration
or staged prompt delivery. If the wrapper pane is merely idling post-exit
(`wrapper-idle`), or the pane is absent, dead, exited, ambiguous, unrelated or
unavailable — or if the state is `unknown` (such as a binding mismatch or dead
head) — `embody` returns exit 3, `ok: false` and `session_wait: "timeout"` with
the same read-only diagnostic commands, without killing, relaunching or
replaying a seed. A correlated zero exit observed at the deadline returns
`state: "launch-failed"`, `session_wait: "exited"`, `exit_code: 0`, and exit 3. It retains target
identity, legacy launch fields and observed uncertainty. A launch or seed may
already have occurred: inspect that target and its existing receipts before any
retry.
An exact nonzero exit observed during this wait instead returns `exited` and
the native code in JSON. The CLI returns that code in the range 1–255, or 4
if the recorded code is outside the portable process exit range.
`live` is a sampled native conversation/process observation, **not** input-ready,
prompt acknowledgement, completed recovery or task completion.

This is provider-first expansion: ordinary callers need no new argument.
New callers treat a missing receipt descriptor as legacy/unknown support.
Before opting into waiting, inspect the **selected executable's** existing
`embody --help` parser surface, not a newer installed payload's docs or package
version. Receipt v1 also declares support on ordinary results/dry-runs.
Prior providers retain the existing no-wait path and reject the optional argument;
provider rollback therefore removes waiting, not the baseline command.
Never probe support with an effectful launch and replay an older form after an
error; retain the original target and possible effects.

### Cold embodiment startup prompts

Windows PSMux new-session creation removes inherited mux-nesting selectors from
the creation client's environment, matching an independent Manager launch.
The caller's environment and existing-session/new-window routing are unchanged.

For newly created worktree sessions (not `--anchor` or existing-mux joins),
`embody --verify-timeout <seconds>` checks mux presence, not native startup or
prompt acceptance. Expired verification returns `ok: false`, `mux_verified: false`
and exit 3; an unavailable probe instead keeps `mux_verified: null` with an
actionable error. Each query is bounded by the remaining verification time.
Creation may already have occurred in either case. Inspect the existing launch
and prompt state before retrying; failure is not permission to resend.
Without requested verification, `mux_verified` remains `null`.

Ordinary cold `embody --seed` launches prefer the existing native startup
boundary for direct Copilot and marked normalized setup commands. The prompt
is staged privately; the final invocation owner claims it and supplies
`--interactive <prompt>`, composing with `--resume=<id>` for the default existing
history unless `--fresh` is explicit. Option-leading prompts use the equivalent
`--interactive=<prompt>` form so the CLI cannot parse their contents as options.
A staged New prompt uses the same path. Typed Resume
staging on other launch surfaces retains its existing owner.

The immediate JSON response reports `seed_delivery: "native-startup"`,
`seed_deferred: true`, its `seed_id` and `seed_reason: "native-startup-pending"`.
It does **not** set `seeded`, `seed_ready` or `seed_submitted` merely because
the mux accepted the command. Observe the existing seed/execution receipts or
native conversation for the eventual outcome; this response is not a consumed
prompt receipt or permission to replay. Superseded or uncertain handoffs refuse
instead of delivering twice. Explicit replacement compares the sampled seed,
revision and unclaimed New custody inside the existing record writer's lock;
concurrent Resume, replacement or claimed handoff remains intact.
Invalid NUL input refuses before staging/claim.
Platform command-length failures retain the staged intent through the existing
definite-spawn-failure restoration path rather than truncating it.

Unrecognized/custom setup commands and `gh copilot` retain terminal fallback;
this exclusion follows recognized wrappers recursively. Normalized setup must
have an available standalone backend in its selected launch/session PATH or
an explicit non-intermediary `copilot_path`; gh-only setup keeps fallback.
Windows normalized setup prefers an existing standalone executable over
`.cmd`/`.bat` wrappers, the VS Code forwarding shim (identified by its companion
`vscode-copilot-launcher` script), and WindowsApps aliases. Forwarders can reject
literal multiline prompts before Copilot starts. Explicit `copilot_path` remains
authoritative; when no standalone candidate exists, ordinary wrapper/alias
fallback is preserved, not certified for literal startup-prompt transport.
An environment-priming script can change backend discovery after preparation;
that opaque setup retains fallback rather than running the script as a probe.
Non-UTF-8 custom PowerShell setup is unsupported for marker qualification and
logs that selection without preventing its existing terminal launch.
`--seed-ready-timeout` applies only there. No post-launch terminal fallback is
attempted after selecting native startup. Ordinary already-live joins do not
deliver a prompt; the explicit startup callback, anchor launches, handoff
cutover and Bridge-owned deferred acquisition retain their own delivery paths.
Subsequent Bridge messages still use the SDK inbox and its
receipts; startup transport does not change their authority.

The existing `launch_seed_stage` writer advertises version 8 for guarded
creation replacement. Only calls carrying `creation_snapshot` require that
version; ordinary legacy staging still uses its existing version-7 baseline.
A guarded caller never sends the new conditional operation to a version-7
resident. The established dispatch path may use its current canonical writer
fallback, retaining the same record/admission checks; this is not a second
mutation owner or an effectful new-form/old-form retry.

### Parent worktree PR visibility

Worktree claim summaries include active PR claims reached through active local
child-worktree edges, including children in another registered project. PR links
rank ahead of worktree links; the PR ledger and settlement responsibility stay
on the child. Direct `resources`, `claims_assets` counts, and finalize gates are
unchanged. No provider polling or claim writes occur while deriving these links.

Current rows carry at most eight ranked links. `claims_link_count` counts all
available ranked links before truncation, and `claims_links_complete` is false
when links were omitted or a descendant could not be resolved.
`claims_projection` reports `inherited_pr_count`, `unresolved_count`, and
`complete`; a remote, missing, unsafe, or cyclic child remains explicitly
incomplete rather than appearing to have no PR obligations. Use
`claims transitive --worktree-id <worktree-id> --json` to inspect the paths and unresolved
edges. Settled child edges and settled PR claims are not followed or inherited.
The producer reuses child records within one publication and refreshes them on
the next; resident and advisory reads consume the published row unchanged.

### Session command catalog

The session-start hook renders its command catalog in-process from the generated
payload declaration and the payload's read-only installation-binding helper.
It preserves the native catalog emitter's exact command paths, availability,
source provenance, and ownership decisions without starting a shell or a second
Python interpreter. Catalog construction errors are reported on stderr; they
do not produce a ready-looking replacement catalog. The hook uses its existing
stderr-write convention so diagnostics preserve the structural output-free
session-start contract without relaxing the scanner's stdout refusals.

Import-time helper failures, such as an interpreter too old for the binding
helper, degrade the catalog the same way. When the catalog, enrichment or
guidance rendering is unavailable, the exact-session guidance file is still
written under the same per-session lock and launch ordering, as a minimal
degraded floor rather than a ready catalog: one warning with a short reason
code (`unsupported-interpreter`, `import-error`, `command-catalog-unavailable`,
`runtime-helper-unavailable` or `session-start-error`), a statement that the
command catalog is unavailable, and the `get worktree-dir` and `state-root`
commands that obtain lifecycle facts directly. If the hook's own runtime helper
is missing, only the stderr warning is emitted and no guidance file is written.
On Windows, the session-start hook selects the first non-WindowsApps `python`
on PATH that reports Python 3.10 or newer, falling back to the first such
`python` when none does; the floor then reports `unsupported-interpreter`.

The session-start compatibility bootstrap does not stamp or provision a missing
runtime. Explicit setup or the first tool invocation owns installation instead;
the Windows first-use dispatcher reports its provisioning progress on stderr and
respects the selected update authority.

### Direct telemetry origin

`session-binding --session-id <sid> --telemetry-origin` reports `schema: agent-worktrees.telemetry-origin.v1`. A `direct` result includes the canonical `repository_id` and `worktree_id` in `origin`. Worktrees matches the session projection to the worktree's current session record and checks that the repository identity receipt matches the registry. It does not use the caller's directory or the mux pane's directory.

This mode supports cell installations that store worktree records under a verified repository identity. Name-keyed legacy and app-footprint installations cannot prove the original repository identity and return `state: unknown` with `origin: null`. An unavailable, incomplete, invalid, stale, ambiguous, restored, or delegated binding also returns `unknown`. Unmanaged sessions, including sessions run directly in an anchor checkout, do not have this binding.

Use the session ID that the application verified when it accepted the operation. Do not use a session ID from an event or a target label. Read the origin once for the operation, not for each event. This result identifies the local origin; it does not prove that the process is still running, that another operation acts on its behalf, or that a sink can receive its events.

Check the exact schema in the response from the executable you selected. If it does not support the option or returns an unknown result, treat the origin as unavailable. Do not infer it from the ordinary mux report.

### Terminal identity

At every `sessionStart` (including resume), the hook client probes what only a
process inside the session's terminal can observe and the lifecycle persists a
small, best-effort record as `agent-worktrees-terminal.json` in the session's
state directory. It lets a later tool (e.g. a desktop companion) find and focus
the terminal showing a session -- including sessions started before that tool
was running. `session-binding --json` returns it as `terminal` (`null` when
nothing was recorded):

```json
{
  "version": 1, "platform": "windows", "recorded_at": "2026-01-01T00:00:00Z",
  "copilot_pid": 1234, "copilot_start_time": "<opaque start-time token>",
  "term_program": null, "wt_session": null,
  "console_hwnd": 721460, "console_class": "PseudoConsoleWindow",
  "host_hwnd": 66706, "host_pid": 5678, "host_exe": "WindowsTerminal.exe",
  "host_class": "CASCADIA_HOSTING_WINDOW_CLASS",
  "tty": null, "mux": null, "ssh": false, "live": true
}
```

- Unknown facts are `null`. No window titles, absolute user paths, or secrets
  are recorded; executable names are basenames. `mux` is `{kind, pane}` inside
  tmux/psmux; `tty` is the controlling pts/tty on Linux.
- **Platform scope:** process ancestry and Copilot process identity
  (`copilot_pid`, `copilot_start_time`, `live`) are recorded on Windows and
  Linux, matching the plugin's existing Win32 and `/proc` process-identity
  primitives. Other platforms (e.g. macOS) record only environment-derived
  facts (`term_program`, `mux`, `ssh`); those identity fields stay `null`.
- `live` is computed at read time: `true` while `copilot_pid` still has the
  recorded start time; `false` when the pid was reused (different start time)
  or definitively no longer exists; `null` when unknown (e.g. the start time
  of an existing process is unreadable).
- **Windows:** hooks run without a console window, so the hook client briefly
  `AttachConsole`s to its Copilot ancestor to read `GetConsoleWindow()` (from a
  short-lived console-less helper when the hook itself holds a windowless
  console, where `AttachConsole` is refused). Under
  ConPTY that is a `PseudoConsoleWindow` whose root owner is the hosting
  terminal's top-level window (`host_hwnd`/`host_pid`/`host_exe`); a classic
  console is its own host (`conhost.exe`). This works even when `WT_SESSION` is
  unset (default-terminal handoff). Windows Terminal does not expose tab
  identity to child processes, so `host_hwnd` names the window; a consumer
  needing the exact tab combines it with its own UI Automation tab matching.
- Recording is fail-soft and bounded (~1 s probe budget, typically well under
  0.2 s); it never fails session start.

## Pull-request workflow

> **Deprecated author surface:** author-side PR commands have moved to
> `agent-pull-requests <verb>` (and `<repo> pull-requests <verb>` via the
> front-door router — see [agent-pull-requests CLI reference](../../agent-pull-requests/docs/cli-reference.md)).
> The `agent-worktrees` author PR verbs below remain supported for backward
> compatibility and emit a suppressible `stderr` deprecation notice (internal
> peer calls from `agent-pull-requests` suppress it automatically; internal
> peer/fleet verbs such as `pr-watch snapshot`/`population`/`inventory`/`checks`
> and `pr-author-*` remain quiet).

The `pr-*` family drives PR-gated landing (config `pr.enabled` / `pr.required` —
see [config-reference.md § PR workflow](config-reference.md)). `push-changes`
then targets the *feature* branch, never the default branch (in PR mode, prefer
`agent-pull-requests push`). The verbs are
self-describing: `pr-status` prints the active actor-effective `flow:` profile,
and `pr-merge` refuses (naming the reason) on a repo where the effective flow
does not authorize that action. Full narrative in
[worktree-lifecycle.md § Landing the change](worktree-lifecycle.md).

### Routine publication reconciliation

Normal `push-changes` and `git sync` automatically reconcile a lost publication
acknowledgement from the source-owning checkout. The unique live numbered private
PR must retain ordinary publication ownership and an exclusive destination.
Fresh provider/ref observations must agree on a head that is an ancestor of the
pinned, clean source commit. An intact completed backed-sync checkpoint proves
an accepted rebase result; without that checkpoint, the same verified ancestry
permits a non-forcing continuation recorded as `source-lineage`. The stale saved
head need not be an ancestor of the accepted result: an earlier successful
rebase publication can legitimately have replaced it. Both heads are retained,
not discarded. Source-lineage settlement also records the unique immutable
merge base of the accepted head and configured upstream, so later sync and
publication do not mistake upstream merge history for the PR's source series.
That base is revalidated with the rest of the plan.
No confirmation token or ownership waiver is used. Changed
ownership/destination, corrupt evidence and unrelated history remain refusals.

Acknowledgement loss outside that settlement case still uses the existing
verified publication paths: a non-forcing fast-forward retry, or an independently
verified source replay after a rebase. The preflight checks ownership,
destination and provider/ref agreement before deferring; it neither settles
tracking nor authorizes a rewrite through this fallback. Corrupt recovery
evidence still refuses rather than silently falling back.

Reconciliation retains source, original saved and observed commits plus a private
`agent-worktrees-pr-reconciliation-<id>.json` audit in the worktree's Git metadata.
It settles tracking through the normal publication transaction without a push or
PR edit. `push-changes` then publishes the pinned source with bounded, non-forcing
transport and normal hooks; a racing unrelated remote update is not overwritten.
`git sync` instead preserves the next backed transition before rebasing.
When the remote PR ref has been deleted, reconciliation first refreshes the
tracked PR through its provider. A confirmed merged/closed PR no longer needs a
live publication ref; an open or unobservable PR still refuses. Remote branch
deletion after merge is normal. Sync does not finalize or delete the local
worktree branch, and preserves genuinely new local commits while pulling forward.
Dry runs do not reconcile. Review/check/merge gates and rollout policy are unchanged.

### Owner rewrite of a private PR branch

The owning worktree may rebase, squash, amend or drop its own commits and
republish with plain `push-changes` (or `git sync`) at any time; no operator
form, confirmation fingerprint or `--rewrite-pr` flag is needed. When the
bounded source-replay proof cannot be established, publication falls back to an
owner rewrite only after every ordinary ownership check passes (owning checkout,
publication ownership, open PR, saved head equal to the provider head, attested
destination). The fallback still refuses when:

- another worktree in any adopted project tracks a live PR on the same branch
  name and destination (a same-branch collision is never overwritten);
- the source has no commits beyond the upstream default branch;
- the remote head moved to anything other than an ancestor of the source or a
  clean refresh of the published head (its tree must equal the three-way merge
  of the published head with the upstream point it incorporates), so a
  reviewer's commit, a hand-resolved conflict or an edited merge is refused --
  integrate it first;
- a moved remote head is not confirmed by the provider as this PR's head, or a
  head to be replaced cannot be fetched for backup.

Routine reconciliation before `push-changes` defers to this path for a numbered
PR under the same conditions instead of demanding retained publication
evidence. The push is leased on the exact observed remote head. Before any
rewrite, the published, remote and source heads are retained as local refs under
`refs/agent-worktrees/backup/<branch>/<UTC stamp>/<label>`; only the newest five
stamps per branch are kept. Recover a bad rewrite with
`git for-each-ref refs/agent-worktrees/backup/<branch>/` and a normal branch
reset to the retained commit. A backup write failure refuses the rewrite.

### Owning-worktree PR history recovery

Prefer normal `push-changes` or `git sync` from the source-owning worktree's CWD.
Do not request operator approval merely because publication acknowledgement or
the old replay checkpoint is missing: a verified owned fast-forward above is
ordinary continuation, not history replacement. After an intentional rebase
or squash, `push-changes --rewrite-pr` publishes the committed source as-is.
It force-pushes without a saved-head or remote-head lease only for a verified,
exclusively owned, worktree-scoped private PR head. The command still checks
the owning worktree, the exact destination, and that the provider PR is open
when it is numbered. Unattested legacy records and custom heads without the
worktree suffix must still meet their existing ownership and exact-lease
checks. Plain `push-changes` and break-glass recovery do not gain unleased
rewrite authority.
When that context or ordinary
ownership/lineage proof is unavailable, select the
recovery worktree explicitly with its project configuration and run recovery:

```text
agent-worktrees push-changes <recovery-worktree-id> --config <project-config> --break-glass-reason "<reason>" --json
```

Recovery of the author's own existing numbered PR from its owning worktree is
line-of-business work and needs no operator approval. The command computes an
exact PR/provider/repository/head-ref, destination fingerprint, full source
commit and expected remote commit preview and binds it automatically. The saved
head remains separate from the current head agreed by the provider and remote
ref; disagreement or an unreadable/deleted ref refuses before any effect. The
preview also binds the original publication authority, proposed action and any
validated recovery evidence, and is revalidated immediately before taking
effect. Add `--dry-run` to print the bound operation (PR, source commit, saved
head, expected head, evidence) and its preview fingerprint without changing Git
refs, tracking data, audit files or the remote head; with `--json` the same
structured preview is returned as `recovery_preview`.
A caller may pin that preview with `--confirm-break-glass <preview-fingerprint>`;
if the source, reason, destination, saved publication, expected head, action or
evidence changed since, the pinned call refuses with exit 2 and the new preview.
Re-preview and retry rather than reusing the stale fingerprint.

If an existing completed backed-sync checkpoint proves that its exact result
is already the agreed published head, the preview prefers `settle-publication`:
confirmation updates only local publication bookkeeping, never pushes or edits
the PR, and leaves later local work unpublished. The preview binds the checkpoint's
new base; settlement records that base and its corresponding publication patch ID.
Equal source/remote commits
or matching patches alone do not establish this proof. Otherwise `rewrite`
publishes the pinned committed source as-is with the **previewed live head** as
its exact CAS lease, not a silently refreshed saved lease. Both actions bind the
preview and revalidate the plan immediately before taking effect.
Malformed, unreadable or dangling historical checkpoints explicitly mark
settlement evidence `unusable` and disable settlement, not the rewrite preview.
Invalid ref arguments and failed optional Git probes receive the same treatment.
The imperfect evidence snapshot is preview-bound and preserved unchanged;
it is neither repaired nor accepted as authority.
Outside the routine backed reconciliation above, ordinary `push-changes` and
explicit rewrites that lack verified exclusive ownership of a worktree-scoped
private head retain their saved-lease refusal.
Historical
ownership, suffix and replay bookkeeping may be waived; provider-confirmed
destination, exact remote lease, serialization, protected refs, clean source,
real hooks and fresh PR review/merge gates are not. Title/squash options and
new-PR use are inapplicable. Source and actual agreed published commits are retained at
the reported `refs/agent-worktrees/recovery/...` refs before transport.

Azure recovery recognizes the standard secure SSH and HTTPS addresses of the
same organization/project/repository. Other hosts, organizations, projects,
repositories, non-default ports and plaintext destinations remain distinct;
this source observation does not change the saved publication destination fence.

The selected worktree's Git metadata contains private
`agent-worktrees-pr-break-glass-<id>.json` audits with the reason, bound
operation, authorization basis, confirmation binding (`auto-bound` or
`explicit`), original saved publication evidence, retained refs and observed
invoker/session context. Unknown attribution
stays unknown; this is not authenticated identity. Private rationale and invoker
details are not posted to the provider. Audit `succeeded` records successful
transport or the explicitly named bookkeeping settlement, not completed
review/merge: a subsequent persistence failure explicitly
reports that the remote was published and needs reconciliation. Do not repeat a
push to repair a tracking or audit error. A failed transport is followed by a
bounded exact-ref observation: an approved commit on the remote is reconciled
as succeeded, an unchanged leased head is failed, and an unreadable or different
head is audited as `unknown` with an explicit reconciliation warning. Never
repeat a push while its outcome is unknown. Inspect the provider and remote first.
See the worktree skill's PR workflow reference for retention and restore guidance.

`create-pr` and `push-changes` additionally accept explicit
`--publication-origin ID` and repeated `--publication-label LABEL`.
`pr-publication-labels` attaches/repairs that metadata without another create
or push. See [publication-origin labels](pr-publication-labels.md).

Networked actor-specific commands resolve a shared **effective actor profile**:
configured/base `PRConfig` + live provider permission + a matching GitHub
`pr.roles` override. Thus a conservative base can become `pr-self-merge` for a
configured maintainer role, while an explicitly non-self-merge Read/Write role
remains on its review path. A confident read-only permission also demotes an
otherwise unscoped self-merge profile. An unknown/unreadable permission falls
back to the configured base: conservative bases fail closed, while a legacy
base that is itself self-merge preserves the historical fail-open contract.
Repos without `pr.roles` and non-GitHub providers keep their prior behavior.

| Subcommand | Description |
|------------|-------------|
| `create-pr` (alias `pr-create`) | Squash the worktree's commits, publish the PR head branch, and open the PR. When an open PR already exists and `--no-open` is not set, explicit `--title` or `--body`/`--body-file` updates the existing PR's metadata (`metadata_update`) while preserving or restoring valid source attribution. Flags: `--title`, `--body`/`--body-file`, `--draft` (open not-ready-for-review), `--new` (force a fresh head branch for a parallel PR), `--no-open` (push only; never opens or edits remote PR metadata; with no PR recorded yet, the result's `pr_open_skipped` and a `no PR opened` reminder say none exists; a re-run against an already-recorded PR still reports that PR), `--hold` (deprecated alias for `--draft`) |
| `pr-ready` | Move a draft PR **out of draft** — request review |
| `pr-abandon` | Explicitly abandon a genuinely superseded numbered PR after confirmation, or cancel one qualified unpublished local attempt with `--creation <pr-id> --expected-revision <revision> --reason <reason> --confirm`. Local cancellation is not provider closure or merge; see [eligibility and runtime contract](pr-creation-cancellation.md). |
| `set-pr` | Record PR metadata (`--url`, `--number`) when the PR was opened out of band by a provider sub-agent |
| `pr-status` | Show tracked PR metadata + live verdict / conflict / merge state and supported native gate evidence. `--repo <slug> --pr <n> --json` reads an explicit target through the same one-shot observation as `pr-watch snapshot`. Tracked mode prints the effective actor `flow:` and flags pull-forward once merged; `--no-live` stays offline. |
| `pr-research` | Read-only lookup of a repository's live provider settings (`repos/<owner>/<repo>` + default branch protection) to suggest matching `pr:` policy keys; never writes config. On GitHub, `repos/<owner>/<repo>` retries only classified transient read errors within caller/acquisition deadlines and reports redacted single-line classified errors (`[rate_limit]`, `[server_error]`, `[timeout]`, `[network]`, `[authentication]`, `[forbidden]`, `[not_found]`, `[invalid_request]`). Shared watch/merge callers of `get_repo_policy` remain single-shot. |
| `pr-nudge` | Ask this repo's bound automated reviewer (`pr.reviewer`, e.g. GitHub Copilot) to (re-)review the active PR. Nothing to nudge (unconfigured/unsupported) is reported, not an error; a successful request is async -- poll `pr-status`/`pr-watch` for a fresh verdict |
| `pr-author-nudge --repo <target> --number <positive-number> --json` | Explicit target-qualified native reviewer request; optional `reviewer-request` author capability, initially enabled GitHub only. Preserves claimant and target policy; distinct from tracked `pr-nudge`. See [native author operations](../../agent-pull-requests/docs/author-operations.md#reviewer-requests-are-not-verdicts) for no-op, acceptance and unknown-result semantics |
| `pr-thread-resolve --repo <target> --number <positive-number> --thread <native-id> --expected-candidate <fingerprint> --expected-thread <fingerprint> --operation-id <key> --json` | Optional ADO and GitHub selected discussion closure (positive numeric native thread ID on ADO; opaque GraphQL node ID on GitHub, never a numeric display index). Preserves claimant/target policy and uses the existing consumed-before-write ledger; never calls legacy bulk resolution. See [selected native resolution](../../agent-pull-requests/docs/author-operations.md#selected-native-thread-resolution) for evidence, permission and unknown-outcome semantics |
| `pr-thread-reopen --repo <target> --number <positive-number> --thread <native-id> --expected-candidate <fingerprint> --expected-thread <fingerprint> --operation-id <key> --json` | Optional ADO and GitHub resolved-to-active/outdated discussion transition through the same admission, permission and consumed-ledger owners. See [selected native reopening](../../agent-pull-requests/docs/author-operations.md#selected-native-thread-reopening) for original-outcome recovery and unchanged legacy behavior |
| `pr bar` | Check a PR against its merge bar, clause by clause, on one head: `ci_green`, `review_on_head` (the reviewer's latest completed review is on the head; `--reviewer`, default Copilot's; rate-limited/unavailable Copilot placeholder reviews are ignored), `review_findings_zero` (that review reports no open or previously missed findings, and agrees with the threads), `threads_unresolved_zero` (outdated threads are closed), `human_reviews_answered` (people only; an app reviewer is not one), `mergeable`, `merge_policy` (the repo's own policy through the shared classifier: no hold label, not a draft or WIP title, no outstanding change request (any reviewer's latest verdict, an app's too, or the provider's own review decision; a provider-required review is pending unless the provider affirms this actor may bypass it), and an approval on the head where the policy requires one -- resolved for the acting identity's role; an actor demoted by live authority needs a person's approval on the head). Every list is read to its last page; an unreadable page or an empty check list is `unknown`, never met, and a head that moves mid-read makes every clause `unknown` (mergeability the provider is still computing is not a change: the latest answer stands). The read is the repo provider's `PRProvider.get_bar_snapshot` (GitHub reads it today; a provider without one reads every clause `unknown`). `pr bar [<owner/name> <n> \| <n> \| <worktree-id>] [--reviewer <login>] [--json]`; exit 0 met (or merged), 10 pending, 11 failed, 12 unknown |
| `pr rounds` | Track open plus previously missed findings on each reviewed head. Exit **0** for `done` (zero findings on the current head) or `continue`; **20** for `plateau` (no improvement for `--plateau-passes` measured rounds, default 3); **21** for `round_cap` (`--max-rounds` with findings, default 6: split or narrow the PR); **12** for `unknown` (unparseable counts or a failed or mixed read). Clean and CI-only reviews without findings do not use the cap. `pr rounds [<owner/name> <n> \| <n> \| <worktree-id>] [--reviewer <login>] [--max-rounds N] [--plateau-passes N] [--json]` |
| `pr-watch` | `snapshot/status <repo> <pr> --json` reads configured native gate evidence once; `threads` reads discussion bodies and reply fingerprints on demand; `diff` reads a unified diff without tracked reconciliation or invented completeness/candidate evidence. `wait <repo> <pr> [--until …]` blocks for transitions with an opaque cursor; `cursor <repo> <pr>` captures the baseline. `subscribe/stop/ownerstatus` use the existing shared subscription owner. See [repository-configured observation](pr-observation.md) for native requirements and ownership. |
| `pr-watch checks` | Built-in `lenses`, `record-self-review`, `verify-self-review` and `scope-report` for an explicit repository/workspace. `export-config` writes read/check policy; optional `--include-author` also preserves author policy without self-merge/bypass grants. Workers use the delivered file through `--config`. Configured checks also gate publication mandatorily. See [publication checks](pr-publication-checks.md). |
| `pr-watch reply/requeue` | Explicit, bounded ADO discussion replies or recovery of an existing build-policy evaluation; no new pipeline, approval or attestation. See [remediation](pr-remediation.md) for freshness, evidence, deduplication and reconciliation requirements. |
| `pr-merge` | Signal **merge consent** on an approved PR (applies the bound `automerge_label`); the review gate merges when satisfied. `--all` / `--loop` for sweeps |
| `pr-complete` | Reconcile the worktree after its PR merged — fast-forward past the squash-merge (or rebase), dropping the local commits the squash already absorbed |
| `pr-diff` | Read the active tracked PR's current unified diff (reviewer-side; provider support varies -- Azure DevOps does not expose one) |
| `pr-comment` | Post a general (non-verdict) comment on the active tracked PR: `pr-comment <body>` |
| `pr-review` | Publish a review verdict on the active tracked PR: `--approve` / `--request-changes` / `--comment`, with an optional `--body` |
| `attribution-audit` | Config-only check: flags this repo's `pr.head_pattern` for the branch-name leak class (embeds `{machine}` while `pr.source_attribution` isn't `true`; `{worktree_id}` is never flagged -- it isn't part of `pr_head_name`'s rendering contract, so it can't actually leak). Plain mode prints findings and exits 1 if any are found (0 if none); `--json` exits 0 whenever it can report findings (empty or not). A configuration-load failure exits 1 in both modes |
| `attribution-prepare` | Emit a source marker, or prepare a UTF-8 `--body-file`, for an external PR tool without provider access. Optional `--tag` supplies an adopter-owned label; `--omit-source` honors anonymous publication. Ordinary `--json` retains `version`, `marker`, `body`, `attributed`. Separate `--comment-origin` emits compact origin data; its optional `--capabilities` discovery and exact `--source-root` plus absolute `--config` support independent consumers without borrowing their CWD. Existing calls keep their CWD-based behavior. No comment composition or publication occurs. See [compact comment-origin](../skills/worktree/references/pr-attribution.md#compact-comment-origin-producer) for the actual contracts, privacy and rollback rules. |
| `identity-github status/setup/refresh/rotate/verify/decode` | Optional shared-key carrier backed by a verified **private** GitHub repository (`owner/repo`), storing only an opaque symmetric keyring (no machine/worktree/PR data). Reuses repo-scoped GitHub auth and caches keys locally (`0600` POSIX / DPAPI Windows) so PR publish and lookup make zero network calls. `--initialize --confirm-first-owner` creates an absent keyring create-only; `--require-encrypted` enforces fail-closed encrypted attribution; `rotate` adds a new active key while keeping prior keys for decoding historical PRs; `decode` decrypts an `enc=` token or full source-attribution HTML comment. |
| `identity-vault status/setup/verify/decode` | Local optional shared-key setup and decoding for an already configured agent-vault database and independently running service; no project is required. Setup auto-discovers the installed `agent-vault` peer from the current installation cell when `--vault-argv` is omitted (or accepts explicit `--vault-argv` JSON + optional `--vault-context` receipt), requires a running service, accepts `--require-encrypted`/`--no-require-encrypted` (persisted fail-closed in `identity-vault-policy.json`), and persists non-secret installation-scoped source selection after population and a fresh cache-loader/encryption probe. Supports both single 32-byte base64 keys and multi-key version-1 JSON keyrings. Status is read-only; verify exercises the persisted normal reader; decode decrypts an `enc=` token or full source-attribution marker locally. `--prompt` is explicit; first-owner creation requires both `--initialize-owner --confirm-first-owner`. See [identity-vault](identity-vault.md). |
| `pr` | Namespace grouping the `pr-*` verbs |

`get pr-profile` / `get pr-required` / `get pr-provider` are deliberately
network-free configuration queries. `get pr-profile` reports the configured
base disposition (`direct` | `pr-human-merge` | `pr-agent-merge` |
`pr-self-merge`); use live `pr-status` for the acting identity's effective
profile when `pr.roles` or live merge authority can change which verbs apply.

An optional [tracked comment/review Python embedding](../../agent-pull-requests/docs/tracked-publication.md)
can bind these same parsers/handlers to an already selected workspace owner.
It adds no CLI flags or automatic host enrollment; ordinary `pr-comment` and
`pr-review` syntax, output and provider semantics remain unchanged.

After a recorded PR squash-merges, `pr-complete` verifies its original head
against reachable upstream commits and replays only later local commits.
Candidate discovery ignores unchanged diff context, so independent edits near
the PR's hunks do not hide a valid squash boundary. Each candidate still needs
an exact whole-tree result from applying the original binary PR diff to its
parent; a merged label or a patch-ID match alone never authorizes dropping
commits. Stored publication patch IDs retain their existing format.
Missing or conflicting proof retains the ordinary rebase/refusal path, and a
durable pre-completion backup remains required before history changes.
Each operation creates a new recovery ref named
`refs/pre-complete-backups/<branch>/<operation-id>`, retaining the complete
branch name, including slash-separated components. Linked worktrees and repeated
completions retain independent backups; an existing ref is never replaced.
The legacy `refs/pre-complete-backup` is left untouched. JSON reports the exact
`backup_ref`, including after a replay failure; human output prints
`git switch --detach <backup_ref>` to revisit the retained state.



### Observed check failure diagnostics

GitHub and Gitea `pr-watch` results (including timeouts and `checks_failed` events) and the `pr-status --json` live block include `check_failures`: the failing check's `name`, `state` (provider conclusion), `source` (`check-run` or `commit-status`), `url` and available `description`. Human output prints the same names and links. Gitea reports the latest observed commit status per context and resolves safe server-relative links against the Gitea server. GitHub results can include optional checks omitted by `gh pr checks`.

The GitHub REST reader treats a run as superseded only when complete check-run pages prove a newer run with the same name and GitHub App on the observed head. A newer run must have a higher run ID and start after the earlier completed run finishes. Failed attempts proven to be historical appear separately as `superseded_check_failures` and do not keep the current rollup failed; `superseded_check_failures_omitted` counts additional historical failures. Concurrent runs and runs without enough identity evidence still count as current.

`checks_scope: "observed"` is intentional: this rollup includes optional checks,
not just required CI. A reviewer runner failure does not mean the required CI
aggregate failed. Required-check completeness is separately verified at the
admin merge boundary; these diagnostics neither weaken nor replace that gate.
Direct GitHub merge tries the normal server-protected operation first, pinned
to the expected head (or a freshly observed head). GitHub enforces its effective
checks and reviews, including legitimate check reruns. If that operation refuses,
only an already configured admin fallback can proceed, and its existing strict
required-check verification still applies. A failed head lookup or changed head
cannot authorize that fallback.
An accepted normal merge can enter a provider queue. `pr-merge --now` reads back
the lifecycle state before reporting a completed merge; accepted but unfinished
requests report `merge-pending` and retain the obligation to watch. An unreadable
completion is explicit and never reported as landed.
An untracked direct merge discovers the head in the CLI before mutation and
retains that exact pin for completion readback; unavailable discovery refuses.
Completion lookup failures expose the exception type, not raw exception values.
Merge-attempt receipts retain `merged` and `completion_verified` across providers.
The latter is null when independent completion verification is unsupported.
`checks_complete` reports whether the provider's observed check evidence was readable and complete, or is null for providers that do not supply diagnostic coverage. An empty failure list from an unsupported provider is not proof that no failure exists. Known failures survive missing or malformed pages and are reported with `checks_complete: false`; incomplete evidence cannot produce a success or none rollup.

Diagnostics retain at most 64 current failures and 64 superseded failures per snapshot, and 2,048 characters per
text field. `check_failures_omitted` reports any additional failures; shortened
text is marked `[truncated]`. Only HTTP(S) diagnostic links without embedded
credentials are emitted. Raw annotations and job logs are not fetched on each
watch poll; the diagnostic link is the drill-down path when a summary is absent.

## Status bar segment (tmux / psmux)

`status-segment` prints a **single styled line** classifying the worktree at
the current directory (or `--path`) relative to its upstream default branch.
The launcher wires it into each session's bar **per session** (it does **not**
own your global `~/.tmux.conf` / `~/.psmux.conf`) -- but the bar does **not**
poll this command on its render path. Instead the `status-updater` watcher
calls it *off* the render path and pushes the result into the `@aw_seg` session
option, which the bar reads with zero per-render spawn (see *Off the paint
path* below):

```tmux
set status-interval 15
set status-right '#{@aw_seg} %H:%M '
```

Output (what the watcher stores in `@aw_seg`) is the resolved session title
followed by a colored state block:

| State | Color | Meaning |
|-------|-------|---------|
| `DIRTY` | red | Working tree has uncommitted changes (modified, staged, or untracked) |
| `FINAL` | green | Landed on upstream AND *proven* currently safe to clean: a refreshed (fetched) classification with zero held claims, zero open follow-ups, and no other blocker |
| `MERGED` | orange | Landed on upstream but **not (yet) proven** safe to clean -- see below |
| `UNUSED` | grey | Clean; no commits **and no conversation** since the fork point |
| `CONVO` | teal | Clean; no commits, but the session held conversation turns (annotated with the turn count, e.g. `CONVO 12💬`) |
| `WIP` | amber | Clean; ahead with content not yet on upstream and no open PR |
| `PR` | blue-violet | This worktree's own published pull request is still open; local edits do not unset it |
| `ORPHAN` | magenta | No merge base with upstream |

A trailing `↑ahead`/`↓behind` tag mirrors the picker's inline sync status.
`MERGED` may carry a compact `C<N>`/`F<N>` marker suffix for held claims / open
follow-ups, plus an independent `U*`/`OC*` suffix (any state, not just
`MERGED`) for an unconfirmed `upstream_containment`/`open_claims` fact
respectively (worktree-finality-and-obligations Phase 9's per-fact freshness
markers); see
[worktree-lifecycle.md § FINAL vs MERGED](worktree-lifecycle.md#final-vs-merged----the-closure-descriptor-split)
for the full closure-descriptor rules that decide `FINAL` vs `MERGED`.

The status bar and Picker qualify `MERGED` for downstream source work:
`DIRTY*` for uncommitted changes, `WIP*` for unfinished source, and `MERGED*`
when some owned state is unknown. An unsettled outbound or child-worktree PR
is a claim, not a status qualifier. Inspect those obligations using `claims
show` or the Picker's claims column and markers.
`DS?` marks unknown state alongside a known obligation in the compact
display. The check follows up to 128 unsettled worktree and PR claims, using
the current list classification when available and otherwise using tracked
Git and PR state. It does not fetch or change cleanup eligibility.
In classified list JSON, use `closure.display.label` (or its qualified
`closure.display.aggregate.label`, when present) for status; `state` remains
the raw Git/session classification, not the PR lifecycle. Older readers may
show the underlying Git state for `PR`, and newer readers ignore the retired
PR qualifier in older aggregate displays.
`closure.display.aggregate` holds the qualified text, and
`closure.downstream_obligations` holds the evidence. The status bundle carries
the same evidence in its optional `facts.downstream_obligations` field,
separate from the checkout's `facts.git_state`.

The `CONVO` state refines `UNUSED` using session turn-count detection: a worktree
with no committed work is only truly *unused* when its session also held zero
turns; once it has held conversation, it renders as `CONVO` with the turn
count (mirroring the picker's `💬` annotation and `cleanup`'s
"conversation-only" preservation). The upstream default branch (`main`/`master`)
is auto-detected per repo, so the segment works regardless of which project the
binstub belongs to.

Flags: `--path PATH` (classify another worktree), `--fetch` (refresh
behind-counts from the remote -- off by default so the poll stays cheap),
`--plain` (no `#[style]` directives), `--no-title` (state block only).

### Machine-readable current state: `list --json --current`

`list --json --current` reads the resident's maintained, bounded Worktrees
publication, including `state`, `ahead`, `behind`, and integer `dirty` counts.
Ordinary production JSON/stream listings use this authority by default when
the resident is enabled; `--classify`, `--cache-only`, and `--fresh` do not
authorize caller-side git/session/mux reconstruction. The Manager explicitly
requires `--current`, and incompatible engines report an upgrade error rather
than dropping that requirement.

`list --json --current --worktree-id <id> --refresh` explicitly asks the
resident producer to reconcile that record's session registry and bound/mux
liveness, then waits for its own successful publication barrier. The running
resident must advertise `worktrees-refresh-v1`; an older resident refuses this
optional operation without disabling ordinary reads. Success includes a
`point_refresh` request/generation/revision receipt bound to the reconciled
`worktree_id`, `creation_nonce` and `path`. Refresh resolves the same status,
platform, checkout and ID/suffix selection as the response. No readable match,
an incomplete observation, malformed session-registry metadata, or a returned
identity differing from the receipt refuses success. Strict Refresh checks raw
registry structure and session identities before permissive legacy parsing can
discard or coerce them. Unindexed discovery also requires an absolute selected
checkout path so unmatched metadata cannot be mistaken for an empty registry.
Workspace matching honors Windows case/separator semantics and path-component
boundaries, while POSIX paths remain case-sensitive. A record that becomes
malformed after selection or during observation terminates only its Refresh
request without a receipt; ordinary roster publication continues.
Legacy records without a creation nonce use the same absent identity in the
receipt and published row; Refresh does not fabricate a nonce to match them.
Backfilling a legacy registry advances its canonical lifecycle revision so an
older full-record save cannot erase the discovered Resume target. Strict Refresh
also refuses if that revision changes during observation.
Legacy initialization rereads the record under its canonical lock, preserves a
concurrent initializer's registry, and refuses a replaced incarnation before
writing or stamping liveness.
Reusing a request ID with different filters also refuses.
It never falls back to caller-side scans or saved rows and cannot be combined
with `--follow` or `--passive`. `--fresh` alone is still a publication read,
not this explicit reconciliation. For a full project-wide publication barrier,
`list --json --current --refresh` (without `--worktree-id`, `--codename`,
`--stream`, `--follow`, `--cache-only`, or `--passive`) requires the resident's
`worktrees-project-refresh-v1` capability, runs a coalesced full project sweep
with fresh display observations, and returns a `project_refresh`
`{request_id, generation, revision}` receipt.

An installed tmux binary with no running server is a healthy empty session
inventory, not a failed probe. Its recognized no-server responses do not block
current-roster publication or make session liveness unknown by themselves.
Permission errors, timeouts, missing executables and other probe failures remain
unavailable evidence; they are never treated as proof that sessions are gone.

Responses include complete generation/revision/count provenance. Ordinary
JSON and one-shot stream listings wait up to 60 seconds (`WAIT_TIMEOUT`) for a
usable resident publication. An absent resident reaches the existing startup
owner; temporary producer contention, stale availability and bounded transport
timeouts do not emit cached success or an intermediate cleanup error. If no
usable current publication becomes available within 60 seconds, the command
exits with status 1 and emits a terminal JSON error naming the last observed
reason instead of polling indefinitely; callers may still apply a shorter
overall timeout or cancel earlier. Recovery attempts are throttled, and live
owners are never restarted merely because a read is slow. Authentication,
malformed replies, invalid requests and unsupported contracts remain explicit
failures.
The internal bounded/advisory reader and explicitly selected saved-preview
bootstrap retain their separate contracts; saved rows are never labeled current.
`list --json --passive` selects that bounded reader for unattended and
cross-host reads such as `fleet`: one resident attempt that never starts,
recovers, waits for or wakes the resident and records no list or producer
demand (the request carries `passive: true`, which the resident honors by
neither renewing scan demand nor waking its producer for an unpublished
project); otherwise the saved roster labeled `availability.status: "advisory"`
with its `projection.observed_at`, or a JSON error (exit 1) when none is saved.
A resident's passive answer adds `projection.freshness`: the age of that
resident's last successful publication of the project (`refreshed_age_s`,
`null` if it has not published it since election) and its bound (`bound_s`,
the larger of 45 seconds and three monitor intervals). The age is measured
when the read is served, so a stalled sweep loop ages out rather than vouching
for an old roster, and it counts from when the resident began collecting that
publication's facts, so a stalled collection cannot publish an old roster at
age zero; an unpublished-since-election or overdue roster is labeled
`availability.status: "stale"`. The point-read client also honors an explicit
overdue age and bound if a compatible resident omits the label. Passive reads
keep those rows as stale evidence; a waiting current read uses its existing
deadline rather than returning the overdue publication. Worktree state-change notifications (every
tracking-record save, such as create, resume, status and finalize, and every
retirement removal) and mux lifecycle changes (a managed-mux session's live or
attached-client change, or a registered session vanishing from the mux listing)
wake the resident and republish the affected project on the next sweep without
renewing its demand.
These events reuse the existing push wake, whose single flag coalesces a burst
into at most one immediate follow-up sweep. Changed paths are deduplicated, up
to 256 per sweep; an overflow or an unresolvable path republishes every project
the resident has published rather than growing a queue. A changed project stays
queued until a publication succeeds, for at most three sweeps, so a transient
mux-listing failure or deferral does not lose the event; after that it ages to
stale like any other unrefreshed roster. Resolving a path uses
only in-memory caches and the projects registry (no Git or subprocess). Each
affected project is then published at most once per sweep through the same
sequential, project-locked path as a demand-driven publication, with the same
cost and governance re-check before each project. While the resident drains or
is superseded, it drops events and refuses publications; a successor vouches
only for its own publications, so a project whose event was dropped at cutover
reads stale until it is republished.
A resident that predates the marker rejects it as an invalid request; the
passive read then also returns the labeled saved roster, never a demand read. It
cannot be combined with `--follow`, `--glance` or `--refresh`, and the feed
refuses a passive subscription. Runtimes that
predate it reject `--passive` as an unrecognized argument (exit 2).
Ordinary JSON snapshots and `list-sessions` also carry the Bridge turn
fields described under `fleet` when Bridge supplies matching evidence. Session
rows match their own native ID, not the workspace's latest transcript. A
listing with no matching Bridge evidence retains its older shape. Passive,
cache-only, mux-detail and streaming worktree reads retain their existing
output and do not query Bridge: these are also used by Bridge to discover
Worktrees and must not reenter that inventory read.
`--stream --follow` holds the engine-owned snapshot/update feed. See the
[engine/Picker contract](engine-picker-contract.md) for barriers, order,
selection, recovery and cutover rules.

The emitted `state` draws from the **same `WorktreeState` vocabulary the status
bar uses**, including the session-derived `convo` (a clean, commit-less
worktree whose session held conversation turns -- the lowercase data-contract
form of the bar's teal `CONVO` block). Centralized in
`git_ops.refine_state_with_session` so the bar and the picker can never drift
apart. State is part of the current publication even without `--classify`.

Every row carries an additive `reciprocal_relation` object for presentation.
Its `binding` and `control` axes preserve the difference between an
authoritative bound session and a separate controller, while `state` provides a
compact summary: `bound-here`, `controlled-elsewhere`, `handed-off`, `terminal`,
`ambiguous`, or the no-relation baseline `unbound`. `actions` contains a
`navigate-worktree` target only when one active controller identity is
unambiguous. Unknown, restored-stale, unsupported, incomplete, or conflicting
evidence reports `ambiguous` with no action. These fields never alter the
record's head, liveness, occupancy, or resume target.

When a row carries `caller_worktree`, `list --json` also adds a normalized
`caller_state` object so consumers do not re-derive the host relationship: the
host worktree id plus the best-known `state` (`resolved`, `gone`,
`unreachable`, `ambiguous`, `unresolved`, or -- in cross-host reads --
`unknown`) and, when resolved, the host's machine/platform,
path, and tracking status. Every such delegate row also carries
`delegate_finalizable` + `delegate_finalizable_reason`, encoding the manual
inheritance rule now made programmatic: a delegate becomes finalizable once its
host is `finalized`, `complete(d)`, or gone. The reverse edge is surfaced on
explicit legacy/detail host rows as `delegates` (the delegate worktree ids plus
their own finalizable/not-finalizable verdicts); current rows omit that graph.
Allocation IDs are opaque: their spelling never proves a missing caller's host.
A qualified `machine/project/worktree` selector can locate an unambiguous
live reporting host; cached row labels and configured routes cannot bind that
identity. It never falls back to another host's matching ID. A matching ID
under conflicting legacy or current names instead remains `unknown`
(`host-identity-conflict`), not absent or silently retargeted. A bare ID
can resolve an actually present, unique caller, but absence remains `unresolved`
without a host selector. Physical selectors spanning multiple execution
environments and duplicate reporter slots cannot prove a missing caller gone.
A selected-project inventory leaves a missing caller in another project
`unknown`; that project's absence was not observed.
An unnamed source still participates in ambiguity: a matching caller ID there,
or incomplete unnamed-source coverage, leaves a qualified caller `unknown`
(`host-reporting-unavailable`). Withdrawing a guest's names cannot make an
empty native roster prove the guest's active caller gone. Current complete
unnamed inventories can still prove that an unrelated ID is absent, without
restoring withdrawn names.
Failed probes are incomplete unnamed coverage, never proof that their configured
route is a current reporter name. They cannot establish a caller absent or a
visible terminal caller unique. Bare caller IDs require current complete coverage
from competing sources because their lookup is fleet-wide; successful legacy
responses retain their naming fallback.
Absence also requires complete cardinality: integer `selected_count` and
`roster_count` must equal the number of unique returned IDs. A filtered current
publication can prove an actually observed caller terminal, but cannot prove an
unobserved caller gone. Missing or malformed count proof remains non-authoritative.
Every competing source must currently exclude that caller ID before a terminal
row can authorize inheritance or a selected source can prove absence. This uses
actual source inventories, not cached names as a shortcut. Complete legacy
inventories remain useful for ID exclusion and bare-ID status proof without
claiming a current reporter identity. An advisory, expired or filtered guest source cannot disappear
behind a current terminal native row; the execution freshness recheck applies
the same rule.
`fleet` and `delegates` accept a host's roster as proof that a caller is gone
or terminal only when it is a current publication (`projection.quality:
"current"` with no `availability` label) whose `projection.freshness` proves a
republish within its bound: finite, non-negative `refreshed_age_s` plus the
local time elapsed since that host's probe started no greater than `bound_s`.
The resident measures its age when it answers, and the fleet probes hosts one
after another, so a slow later host can expire an earlier host's proof before
the delegates are judged. A saved, stale, unproven, or unlabeled roster
(for example from an older runtime) leaves a missing caller `unknown` and never
authorizes finalization (`delegate_finalizable: false`, reason
`host-roster-advisory`). `delegates --execute` repeats that check immediately
before each finalization, so a caller roster that has outlived its bound since
the snapshot leaves the remaining delegates unfinalized (an `errors` entry with
reason `host-roster-advisory`). The command destination comes from the delegate's
containing configured fleet source, never its reported machine/platform.
Execution results expose that destination separately as `source.machine` /
`source.env`; reporter rename or withdrawal cannot retarget it.

When a worktree record carries profile-assignment history, the ordinary
`list --json` row includes `current_profile_assignment`: the bound assignment
for the worktree's asserted head session, or `null`. A never-assigned row omits
the key. Pass
`--profile-assignment-history` on an explicit diagnostic/detail read to also
include the bounded `profile_assignments` history and
`latest_profile_assignment` (which may be pending, bound, or abandoned).
Cache-polled Picker rows therefore stay constant-size as history accumulates.
Fields are neutral and machine-readable: policy, opaque assignment label,
selected profile, bag generation/position, timestamps, lane, disposition,
session binding, and optional handoff predecessor session. The one-shot launch
token is never included. `list-sessions --json` attaches the bound assignment
to its actual session row.

### Left segment: worktree identity

`status-context` prints the **left** side of the bar -- the worktree's
identity rather than its git state. The launcher applies it **per session**
alongside the right segment:

```tmux
set status-left-length 100
set status-left '#{@aw_ctx} '
```

It renders three fields:

| Field | Style | Source | Example |
|-------|-------|--------|---------|
| Machine | Black, bold | Current reporting-host view (else live host detection), not a stored worktree label | `example-host` |
| Environment | Badge: white on an OS-keyed background (win=blue, wsl=purple, linux=orange) | Current execution platform short code, independent of the historical worktree id | `win` |
| Repo : id4 | Black | Record `repo` + the worktree id's 4-char suffix | `copilot-extensions:8e45` |

Like the right segment, the watcher classifies the worktree by `--path` and
stores its initial rendered view in `@aw_ctx`. This per-session presentation
cache can retain the last rendering until refreshed; it is not persisted
worktree identity or authority. Each new context render uses the
[current reporter view](execution-identity.md#reporter-naming-and-tracking-data).
Outside a tracked worktree it falls back to live machine/platform detection and
omits the `repo:id4` field. Flags: `--path PATH`, `--plain` (no `#[style]`
directives).

### Off the paint path: `status-updater` (psmux + tmux)

Polling `#(agent-worktrees status-segment)` directly from the bar is tolerable
on **tmux**, which runs `#()` jobs asynchronously and caches the result between
`status-interval` ticks. **psmux** (Windows) does not: it runs `#()`
synchronously **in the render path**, so a ~600 ms binstub spawn (two fresh
PowerShell processes for the two segments) fired on every repaint. Under
Copilot's high-framerate TUI that made muxed sessions sluggish on anomalous-potato
and unusable on slower hosts.

`status-updater` is the **single, cross-platform watcher** that fixes this on
both muxes. The bar reads **precomputed session options** instead of spawning:

```tmux
set status-left  '#{@aw_ctx} '          # identity  (machine | env | repo:id4)
set status-right '#{@aw_seg} %H:%M '     # disposition block + live clock
```

Two seams spawn one detached updater per session (psmux via the relocated
`launch-session.ps1`, tmux via `launch-session.sh` -- both now owned by
Worktree Manager, see below):

- the **launcher**, on psmux/tmux create and on every attach/join; and
- the **`sessionStart` hook** (`register-session` → `_spawn_status_updater`),
  which re-asserts the updater at the start of every Copilot session.

```text
agent-worktrees status-updater --session wt-<id> --mux <psmux|tmux> --path <worktree>
```

It renders **in-process** (paying Python import once, never re-spawning the
binstub), pushes the static identity into `@aw_ctx` once, and refreshes the
dynamic disposition into `@aw_seg` every `--interval` seconds (default 15) via
the cheap native `set-option` verb. Between updates the bar does **zero**
process work; the mux only re-runs the strftime `%H:%M` clock. Non-worktree
sessions leave the vars unset and render a blank bar.

**Single-instance election + self-healing.** Because both the launcher (on
every attach/join) and the `sessionStart` hook may (re)spawn an updater, each
one claims an `@aw_updater` token; a newer updater wins and older ones
self-retire on their next tick (the cross-platform equivalent of the old
`flock`). An updater also retires when a **version deploy supersedes its
runtime** — the active version slot no longer matches its `sys.prefix` — so updaters
don't pile up one-per-version across deploys (dotfiles #911). The two spawn
seams are what make that safe: whichever fires next (a launcher attach or the
next session's `sessionStart`) re-seeds a current-version updater, so a bar left
dark by a supersede recovers instead of staying blank until a manual attach
(dotfiles #915).

**Liveness is transient-tolerant.** The loop distinguishes a *definitive*
"session gone" (`has-session` ran and reported non-zero) from a *transient* mux
hiccup (a timed-out/errored `has-session` under a busy high-framerate TUI). It
retires only on a definitive gone, a lost token, a superseding runtime, or a
sustained run of transient failures (a genuinely wedged mux) — a single timeout
no longer silently kills the bar for the rest of the session (dotfiles #915).

Flags: `--session` (required), `--mux {psmux,tmux}` (default: auto-detect),
`--path PATH` (worktree to classify), `--interval N` (seconds, min 2).



Ordinary worktree launch does **not** deploy, overwrite, or delete your global
`~/.tmux.conf`. The launcher applies the bar and session behaviors with
`tmux set -t <session>` (session-scoped, no `-g`) when it creates or rejoins a
worktree session, so your personal tmux config and any ad-hoc tmux sessions
sharing the same server are left untouched. The single source of truth is the
Worktree Manager-deployed `~/.worktree-manager/versions/<current>/bin/session-options.sh`
(the interactive mux launch scripts relocated there in Phase 3b Sub-slice 2a
Step 2; agent-worktrees' normal mux path no longer ships or deploys its own
copy, aside from the packaged Python-only non-editable fallback installer's
materialized self-contained copy set).

Settings that **cannot** be session-scoped -- server-global `escape-time` and
the keystroke-passthrough root key table -- are **not** applied automatically
(they would leak onto every session on the server). They live in the opt-in
`apply-mux-keybinds.sh`, deployed alongside `session-options.sh`. Run it once
per machine, or wire it into a machine-restore flow, if you want that
behavior: it persists a clearly-marked managed block in `~/.tmux.conf` (so it
survives server restarts) **and** applies to any running server.
`--no-persist` tunes the running server without writing the file. Deleting
the marked block removes persisted defaults, not settings already applied
to a live server.

PSMux differs from shared-server tmux: create/join automatically sources
`psmux-passthrough.conf` and then Companion bindings into the named private
worktree server. Those are automatic scoped defaults, not universally opt-in
keybindings. Ordinary status/behavior options still target the named session.
The separate optional `apply-mux-keybinds.ps1` deliberately applies its fragment
to **every listed live PSMux server**, including personal sessions, and persists
a marked block in `~/.psmux.conf` unless `-NoPersist` is selected.

Neither ordinary launcher rewrites personal mux files. Explicit helper
persistence and separately guarded legacy installer-owned-file retirement are
different operations; an old filename/header does not authorize removal of
unknown or edited personal configuration. See
[PSMux wheel input](mux.md#psmux-wheel-input) for native forwarding and
target/application capability limits.


## Claim handoff locality

Every handoff actor must match its receiving project's exact tracking record,
actual execution platform and absolute checkout namespace, including same-name
native records with an unscoped machine registry. Mixed historical/current
producer references use full-record locality at admission and acceptance;
stored references and producer metadata are not relabeled.

An accepted bundle can finish or retry from its consumer and child records
without requiring a retired source ledger or acquiring a new cross-machine
fence. Receiving-side identity, platform, namespace and artifact checks still
apply; acceptance does not authorize a foreign execution space.
Before releasing source claims, the transaction persists child-specific
`source_owner_refs` for validated source aliases. This optional version-1
metadata survives local/remote serialization and is used only for accepted
completion of those exact children. Older bundles still support exact source
references; an alias-only retry without either the source ledger or durable
proof fails explicitly rather than guessing equivalence.

## Opening with a retained prompt handoff

A preservation-capable Worktree Manager can reopen a stopped worktree, or
reattach if it becomes live while the launcher resolves again, when its previous
prompt handoff is unconfirmed. It warns and preserves the prompt
and handoff unchanged, using admission-only execution rather than submitting
that prompt again. Existing history selection is unchanged.

The call-scoped `AGENT_WORKTREES_RETAINED_SEED_PLANS=1` hint requests a plan with
`seed_preserved_id` and `seed_preservation_version: 1`. Manager forwards that identity as
`resolve --worktree-id <id> --preserve-seed-id <seed-id>` when the local launcher
resolves again, and sets `AGENT_WORKTREES_DEFER_RETAINED_WARNING=1` on the
initial pre-resolve so the retained-prompt notice prints once inside the
interactive resume summary rather than twice. That selector never requests delivery, even if the original
handoff has since been released. A missing, replaced or conflicting selection
refuses before staging another intent. Combining preservation with `--restore`
refuses before any bound-process recovery. The launchers also skip legacy prompt
delivery for a preserved plan. Verbose timestamped `launch/<Phase>` progress
lines are gated behind `WORKTREE_VERBOSE=1` or `AGENT_WORKTREES_LAUNCH_PROGRESS=1`,
while durable `activity.jsonl` timing and delayed slow-stage wait notices remain
active by default.

Older Managers do not request these plans and keep the original safe refusal.
Older Engines may ignore the optional hint, but reject an unsupported explicit
preservation selector before effects; there is no weaker retry.

Explicit delivery of an unconfirmed retained prompt still refuses. A changed staged
identity between planning and execution also refuses rather than consuming the
new intent. Opening the worktree is not a delivery receipt or permission to
discard, restore or replay the retained prompt; reconcile its original handoff
separately. Liveness, hosting and execution admission checks remain in force.

## Resolve previews

`resolve --dry-run --worktree-id <id>` is read-only, including with `--json`
or when forwarded to another machine. It does not record a resume, assign a
codename, reserve a random profile, stage or consume a launch prompt, refresh
instructions, restore/reclaim a process, or append launch activity/trace logs.
Existing record/session/seed state is inspected without creating writer lock
sidecars. Execution-space authority, configuration preflight and seed
revision/cold-start checks still apply; refusal does not change durable state.
A current typed launch seed takes precedence over leftover legacy prompt text;
a newer legacy revision still supersedes the typed seed.

JSON existing-worktree previews retain the normal launch-plan shape and set
`launch.preview` to `true`; the returned worktree retains its current resume
count and timestamp. Base-repo JSON plans remain flat and set `preview: true`.
Base-repo previews skip the informational dirty-file scan so Git cannot refresh
the checkout's index as a side effect.
Explicit profiles and existing-session profile replay remain visible. When a
new random assignment would be needed, selection is deferred until a real
launch: `launch.preview_warning` explains that no profile was reserved (the
interactive preview prints the same warning). A preview's command is advisory,
not an admitted launch; resolve again without `--dry-run` to execute.

Restoring an existing worktree with `--restore --dry-run` is refused without
restoring a session.
`--json --new --dry-run` remains unsupported and creates nothing.
Interactive dry-run requires an explicit worktree, `--new`, or `--base`;
it does not open the state-maintaining picker.

## Remote launch options

Machine-targeted JSON and interactive resolve use the same option policy.
Ordinary remote plans preserve resume opt-outs (`--no-resume`,
`--no-fast-forward`), bare/restore mode, dry-run, recovery, projection/seed
deferral, bridge kind, profile and parent/caller lineage. Valued arguments are
quoted for the target's declared shell. JSON's internal direct-launch setting
does not disable remote multiplexing: `--target-no-mux` is the explicit override.

Cross-space `--owner-ref` creation and raw Copilot arguments are unsupported and
refused before a remote plan is emitted; invoke those operations on the target.
Structured remote prompt admission supports its New/Resume selector and mux
choice only (queued seed staging is intrinsic). Additional behavior options
are rejected before SSH rather than omitted from the request. Staged seed IDs
and launch-request admission/status options remain target-local, not selectors
to forward through `--machine`.

`--require-native-seed` on a non-preview remote JSON prompt negotiates version-2
target admission and remains on the identity-only second-hop launch. Optional
`--launch-attempt-id <32-lowercase-hex>` binds the Manager's saved attempt to the
target receipt; without the newer receipt capability it requires that remote
native-prompt path. Preview uses refuse before mutation. Old receivers or mismatched receipts fail
visibly without stripping capability flags or automatically repeating New.
See [the engine-Picker contract](engine-picker-contract.md#ssh-launch-prompt-admission)
for the envelope, persisted receipt and read-only status fields.

For journaled local and seedless actions, pair that ID with
`--require-launch-attempt`. Explicit New, worktree and base resolution then
records a prompt-free, durable initial receipt before effects and binds the
returned worktree/seed/request IDs before publishing the plan. The same flags
survive local re-resolution and SSH forwarding. Seedless SSH planning is only
forwarding evidence, not target admission. Structured prompted admission also
accepts this fence, requiring a bound version-2 attempt before configuration.
An older target refuses the flag before effects; no weaker fallback is used.
These receipts do not prove native launch or prompt acceptance.
See [resolution receipts](engine-picker-contract.md#launch-attempt-resolution-receipts)
for storage, crash and evidence boundaries.

## Keeping worktrees current

The picker keeps idle worktrees aligned with the default branch, fast-forward
only -- it never rebases, merges, or discards local commits.

- **Inline sync status.** Each worktree row shows its relationship to the
  default branch: `↓N` (behind by N, i.e. stale), `↑N` (ahead by N local
  commits), or `↑A↓B` (diverged). Aligned worktrees show nothing.
- **Auto-fast-forward on resume.** Resuming a *clean* worktree that is
  strictly behind upstream fast-forwards it before the session and setup
  script run, so they see an up-to-date tree. A worktree with uncommitted
  changes or local commits (ahead/diverged) is left untouched. Disable
  per-invocation with `--no-fast-forward`, or globally with
  `auto_fast_forward: false` in `config.yaml`.
- **System menu -> Update stale worktrees.** Fetches once, then fast-forwards
  a single selected eligible worktree or all eligible worktrees in a batch.
  Only clean, strictly-behind worktrees with no local commits are eligible.

## Garbage collection

agent-worktrees runs **no persistent monitor process**. Stale state is reclaimed
on a cadence at two natural lifecycle boundaries -- **picker launch** and
**session end** -- so nothing accumulates without a scheduled task:

- **Orphan mux sessions.** Leaked `wt-<id>` tmux/psmux sessions of finalized /
  gone / untracked worktrees are reaped once idle past the grace window
  (`reap-sessions`); an attached, active, or recently-busy session is spared.
- **Leaked system/bridge worktrees.** The daemon-owned kinds routine `cleanup`
  skips can leak (a crashed daemon, or a caller that finalized without tearing
  its bridge worktree down). The managed sweep reaps only the **provably dead**
  ones -- FINAL or UNUSED, no active process (mux/session/attach), no follow-up
  flag, idle past the grace window -- and rides the same cadence. Run it
  explicitly (with the tracked + orphan-directory sweeps) via `gc`; a caller
  worktree's session ending is when its bridge worktree becomes reapable.
- **Finished session worktrees.** Ordinary (non-managed) worktrees whose work is
  already landed -- `finalized` / merged / git-COMPLETED -- are auto-collected on
  the same cadence once **idle past the grace window** (default 48h;
  `AGENT_WORKTREES_AUTO_CLEAN_GRACE_SECS` overrides), so finished user worktrees
  don't pile up until a manual `cleanup`. The collection reuses the *exact*
  conservative safety of the manual cleanup: only the strictly-SAFE buckets are
  removed; an in-flight claimed resource, a `follow-up`-flagged, paired-pending,
  `empty`/conversation-only, dirty, wip, or unmerged worktree, and any live
  session/mux are all spared. No network fetch is done, so a merge not yet
  locally provable simply waits for a later pass. Session-exit output reports
  only the number collected, not an unbounded list of worktree IDs. Disable entirely with
  `AGENT_WORKTREES_NO_AUTO_CLEAN=1`.

### Expendable Git-ignored content

Everything matched by `.gitignore` (and repository exclude rules) inside a
managed worktree checkout -- including `.test-venvs`, `.test-runs`, nested
`tools/.test-runs`, build outputs, and caches -- is treated as **expendable**
during whole-checkout disposal in `cleanup`, `finalize`, and `dehydrate`.
Do not rely on `.gitignore`d directories inside a worktree to retain durable
outputs; store transient staging/raw dumps in machine-local scratch and lasting
outputs in the knowledge repo, OneDrive, or a designated durable artifact home.

Whole-checkout disposal handles expendable ignored content as follows:

- Immediately before `git worktree remove` (after data, clean-tree, and process
  gates pass), `predelete_blocker` enumerates untracked Git-ignored roots with
  `git -c core.fsmonitor=false status --porcelain=v1 -z --ignored=matching`
  (stopping at ignored directory roots without walking millions of nested files)
  and verifies with size-batched `git ls-files` calls that no selected path
  contains a tracked file. The Git probes ignore inherited `GIT_DIR`,
  `GIT_WORK_TREE`, and `GIT_INDEX_FILE`.
- Removal clears read-only bits, uses Win32 `\\?\` long paths on Windows, never
  follows links, and removes each venv's `pyvenv.cfg` last. If Git/filesystem
  inspection fails (for example on a permission error) or an ignored path
  cannot be removed (for example a running process holds a handle), disposal
  defers fail-closed while the checkout's `.git` root remains intact.
- Explicitly preserved homes (such as `.effort-agenda`, guarded by
  `checkout_data`) remain protected even when listed in `.gitignore`.
- Tracked files (including force-added files inside ignored directories),
  tracked submodules, and non-ignored untracked files keep their normal
  preservation rules.
- `gc` orphan handling, retained checkouts, and session end are unchanged.

### Python bytecode caches (`python-cache prune`)

For qualified Windows whole-prefix relief, first check the executing runtime's
contract, then supply **one absolute runtime root**:

```powershell
agent-worktrees python-cache collect --contract
agent-worktrees python-cache collect --root '<absolute-runtime-root>' --drain --json
agent-worktrees python-cache collect --root '<absolute-runtime-root>' --drain --apply --json
agent-worktrees python-cache status --json
```

`collect` defaults to dry run and includes retired `installed-*` prefixes as
well as unsealed prefixes. `--apply` obtains fresh process, filesystem and
runtime-owner proof; a prior eligible count does not authorize or guarantee
removal. There is no age-only override. Missing capability means the executing
runtime needs an update; the command never loads a newer installer or source
checkout as a substitute.

`--drain` permits bounded repeated passes, not an unlimited operation.
The default aggregate deadline is 1,800 seconds, with a 512-GiB removal cap.
Without `--drain`, the defaults are 30 seconds and 4 GiB. `--max-seconds`
(maximum 3,600), `--max-bytes`, `--max-entries` and `--max-namespaces` can reduce
or tune supported budgets. `--details` includes per-prefix observations.
Unmeasured prefixes and incomplete process visibility remain explicit holds.

Normal update GC can schedule the same planner as a finite Windows worker.
`status`, `doctor` and `python-cache status` report cached measurements,
reasons, observation age and the exact inspection command for the active
runtime root (`cfg.install_dir()`) without recursively scanning the cache.
Before the first completed pass, size is **unknown**, not zero. When running
from a standalone app-footprint installation whose `cfg.install_dir()` differs
from the legacy runtime root (`~/.agent-worktrees`), the report also includes
an additive `legacy_root` entry whenever `<legacy-root>/cache/python` is
detected (`present`, `linked`, or `inaccessible`): it reports only that live
directory state (not size or eligibility) alongside a dry-run
`agent-worktrees python-cache collect --root <legacy-root> --drain --json`
command targeting the legacy root. The [shared contract](../../../libs/agent-procutil/README.md#qualified-whole-prefix-relief)
describes custody, budget, interruption and process-visibility limits.

The older `prune` command remains a separate compatibility interface:

Current launchers use the [shared platform-cache policy](../../../libs/agent-procutil/README.md#platform-cache-provider-contract):
completed version slots reuse private OS-user-cache bytecode; unsealed or
older providers disable writes with `-B`. New launchers do not mint
`unsealed-*` directories. Source-injecting hooks and read-only bootstraps also
disable writes.

Older launchers used `<runtime-root>/cache/python/<namespace>` and could leave
one `unsealed-*` directory per invocation. `python-cache prune` remains the
explicit legacy inspection/removal command; it does not collect the new
owned platform-cache namespaces.

Normal updates additionally perform [bounded legacy relief](../../../libs/agent-procutil/README.md#legacy-update-relief)
through the runtime owner's GC. Only bytecode affirmatively attributed to an
exact, unprotected runtime slot that canonical GC has removed is eligible;
base-interpreter, retained/current runtime and unknown content stays. The
`gc: python-cache-legacy` report distinguishes actual removals, retained
reasons and pending/budget-limited work. This never runs the manual age-only
policy or deletes a whole prefix from process-visibility evidence alone.

```bash
agent-worktrees python-cache prune                    # dry run: report eligible dirs/bytes
agent-worktrees python-cache prune --json             # same, machine-readable
agent-worktrees python-cache prune --apply            # remove eligible dirs
agent-worktrees python-cache prune --root ~/.agent-vault --apply
agent-worktrees python-cache prune --apply --allow-age-only   # Windows/macOS: accept age as liveness evidence
```

By default it inspects `cache/python` under each of this account's plugin runtime
roots (`~/.agent-*`, `~/.worktree-manager`, `~/.budget-guidance`,
`~/.copilot-extensions/*`). `--root` (repeatable) names a runtime root instead.
It is conservative and fails closed:

- It is a dry run unless `--apply` is given.
- It considers only `unsealed-*` directories directly under the cache root.
  `installed-*` and every other name are never touched.
- A candidate is skipped (`non-bytecode-content`) unless its whole tree holds
  only directories and `.pyc` files.
- A candidate containing any symlink, junction or other reparse point is
  skipped (`reparse-point`). Links are never followed. A cache root whose
  `cache/python`, `cache` or runtime-root component is itself a link is
  reported as `cache-root-linked-or-not-directory` and not scanned.
- A candidate whose newest entry was modified within the grace period is
  skipped. A live process still writing bytecode keeps it fresh.
  `--min-age-hours` defaults to 1, must be a finite number, and must be at
  least 1 with `--apply`.
- Liveness evidence is reported as `liveness`. On Linux every process
  environment and command line is scanned, and a candidate named there is
  kept (`referenced-by-live-process`). The mode is `process-scan` when every
  process was read, `incomplete` when some were unreadable (for example
  another account's processes), `unavailable` on platforms without a process
  scan (Windows, macOS), and `unknown` when the scan itself failed.
- Only `process-scan` proves a candidate unused. Under `incomplete` or
  `unavailable` every candidate is kept (`liveness-unproven`) unless
  `--allow-age-only` accepts the grace period as the only liveness evidence
  (reported as `age_only_allowed`). Under `unknown` every candidate is kept
  (`liveness-unknown`); `--allow-age-only` does not override it.
- Each candidate is re-inventoried immediately before removal. Removal is
  anchored to the inventoried directories (directory handles on POSIX,
  non-delete-sharing guard handles on Windows). If any directory was replaced
  in the meantime the candidate becomes `error` (`changed-during-removal`).
  Any I/O error, including on the cache root itself, marks an `error` entry,
  leaves the rest in place, and makes the command exit 1.
  Default discovery skips absent cache paths, but reports inaccessible caches
  through the same error entries rather than silently omitting them.
- `python-cache` needs no project, so it runs from any directory.

## Installation & Config

| Subcommand | Description |
|------------|-------------|
| `install` | Full deploy: runtime + project config + binstubs + terminal profiles |
| `register` | Register a new project (create config + binstub without full reinstall) |
| `unregister` | Deregister project adoption and retire project-owned tool plugin overlay values in its verified checkout family -- never the shared runtime or another project; see below |
| `uninstall` | Remove worktree manager (`--remove-config` ALSO deletes the SHARED `~/.agent-worktrees` registry root -- shared by every adopted project, not just `--project`'s; requires `--yes`) |
| `update` | Re-deploy runtime from repo source + refresh every active registered plugin payload/runtime, purge inactive installed identities absent from an authoritatively refreshed marketplace catalog, and opportunistically refresh the remaining installed-but-inactive payload inventory; then update sibling modules, fast-forward the managed repo anchor(s), and auto-prune legitimately stale Picker pivot manifests. Active or activation-unknown identities are never purged. An inactive inventory refresh/uninstall failure is advisory; an active plugin refresh failure fails the update. Version-gated: skips a runtime whose deployed version already matches its payload (`--force` re-deploys all active runtimes; `--force-runtime NAME`, repeatable, re-deploys only the named runtime(s); `--no-anchor-sync` skips the anchor sync; `--no-prune-pivots` skips the pivot prune -- see `doctor`'s `--prune-pivots` for the same safe subset run on demand). Exit codes and the run's status file: see below |
| `install-status` | Show installation and deployment status; Windows reports the registered session-launch control-plane provider (registration only, not runtime health), not the retired `launch-session.cmd` wrapper |
| `deploy-instructions` | Retire migrated managed instruction files (machine identity now via the `session-machine` sessionStart hook) |
| `machine-context` | sessionStart producer for the exact-session guidance writer (cwd-gated) |
| `get` | Query config values (e.g., `agent-worktrees get repo-dir`) |

### `update` results: exit codes, events, and status

A project may opt its ordinary update into a repository-owned Python controller
with `update_controller: {windows: tools/update.py, linux: tools/update.py}` in
its repo configuration. The path is relative to that project's anchor. Worktrees
runs it inside the existing update-driver request and forwards update options;
an absent or failing configured script fails the request rather than running a
different updater. If the controller cannot be resolved from the local anchor,
the error names that anchor. For a stale, materialized checkout, run
`agent-worktrees repos sync <repo-name>` with the affected repository name;
omitting the name syncs every registered repository. For a missing, bare, or
unmaterialized anchor, restore a checkout containing the configured script or
correct the anchor.
`--no-project-controller` explicitly selects the standalone suite updater only
when the selected update authority permits standalone updates. Explicit project
authority rejects that option, so repair the checkout or anchor instead. No
alternate updater is selected silently. Targeted and phase-specific requests
keep their existing behavior. The controller owns source selection and must
honor configured runtime-source policy and any explicit prepared-source input;
selection happens before Manager acquisition, without changing that policy.

When a full project-owned request delegates its `integration` phase, the
selected engine can advertise `project_integration` in its versioned
`project_controller_delegation` inventory. That phase checks the selected
Manager registration but does not independently recover or install Manager;
the project controller remains responsible for Manager readiness. Standalone
integration retains its existing recovery behavior.
This also applies to an existing configured project controller when no explicit
suite-authority mode has been selected; delegation does not switch that mode.
An explicit standalone selection is never treated as project delegation.

On Windows, ordinary update entry points first test whether the current shell
can create the breakaway process required for durable execution. Refusal exits
before controller discovery, downloads, builds or request submission; existing
requests are untouched. Re-run in the execution host's explicit detached/outside-Job
shell mode (for example async with `detach=true`). Plain async execution and the
updater's `--detach` flag do not escape an enclosing Job. Help, read-only status
and explicit diagnostic/repair selections remain available. `--supervised-debug`
retains its foreground execution route without requiring a durable worker.

The public command submits a durable request before Manager or standalone
execution. `--wait` observes it by default; `--detach --json` returns an
acceptance receipt, and `--request-status <id> --json` is a project-independent
read-only query. `--no-manager` still uses the same execution authority.
Raw automatic engine requests also recheck the optional automatic-ownership
policy at their borrowed execution entry, under the existing authenticated queue
custody. This preserves admission when an older already-running worker drains
a request for the newer engine. An enrolled Manager/external owner, explicit
disable or invalid policy returns exit 3 before native update work. An absent
policy preserves standalone automation; manual requests and Manager-origin
requests retain their existing admission. No submitting/waiting caller lock
stands in for executor lifetime.
`--supervised-debug` uses foreground supervision under that authority.
`--recovery-status` reports restart-confirmed settlement availability;
`--recover-after-restart` settles only old-boot interrupted work without
replaying it. Both support `--json` and need no project.
`--recover-for-repair [--json]` is a separate explicit operator authorization to
release valid queue fences without historical cleanup proof; it runs no
installation. The [shared recovery contract](../../../libs/update-driver/README.md#explicit-operator-authorized-queue-release)
defines its scope and distinguishes authorization from native settlement.
The [Manager reference](../../../worktree-manager/README.md#durable-update-execution)
defines the shared lifetime, output, interruption and migration boundary.

A validated native lifecycle refusal retains its specific reason and
`publication_committed` disposition in the failure diagnostic before the
temporary result is cleaned up. The native nonzero exit remains a failure;
committed incoming publication is not whole-update success.

Required payload acquisition is a barrier before the engine's runtime work:
if its own payload refresh or an active/activation-unknown target refresh
fails, the engine returns that failure without running runtime installers,
anchor synchronization, pruning or local command/profile finishing. Successfully
refreshed payloads remain available for a retry; the error names the cause and
asks the caller to resolve it and retry `update`. Inactive inventory failures
remain advisory.

Payload failure summaries retain a recognized native sharing/lock violation or
I/O/permission cause before shortening the child output to a redacted tail.
Both failed-attempt history and the final result keep that classification;
a successful bounded retry remains advisory history rather than a failed run.
The classification identifies an error class, not the process holding a file.

On Windows, an already-installed payload's update also observes completed write
bytes from its existing strict containment Job. Useful silent copying may renew
the unchanged 600-second quiet allowance; reads, CPU use and unchanged counters
cannot. The quiet allowance covers Copilot's read-only fingerprint, copy and
hash passes over a large payload before it writes. The 1200-second target
budget remains absolute, with its existing
process-tree cleanup reserve. Accounting failure stops acquisition after strict
settlement and never licenses a retry. Default installer, activation-preserving
install and POSIX observation are unchanged. Write activity does not establish
payload validity, successful publication or runtime health.

After native confirmation that the strict Job is empty, output cleanup drains
available pipe bytes and settles its readers and relays without requiring EOF
from an unrelated retained write handle. This does not substitute pipe idleness
for process-tree confirmation or relax cleanup failures, output delivery,
payload validation or retry rules.

The engine collects the logical target selection before acquisition, refreshes
its own payload once, and attempts required registered payloads before inactive
inventory. A required failure stops remaining payload attempts immediately;
retired inactive payloads are not removed until acquisition succeeds. The summary
distinguishes attempted failures from remaining targets that were not attempted.
This does not persist a resumable runtime plan or add automatic retry. The
barrier does not make the existing combined installers prepare-only or undo
Manager's earlier self-update.

`update` (and `worktree-manager update`, which drives it) records each run
through the shared [`update-telemetry`](../../../libs/update-telemetry/README.md)
library: phase and per-plugin events go to
`~/.copilot-extensions/update/runs/<run_id>/events.jsonl` and the folded result
to `~/.copilot-extensions/update/update-status.json` (override the directory
with `COPILOT_EXTENSIONS_UPDATE_HOME`). Each step is its own timed phase
(`payload_refresh`, `engine_runtime`, `binstubs`, `module_update`,
`runtime_reconcile`, `anchor_sync`, `prune`). The exit code is 0 on success and
non-zero for every failure:

| Exit | Meaning |
|---|---|
| 0 | Everything required is current (a restart may still be flagged in the status file) |
| 1 | A step failed (`command_failed`), including a failed Manager cutover |
| 2 | Usage error. Standalone `agent-worktrees update` rejects bad arguments before a run starts, so nothing is recorded. `worktree-manager update` creates the run (and self-updates) before the engine parses the forwarded arguments, so an engine usage error is recorded as the run's failure (`command_failed`, error code `usage`) and still exits 2 |
| 3 | A configuration problem must be fixed first (for example a missing PowerShell, installer or engine, an invalid installer deadline, or an invalid installation context) |
| 4 | Authentication is required |
| 5 | Blocked by contention: a lock that timed out, a file another process holds open (Windows sharing/lock violation), or an installer exit of 75 (the cutover did not complete and the previous generation is still serving). Plain permission or I/O errors are exit 1 (`permission_denied` / `io_error`) |
| 6 | An update step timed out: the agent-worktrees or a registered plugin's payload refresh, or a runtime or module installer. A timeout is always reported as a timeout, never as success |
| 130 | Interrupted |

`--force-runtime NAME` re-deploys just that runtime (repeatable); it is
forwarded through `worktree-manager update`, and a name this update would not
deploy (unknown, inactive, skipped, payload-only or not allowed on this machine)
is a configuration error (exit 3). Inactive inventory failures are
advisories and never fail the run. Telemetry
is best-effort: if events or status cannot be written, `update` warns once,
stops writing telemetry for the rest of that run, and its result is unchanged.

### Deregistering a project (`unregister`) vs. tearing down the runtime (`uninstall --remove-config`)

`~/.agent-worktrees` mixes two things with very different disposability: the
deployed **runtime** (`venv/`, `lib/`, `bin/` -- disposable, `install`
regenerates it with zero data loss) and the **shared registry**
(`config.yaml`, `repos.yaml`, `projects.yaml`, `accounts.yaml`, `snapshots/`,
`pivots/` -- the cross-project registry every adopted project shares on this
machine). `uninstall --remove-config` deletes that whole shared root, so it
is never scoped to the project named via `--project` -- it is a machine-wide,
hard-to-undo action. Passing `--remove-config` alone only reports what would
be deleted (and names any other adopted projects that would lose their
entries); add `--yes` to actually delete it.

To deregister a single project -- e.g. a stale or broken project stub with
no repo and no worktrees -- use `unregister` instead:

```
agent-worktrees --project stale-stub unregister
```

It removes only that project's `projects.yaml` entry, its `repos.yaml`
entry (or, with `--keep-repo-entry`, downgrades that entry to a catalogued
`reference` repo instead of removing it), and its own per-project binstub. It also
retires unchanged tool plugin values identified by this project's exact receipts
in the verified anchor/worktree family. Personal composition, unrelated settings,
operator edits and foreign receipts are preserved; foreign or ambiguous ownership
is refused, not adopted. It never removes the shared runtime or another project's
registration. It refuses
(unless `--force`) when its own tracking still shows live worktrees, tracked
sessions, or an open PR, so deregistering never silently orphans in-flight
work. The project's own per-project state directory (`~/.<project>`) is left
in place; remove it by hand, or with `uninstall --project <name>
--remove-config --yes`, once it's no longer needed.

A normal refusal is a **claims bounce**, not an instruction to add `--force`.
It names active worktree records and their locally recorded unsettled resources,
then directs the agent to inspect `--project <project> claims show --worktree-id <worktree-id>`
with the same selected executable. Help the rightful owners finish the work,
merge PRs through their required review flow, settle resource obligations,
and use normal `finalize` before retrying unregister. Keep the unregister
request open until closure; do not automatically abandon work or kill sessions.
The explicit `--force` path still bypasses this local gate, but its warning
makes clear that removing registration does not settle the outstanding work.

The closure bounce precedes tool overlay retirement. Registration is removed only
after successful project-owned cleanup; a partial cleanup failure retains the
registration and root-scoped retry evidence and reports completed checkout effects.
This is incremental checkout cleanup, not a whole-family atomic transaction.
The same installation owner guard excludes staging and unregister across the final
registered-root/Git-family check and each existing workspace lease/write.

These diagnostics reuse the existing local active-record census; they do not
perform a live process/remote-provider scan or auto-finalize anything. No new
CLI arguments, JSON protocol or installed-host rollout is introduced by those
diagnostics. The optional project-native tool overlay lifecycle described above
is a separate, explicitly scoped checkout side effect.

To remove only full project adoption while retaining a related repository's
editing class, agent preference and repository metadata, use:

```
<agent-worktrees catalog argv[0]> --project related-library unregister --keep-repo-entry unchanged
```

The bare `--keep-repo-entry` (or explicit `reference`) retains its legacy
reference/no-agent behavior. `unchanged` leaves the repository registry entry
untouched. Existing worktree/session/PR guards still apply, and an unowned or
foreign launcher is not transferred or deleted. A retained local worktree-class
repository remains usable through
`<agent-worktrees catalog argv[0]> --project related-library create --json`; it does not need to
rejoin `projects.yaml` merely to create and manage isolated worktrees.
Replace the placeholder with the selected installation's command from the
session catalog, quoted and invoked for the current shell; do not resolve it
through PATH.
On installation-cell hosts, first `create` initializes or validates the
registered repository's cell-local identity and state before loading lifecycle
configuration. It does not add project membership or replace a mismatched
identity receipt.

## Effort Focus

| Command | Description |
|---------|-------------|
| `effort-focus bind <README> --participant <name> --slice <slice>` | Bind this worktree to one open, repository-relative effort slice after validating containment, effort shape/status, and the declared participant/slice |
| `effort-focus show [--json]` | Inspect the raw binding and its current `open` / `closed` / `stale` state |
| `effort-focus bind ... --replace` | Explicitly replace the current effort/slice; silent replacement is refused |
| `effort-focus release --completed` | Release only when the effort is verified `Done`, every Plan and Validation Plan checkbox is resolved, and the active or standard dated archive path is verifiable |
| `effort-focus release --transfer "<tracked objective>"` | Release by recording the named objective that receives responsibility |
| `effort-focus lint <README> [--repo-root DIR] [--participant P] [--slice S] [--json]` | Standalone effort README schema validation -- the SAME checks `bind` runs, but every finding at once with field-specific guidance, and no tracked/registered worktree required (runnable at authoring time or in CI) |

An open focus derives the existing `follow_up` and summary surfaces; it does not
create another cleanup flag. `status --resolved` is rejected while any effort
remains bound. Bind and completed release verify the authoritative Git
root; the existing session-conduct/history-digest read path re-inspects the
contained pointer under the recorded worktree path and stays silent on failure.
Bind also persists `follow_up=true` and replaces the durable summary; release
clears `follow_up` and replaces the summary. Re-assert any follow-up unrelated
to the effort after release.

## Services, Repos & Validation

| Subcommand | Description |
|------------|-------------|
| `services` | Service discovery, staleness checks, passthrough to installers |
| `repos` | Repos registry -- list, find, add, clone, srcroot, `sync`, `account`/`account-for` (owner→gh-login map), `allow-edits` (break-glass edit grants) |
| `refresh-guards [--repo PATH] [--json]` | Explicitly publish caller-scoped [guard facts](guarded-anchor-map.md) after out-of-band edits; no service startup or hook-time discovery |
| `accounts` | gh account identity catalog (`accounts.yaml`) -- list/show/set/remove logins, scopes, login flows |
| `validate` | Validate core infrastructure files |
| `pre-launch` | Check bootstrap staleness (JSON output, for launch wrappers) |
| `launch-update automatic\|bootstrap\|reconcile\|staged` | Submit fixed native maintenance to the shared installation driver (JSON result) |
| `reconcile-plugins` | Reconcile repo-adopted plugin payloads + gated runtimes (JSON output, for launch wrappers) |
| `uninstall-plugins` | Sweep every deployed core plugin runtime via each plugin's own uninstall action (JSON; dry-run by default) |

### Scoped GitHub passthrough (`repos gh`)

`repos gh <repo> -- <gh arguments...>` runs GitHub CLI with the repository's
resolved account. Keep using this scoped entry rather than switching to an
ambient `gh` account when a shell argument fails. For supported
repository-scoped `pr`, `issue`, `run`, `release`, `workflow`, and `repo`
command forms, `repos gh` supplies `-R <owner/repo>` (or positional
`<owner/repo>` for `repo view`) from the selected repository whenever the
forwarded command lacks an explicit repository selector; explicit selectors
(`-R`/`--repo`, URL targets, or positional repository arguments) are preserved,
and `api` and `auth` receive no repository flags. For PR/issue creation,
description edits (`pr edit`, `issue edit`, and `api` `PATCH`), and PR/issue
comments/reviews, `repos gh` automatically stamps source-worktree and
controlling agent-worktree attribution (`<!-- agent-worktrees:source ... -->`)
per the target repository's policy and restores valid attribution on description
rewrites; pass `--no-attribution` before or within `<gh arguments...>` to opt
out explicitly.

On the project-independent route, attribution discovers the source worktree
from the invocation directory. The explicit GitHub destination still selects
the account and publication policy; it does not select the source worktree.

**Windows PowerShell with a `.ps1` entry:** quote comma-joined values such as
`--json 'number,title'` and `--label 'bug,triaged'`. PowerShell evaluates an
unquoted literal `number,title` as an array before the script starts; forwarding
`@args` cannot recover the lost grouping. When a forwarded command fails with a
GitHub CLI argument error matching a comma-split `--json` value, `repos gh`
keeps the original failure output and exit status and prints one diagnostic line
on stderr suggesting `--json 'field1,field2'`. This differs from a native
`gh.exe` invocation and can also break a command that combines `--json` with a
correctly quoted, spaced `--search` value.

```powershell
$aw = '<agent-worktrees catalog argv[0]>'
$repo = 'example-owner/example-repo'
& $aw repos gh $repo -- issue list --repo $repo --json 'number,title' --search 'bug in:title'

$fields = 'number,title'
& $aw repos gh $repo -- issue list --repo $repo --json $fields
```

Both a quoted literal and a string variable preserve the comma list through the
PowerShell script boundary. Quote spaced values normally as well. This guidance
does not claim that a native Windows shim is installed or repair arguments
after PowerShell has already split them.

The generated Worktrees PowerShell payload entry forwards object pipelines to
the selected command as UTF-8 text. A new-footprint slot must advertise
pipeline forwarding; otherwise piped calls stay on the compatible payload
dispatcher. Native redirected standard input remains a separate byte stream.

### Bulk account resolution (`repos account list --json --with-resolutions`)

This optional read-only form adds versioned `repository_accounts`,
`owner_accounts` and `unmapped_owner_fallback` metadata to `account_map` and
the configured `default_account` (null when unpinned).
It uses one strict registry snapshot and the canonical `account-for` policy,
with per-snapshot first-match indexes rather than repeated registry scans.
Malformed account mappings are refused, not treated as an empty map.
Exact registered targets take precedence over owner policy; bare registry names
remain case-sensitive, while GitHub slugs and owners match case-insensitively.
Current snapshots set `unmapped_owner_fallback: false`: namespaces are not
accounts, and a repo exception never becomes owner-wide policy. Older peers may
declare the retired literal-owner fallback. Consumers retain that distinction
and their older-peer lookup path rather than inventing a preferred identity.
Malformed preferred identities and unreadable storage refuse, not empty success.

Use `repos account default <your-login>` to select a preferred GitHub identity,
`repos account default` to read it, and `repos account default --unset` to
remove that preference. Exact repository overrides win over owner maps, then
the preferred account. With no policy, ambient authentication remains unpinned;
neither an org nor a third-party user namespace identifies the operator.
This changes no login, credential or machine-global active account.
The preference is stored as the reserved `account_map["github.com:*"]` entry, preserving
it through existing registry writers instead of adding a field they discard.
Older runtimes do not enforce this policy. Discover the selected runtime's
`repos account default --help` support before configuring it. New CodeSpace
consumers require a wildcard-bearing snapshot to report the same preferred
account and `unmapped_owner_fallback: false`; an older/inconsistent receiver
refuses rather than selecting its legacy owner-derived login.

### Strict repository inventory (`repos list --strict --json`)

Machine consumers that need a complete inventory use `repos list --strict
--json`. Success adds `inventory_authority: "complete"` to the existing
`{repos: [...]}` envelope. A missing registry is a complete empty inventory;
unreadable, dangling-link, malformed, duplicate-key or non-regular registry
files fail with exit 2 rather than silently dropping entries. The command does not write,
discover unregistered checkouts, clone or provision anything. Individual local
checkout availability is separate: use `repos find <name> --registered-only
--json` when a read or operation needs that repository's current root.
Missing first-touch parent directories are normal absence; a broken link,
link loop or non-directory registry ancestor is unavailable storage and cannot
attest a complete empty inventory.

The default `repos list` remains the tolerant interactive listing. Its legacy
JSON has no authority marker and must not be interpreted as a completeness
attestation. An older runtime that does not return the strict marker cannot
establish inventory completeness even if it accepts or ignores the new flag.

### Read-only project registration inspection (`repos registration inspect`)

Setup callers can inspect an explicit absolute anchor and proposed fresh
default without selecting or changing a project:

```text
agent-worktrees repos registration inspect --anchor "<absolute-anchor>" --default-name "<default-project>" --contract-version 1
```

The command always returns JSON. The selected executing runtime declares
`contract: "copilot-extensions.project-registration-inspection"`,
`contract_version: 1` and `supported_contract_versions: [1]` in both successful
and failed replies. Success has exit 0 and `status: "ready"` with `project`,
canonical native `anchor`, `registered`, `agent`, `exposure_source` and
`repository_class`. A registered alias wins over the proposed default even
when another checkout legitimately owns that default name. A genuinely
unregistered anchor receives the default only when that command name is
unclaimed.

The existing strict repository reader owns canonical location/class/exposure;
the existing strict project parser supplies unmigrated legacy adoption facts.
Canonical `agent` takes precedence over a stale adoption mirror. Supported
documents are repository schema 1 (including its unversioned legacy form) and
project schemas 1/2; native home/path expansion and validated installation-cell
selection remain with their current owners. Inspection neither migrates these
documents nor infers permission from an exposed agent or editing class.
Existing directory aliases compare by native file identity, including Windows
extended-path spellings; a second name for the same anchor remains ambiguous.
The project owner's known empty-document/null-project defaults stay empty;
invalid scalar/list documents do not become absence. Legacy base-repository
mode remains singleton rather than being promoted to worktree editing.

Failures have exit 2, `status: "failed"`, `code` and `message`. Ambiguous aliases,
inconsistent roots, occupied defaults, unknown adopted roots, command-name
collisions, malformed/unreadable/unsupported documents and invalid paths or
policies are not fresh absence. Unknown arguments and unsupported requested
contract versions fail before registry acquisition. No registry, binding,
launcher, service, worktree or command is created, changed or reserved.
The result is a point-in-time read, not a write permit or transaction token;
the actual writer still owns its mutation-time checks.

This is provider-first expansion only. Existing commands/routing retain their
syntax and behavior. Callers must establish support from this exact executing
runtime's versioned response, not a package version or newer payload. A legacy
runtime may reject the new read-only request; do not strip required semantics
and retry a registration writer. Later latest-flow adoption must use an
independently runnable incoming reader through the existing construction owner
when the installed provider cannot answer, rather than make old capability
support a replacement veto. No caller migration or installed recovery is
implied by publication of this read contract.

#### Incoming source inspection before installation

The source-owned `scripts/inspect_registration.py` entry runs the same version-1
reader without using the selected runtime:

```text
<base-python> -I -B <incoming-payload>/scripts/inspect_registration.py --anchor "<absolute-anchor>" --default-name "<default-project>" --contract-version 1 --uv "<absolute-uv>"
```

It composes the existing frozen-input constructor in a private temporary control
environment and retains the reader child until it exits. This is preparation,
not installation: no globals, selectors, registrations, bindings or services
are published, and the temporary environment is removed before returning.
The existing dependency/feed, source health, process and cleanup owners remain
in force. The entry requires an existing base Python and selected UV executable;
it does not repair prerequisites or a selected historical runtime.

An optional absolute `--install-source` consumes the matching complete prepared
Source/profile through `install_source.project_inputs` and the same numbered
constructor, including its generated application when present. Without it,
the existing ordinary source-construction path owns dependency acquisition and
builds. Neither form is an alternative registry parser or installation owner.

Only the existing reader's JSON is written to stdout. Reader success and refusal
retain exit 0/2 and their original response. Failed preparation has exit 1 and
an explicit stderr diagnostic; it must not be interpreted as an absent project
or retried as an effectful registration. This entry supplies incoming inspection,
not completed caller adoption, installed readiness or whole-flow recovery.

### Registry sync (`repos sync`)

An ordinary clean, attached checkout with no configured remotes reports
`skipped (local-only repository (no remotes configured))` before any branch
switch, fetch or merge. Dirty and detached checkouts keep their existing skip
reasons. A failed local remote-name observation remains an error; registry
metadata alone is not evidence that the checkout has no remotes.

Remote-backed checkouts retain declared-default-branch repair and the
repository-account-aware `origin` fetch. A configured non-`origin` remote
does not cause automatic remote selection or turn a missing `origin` into a
local-only skip. Authentication, transport and timeout failures remain errors.
Each entry's result is collected independently; a local-only skip does not
make the command fail, while any error still produces a nonzero exit.

### Bare-anchor sync (`repos sync`)

`repos sync` fast-forwards a bare anchor (`core.bare=true`) by moving its
default-branch ref with a compare-and-swap `update-ref`. When the anchor also
keeps an index and checked-out files beside its git dir (a converted ordinary
clone), those files move with the ref: before the ref moves, the sync checks
that no other git process holds the anchor's index lock, that the index
matches the old commit, that the files have no local edits, and that no
untracked or ignored path is in the way of a newly tracked one. If a
check fails, the ref is left unmoved. After the ref moves, it runs the same
two-tree `read-tree -m -u` a checkout would (so `core.autocrlf` applies). Linked
worktrees are never touched. A result that reaches the file-state checks ends
with `; files=<status>`. Earlier exits (a detached HEAD, a branch mismatch, a
missing ref, a fetch failure, divergence, or a failed `update-ref`) leave the
files untouched and carry no `files=` token:

| Status | Meaning |
|--------|---------|
| `refreshed` | Ref and files advanced together |
| `current` | Already up to date; the index matches the ref |
| `none` | A bare repo with no index or checked-out files; nothing to refresh |
| `stale-index` | The index does not match the ref, and no verified prior ref-only sync chain in the branch reflog explains it (for example, staged local edits, an intentional staged revert, or an unmerged index); ref left unmoved. A clean index whose exact tree matches a commit from an unbroken trailing plumbing `update-ref` chain in the branch reflog, with no affected working-tree files modified after that advance, is refreshed automatically once dirty and collision checks pass. |
| `dirty` | The checked-out files have local edits; ref left unmoved |
| `collision` | An untracked or ignored local path is in the way of a newly tracked one; ref left unmoved |
| `index-locked` | Another git process holds the anchor's `index.lock`; ref left unmoved |
| `refresh-failed:<detail>` | The ref advanced (the result names the commit it advanced from) but the files could not be refreshed, for example because another git process took `index.lock` after the checks; fix the cause, then run `git --git-dir <anchor>/.git -c core.bare=false --work-tree <anchor> read-tree -m -u <from> <branch>` (works from any directory; an anchor with checked-out files keeps its git dir at `<anchor>/.git`) |

Any status other than `refreshed`, `current`, or `none` is printed as a
warning.

### Component-scoped updates and installation inventory

`update --inventory --json` is the read-only generation-1 installation-updates
contract of the **executing engine**, independent of its package version. It
returns `{contract: 1, entries: [...]}` with installed/enabled distinctions,
payload, selected-runtime and observed-running versions, installation provenance,
update readiness and actionable limitations. `execution_source` identifies the
executing engine installation for attribution of its durable requests.
The additive `automatic_update_capabilities` list declares
`queued-automatic-ownership/v1` and `borrowed-engine-automatic-ownership/v1`
only when the executing immutable engine and its shared policy implementation
belong to that selected runtime. Missing, older or foreign support returns an
empty list, not inferred capability from a newer payload or package version.
Older version-1 readers may ignore this list. These declarations do not establish
support for a separate Manager policy writer or change any caller's dispatch.
It does not enqueue work, acquire
payloads, start services or request credentials. Missing running evidence is
unknown, not the on-disk package version.

Both inventory and targeted requests bypass suite bootstrap at the public
project and payload entry points. They require an already provisioned engine;
an absent or older unsupported engine reports an explicit error instead of
installing a replacement before validating the request.

`update --target <plugin> [--detach --json]` submits a durable operation for one
already installed, eligible component. It refreshes the selected marketplace
catalog, acquires only that plugin payload, and invokes only its owning runtime
installer where applicable. Module owners retain their ordinary cutover flags;
an update failure is not retried as a fresh installation. Target scope omits
Manager self-update/recovery, unrelated payloads/runtimes, anchor sync, pivot
pruning and suite-wide finishing. Engine targeting requires the scoped installer
contract on both platform scripts. An older installer reports the suite-upgrade
prerequisite instead of widening the request.

Force, forced runtimes, venv recreation and module selection cannot combine
with `--target`. Missing/disabled or policy-gated targets report setup/enablement
or policy readiness rather than implicitly provisioning dependencies. The
targeted engine command retains its own durable custody instead of delegating
through a potentially older Manager; Manager is not a targeting prerequisite.
The existing source, activation-preservation, credential, publication, runtime
retention and durable execution/recovery owners remain authoritative.
Untargeted updates retain their existing full-suite semantics.

Manager's Configuration client uses the generation-1 read response before
offering a plugin action; older providers that reject the inventory option
leave that optional action unavailable with an explicit suite-upgrade path.
Upgraded engines continue accepting old update syntax. No prior syntax is
retired, and rollback never authorizes replay as a broader suite update.

#### Prepared-source suite input

The executing engine's inventory additionally advertises
`runtime_sources: {schema: "copilot-extensions.prepared-runtime-sources", version: 2}`
when it supports a complete prepared-application portfolio. This declaration belongs
to that exact provider, not to the currently installed marketplace payload.
Older inventory readers may ignore the additive field. A caller must establish
this support before sending `update --no-manager --runtime-sources <JSON>`;
missing, malformed or unsupported declarations require an explicit provider
upgrade, never a marketplace fallback or an effectful trial/replay.

The JSON packet has exactly `schema`, integer `version: 2`, `source` and a nonempty
`sources` object keyed by plugin identifier. `source` records the acquired
`commit`, `tree` and `main_seed`. Each runtime record contains an absolute
complete `snapshot` directory and its installed-owner `profile` selection
(or `null` for an unprofiled application). Snapshots must include the associated
first-party artifacts, complete wheel profile, retained wheels and emitted
application. All records must identify the acquired source and one exact
composition, or its declared finalized Main form without Dev composition.
Duplicate fields, unknown request fields and relative/missing inputs
are refused. Keep prepared generations available through queued execution and
retry; the packet is stored in the existing durable request argv, not read from
a mutable pointer or inherited environment.

Index runtime planning keeps the enabling repository separate from the neutral
installer working directory. A source-managed update with no known repository
does not export that working directory as `AGENT_INDEX_REPO`. For a runtime
shared by several enabling repositories, preflight uses Index's own activation
role resolver and prefers a verified host repository over a client repository
before machine-gate and source-target planning. An explicit `AGENT_INDEX_REPO`
remains authoritative; unavailable or failed role resolution blocks preflight
rather than guessing a host. This changes neither the source assembly contract
nor the Index role configuration.

Marketplace payload acquisition remains independent. After refreshing payloads,
the normal engine/module/registered planners retain the installed command owner
and installation root, but consume the matching prepared artifact. Every
eligible runtime must have exactly one source record; missing, unexpected,
inactive or now-gated selections block the whole runtime portfolio before any
installer or local integration runs. Owner validation, exact source pinning,
selected/completed-slot currentness and outcome handling are retained. The existing
executor invokes the admitted source's canonical `install_application` entry;
it does not run the old shell installer or replay a failed application as a
legacy install. `--force` selects a distinct repair generation. Currentness requires
the selected application's matching source/construction declaration, hash-qualified
completion, slot-local interpreter, success receipt and last-known-good selector;
a legacy deploy manifest cannot certify or veto it. Application callbacks retain
their setup/start and serving-state ownership.

Inventory's `runtime_sources.application_profiles` records each profile owner's
read-only selection or explicit query error. Manager uses those exact extras
when preparing the complete portfolio, and the engine re-reads the owner before
planning and execution. Missing required profile support requires a tooling upgrade,
never profile substitution. Raw packet V1 belongs to the explicitly retired
pre-wheel boundary; it is refused rather than adapted. Use the
[standalone force-fresh migration](../../../visions/installer/README.md#legacy-force-fresh-installation)
when the installed provider cannot support V2. Omitting the option retains
ordinary marketplace runtime delivery.
This suite-only input cannot combine with target/authentication/inspection or
recovery operations and never delegates to an older Manager. The
[Manager caller](../../../worktree-manager/README.md#independent-runtime-source-acquisition)
qualifies this exact provider before preparing and sending the packet; its
independent self-source policy and rollout authorization are unchanged.

### Repo-adopted plugin reconciliation (`reconcile-plugins`)

`--apply` submits its canonical work to that same durable execution owner,
including when invoked by the provisioning hook. It still returns the original
JSON summary and canonical exit status. Default planning, `--peek` and
`--check-update` do not enqueue installers. Public `stage-update` acquisition
also uses the owner while preserving its status file and optional JSON output;
`--indicator-state` remains read-only. These adapters do not replace the
stager's own implementation or the installers' existing inner custody.

If worker startup fails after admission, the failed JSON envelope retains the
accepted `request_id` and `log_path`. Pre-admission refusals do not invent them.
Inspect that same request with the owning status reader before another
submission; the receipt does not establish a running worker, native exit or
completed installation, and never authorizes replay or foreground fallback.

On an interactive launch, the launcher reconciles the anchor repo's
`.github/copilot/settings.json` `enabledPlugins`: for each
`<name>@copilot-extensions` it ensures the **payload** is installed (throttled
refresh) and the **runtime** matches the installed payload version, per the
plugin's `runtimeScope` (`none` | `universal` | `machine-gated`) and a multi-machine system
machine gate (`external-repos.yaml` `deploy_machines`). It is local and
version-keyed, so an unchanged re-launch does ~no work. Runs only after the
direct-dispatch boundary (plain subcommands never trigger it); opt out with
`WORKTREE_NO_RECONCILE=1`. See
[`docs/install-contract.md`](../../../docs/install-contract.md#automatic-reconciliation-at-launch-runtimescope) § "Automatic
reconciliation at launch" for the full policy. Headless `copilot -p` launches do
**not** reconcile (repo settings aren't merged there).

For an installation-cell-aware runtime, agent-worktrees delegates actual mode,
desired mode, and mutation authorization to the plugin's vendored
installation-context helper. An authoritative legacy runtime reconciles at its
legacy root without an `install.json` receipt. Namespaced active or
deactivation-required state reconciles only after the helper validates the exact
plugin receipt and root; activation-required, maintenance, invalid, foreign,
orphaned, revalidation, and provenance-uncertain states remain read-only.

Runtime planning also checks the addressed installation's
[`runtime-deployment.json`](../../../libs/installation-context/README.md)
before emitting an installer action. A managed, malformed, unsupported or
foreign policy suppresses only that runtime action and supplies a diagnostic;
it does not suppress requested marketplace payload refreshes or another
plugin's runtime. With no policy, older standalone payloads retain their
existing behavior. A present policy requires a capable owning helper; an older
helper cannot silently ignore it.

`reconcile-plugins --apply` revalidates the installation, plan root/receipt and
deployment permission before either its default or custom execution adapter.
This catches a policy added after planning. Healthy runtimes need no
publication permission to remain selected. Uninstall is a separate action,
not runtime publication.

Apply remains best-effort across independent plugins. Its JSON summary and
optional status file retain the terminal plan's `diagnostics` and unperformed
`skipped` actions (including `copilot-unavailable`). Either makes the apply result
unsuccessful: exit 1 and status `ok: false`, even when no installer ran or every
executed installer succeeded. A diagnostic resolved by a later pass is not a
terminal failure. After successful final-pass actions, outstanding diagnostics
are rechecked read-only, without another apply pass or planning-cache write.
Successful apply is only a reconciliation-phase result, not
proof of complete repository dependency, service-health or authentication readiness.
An empty later plan does not clear a skipped payload action; successful execution
of that action does.

`reconcile-plugins --check-update` remains a read-only compatibility probe with one runtime
action on JSON stdin. It returns
`{"allowed": true, "diagnostics": []}` with exit 0, or `allowed: false`
and recovery diagnostics with exit 3. It bypasses project resolution and never
discovers a repository,
replans or executes the action. Cached payload/root/context changes are refused
through the same execution admission used by `--apply`.
Only Worktrees' staged self-update carries `trigger: "stage-update"`: that
action repeats the stager's owning payload discovery, preserving its supported
`_direct` fallback. It still compares the planned payload/root/context and checks
deployment policy. The marker cannot select another plugin or an arbitrary
payload path, and ordinary marketplace reconciliation is unchanged.
An older standalone payload without policy needs no new policy helper.
Healthy native wrappers submit `launch-update automatic --detach`. Acquisition,
bootstrap, reconciliation and self-installation happen inside the accepted
request, not on the handoff path. `--no-update` skips acquisition and bootstrap;
`--with-reconcile` selects reconciliation independently. These two options are
valid only for `automatic`, which derives its stage rather than accepting a
status path or snapshot. Acquisition refusal or a failed phase is a failed
durable result, never successful installation.
Worktrees publication refusal is retained as a diagnostic without suppressing
independent bootstrap or reconciliation. A reconciliation failure does not
cancel eligible staged Worktrees apply; the final aggregate result is nonzero.

Blocking wrappers submit `launch-update reconcile`, `launch-update bootstrap`
and `launch-update staged --status <path>` rather than running cached argv.
The fixed reconciliation phase invokes the same canonical apply executor.
Handled apply errors retain unsuccessful JSON (`ok: false`), failed status
and a nonzero exit. Lost execution authority or unconfirmed cleanup remains
fatal rather than an ordinary component failure.
It does not reuse the older `reconcile-plugins --apply` command as a capability
probe: an old engine can support that command without the execution driver.
Bootstrap derives a fresh plan under custody and rechecks staleness after
execution. `--defer-worktrees` leaves only self-installation to the staged phase;
independent repository bootstrap actions remain eligible. Staged submission
binds the status bytes and discovered payload fingerprint, revalidates the
selected runtime root and publication permission, and reconstructs canonical
installer arguments/environment. A changed acquisition or source fails rather
than executing a different result. Status-provided argv/environment is not an
execution protocol. `--detach` returns an acceptance receipt with request/log
identity; the default waits for the durable phase result. All fixed phases
can run from a neutral directory; bootstrap without repository/configuration
returns its existing empty plan. An older engine without these request surfaces
fails visibly; launchers never fall back to raw installation.
Direct native installer admission remains that installer's responsibility.

### Teardown sweep (`uninstall-plugins`)

The symmetric counterpart to `reconcile-plugins`, but for removal rather than
install/update: it discovers every core-marketplace plugin payload actually
installed on this machine (independent of any repo's current
`enabledPlugins` -- disabling a plugin does not by itself remove its
already-deployed runtime/autorun state) and, for each with evidence of a
deployed runtime (`~/.<name>/deploy-manifest.json`), invokes that plugin's own
`install.{sh,ps1} uninstall` action. No purge/remove-config flag is ever
appended, so each plugin's own keep-list (durable state/history/DB files)
stays intact -- only executables, autorun registrations, and recomputable
runtime state are removed. Default is a **dry-run**: `uninstall-plugins`
prints the JSON plan (and any `diagnostics` naming what it found it cannot
remove) without touching anything; pass `--apply` to execute it in-process.

Known gaps this sweep surfaces as `diagnostics` rather than silently missing:
a plugin deployed only via an idempotent `init.*` bootstrap script (no
`install.{sh,ps1}`, e.g. `agent-containers`, `agent-mcp`, `agent-machines`)
has no supported uninstall action (`uninstall-unsupported`); `wsl-setup`'s
`WSL-Keepalive-Ubuntu` scheduled task is installed via
`skills/setting-up-wsl/references/wsl-keepalive.ps1`, outside this
convention (`manual-cleanup-required`). `agent-ssh` gets one cascaded step:
its own uninstall does not remove the separate dtssh transport's
logon host launcher, so
`transports/dtssh/scripts/install-host.{ps1,sh} uninstall` is appended
automatically (or reported as `dtssh-host-script-missing`). `agent-worktrees`
itself is excluded -- use its own top-level `uninstall` verb.

### Service source checkouts

`services list`, `status`, single-service actions and batch actions resolve
sources from the project anchor, never from an arbitrary active worktree.
For a bare anchor, discovery and installers use a retained detached checkout
of the configured default branch's commit under the project's state root,
`service-sources/<anchor-key>/<commit>`. The checkout remains available for
redirectors and source provenance; it is not a scratch directory. Existing
checkouts with changed HEAD, tracked content or non-ignored untracked files
are refused, not overwritten. Repository-ignored installer build artifacts
(such as Python bytecode caches) do not prevent later discovery or reuse.
Checkouts are not automatically garbage-collected, since installed services
may still reference them.

Before `install`, `update` or `copy`, synchronization must succeed. Bare
anchors use the existing safe bare-ref synchronization; ordinary anchors
retain their checkout and fast-forward workflow. Fetch failures, divergence,
wrong branches and local-only commits now fail explicitly before discovery or
installer execution instead of deploying stale source. Read-only list/status
operations do not fetch or advance the anchor.

### Deployment ownership (`extensions.agent-worktrees.auto_update`)

A `service.yaml` may set `extensions.agent-worktrees.auto_update: false` to
declare that another deployer (e.g. VAV) owns the service. agent-worktrees
then **skips it in automatic update/install sweeps** (`services --all update`
/ `--all install`). It still appears in `services list`/`status`, and an
**explicit** `services <name> update` (or `--all update --force`) runs it
regardless. Absent the flag, the service defaults to agent-worktrees
management.

## Development

| Subcommand | Description |
|------------|-------------|
| `dev` | Dev venv and test runner |
| `--version` | Print installed version |

## Diagnostics

| Subcommand | Description |
|------------|-------------|
| `activity` | View the persistent worktree/session lifecycle log |

The launcher and lifecycle code record high-level events -- worktree
created/resumed, session started/ended, Copilot exited, mux
attached/detached, changes pushed, worktree finalized/reaped, and
`finalize_skipped_removal` -- to a machine-global JSONL log at
`~/.agent-worktrees/logs/activity.jsonl`. Unlike the per-PID launcher
setup logs under `$TMPDIR/worktree-setup-logs` (capped at the 10 newest
and wiped on reboot), this log persists across reboots and keeps a
rolling 7-day window (1 day for high-volume `boot_trace` launch timing), so
session-lifecycle anomalies can be reconstructed after the fact. Every event
carries the worktree id and, where known, the session id. Long-lived readers
such as the resident status monitor never keep a large log decoded in memory:
a log over 8 MiB is streamed for exact-match filters, retaining only a cursor
and the matching records, and the monitor's health response reports its own
`memory.rss_bytes` / `memory.peak_rss_bytes`. A combined worktree/launch and
lifecycle-event filter reuses that event's incremental cursor, so per-worktree
sweeps never rescan the whole log for each worktree.

```bash
agent-worktrees activity                       # full retained log (table)
agent-worktrees activity --since 2d            # last 2 days (2d/12h/30m/ISO)
agent-worktrees activity --worktree-id <id>    # one worktree's lifecycle
agent-worktrees activity --event mux_attached  # one event type
agent-worktrees activity --lines 50 --json     # last 50 events as JSONL
```

`activity-log` (append one event) is an internal hook used by the
launcher and is not intended for direct use. `--worktree-id` defaults to
the current directory's resolved worktree when omitted (matching most
other subcommands); a caller that cannot be resolved either way fails
loudly rather than logging a `worktree_id: null` entry invisible to
`activity --worktree-id <id>`.

**Disk growth under `~/.agent-*/cache/python`.** Thousands of `unsealed-*`
directories there come from older launchers, especially unsealed, detached or
`exec`-style invocations. Current launchers use the shared OS-cache policy and
disable writes when installation evidence is unavailable, stopping that new
per-invocation growth. This does not itself remove the old backlog.
On Windows, use `python-cache collect --contract`, then the absolute-root
dry-run command reported by `python-cache status` or `doctor`. Review measured
and held bytes separately. Only an authorized `--apply` revalidates the
qualified reclamation proof. Do not substitute age-only pruning for a failed
proof. The older `prune` interface remains available with its separate policy.
See
[Python bytecode caches](#python-bytecode-caches-python-cache-prune).

### Handoff trace (Tier C)

The 13-stage handoff-cutover lifecycle
(`efforts/active/handoff-cutover-lifecycle-journal/`) additionally writes
every stage-mapped event to a **durable, unrotated, per-project/per-worktree**
JSONL sink at `~/.agent-worktrees/logs/handoff-traces/<project>/<worktree-id>.jsonl`
(`handoff_trace.py`), so a full handoff history survives past Tier A's 7-day
rolling retention. Writes take a cross-process advisory lock
(`fcntl.flock` on POSIX, `msvcrt.locking` on Windows) so the CLI, the launcher
hook client, the resident status monitor, and context-handoff's Node process
can append concurrently without corrupting the file. See
`docs/patterns/lifecycle-activity-logging.md` § Tier C for the full contract.
Read it with:

```bash
agent-worktrees handoff-trace <worktree-id|session-id>
agent-worktrees handoff-trace <id> --token <handoff-token>
agent-worktrees handoff-trace <id> --project <name> --json
```

The renderer resolves the owning project, defaults to the **most recent**
handoff attempt for that selector when `--token` is omitted, reads the durable
store with an `activity.jsonl` fallback, and prints the ordered 13 stages with
gaps called out explicitly (`stage 9: never observed`). When the predecessor's
or successor's session-state `handoff-request.json` still exists, the JSON
output also surfaces its lineage fields.

---

## Installer Actions

The `install.ps1` and `install.sh` scripts support these lifecycle
actions:

| Action | Description |
|--------|-------------|
| `install` | Full deploy: runtime, binstub, config, terminal profiles, manifest |
| `uninstall` | Remove runtime and binstub (`--remove-config` for config too) |
| `status` | Check deployed runtime, config, PATH, worktrees, provenance |
| `update` | Re-deploy runtime + binstub, refresh marketplace plugin |
| `update-config` | Regenerate config.yaml (`--force` to overwrite) |
| `refresh-profiles` | Regenerate only Windows Terminal profiles/state |
| `provision` | Lean first-use runtime provision (venv + package + version marker) |
| `stamp` | Stamp the payload pointer/build metadata used by self-provisioning |

### Installer Flags

| Flag | Platform | Description |
|------|----------|-------------|
| `-ProjectName` / `--project-name` | Both | Project name (auto-detected from repo) |
| `-Force` / `--force` | Both | Overwrite config without confirmation |
| `-RemoveConfig` / `--remove-config` | Both | On uninstall: also delete config and metadata |
| `-Machine` / `--machine` | Windows | Machine name (auto-detected) |

### Programmatic Install (Outside Copilot)

```powershell
# Windows -- from the copilot-extensions checkout
cd <copilot-extensions-checkout>\plugins\agent-worktrees
.\scripts\install.ps1 install -ProjectName my-project
```

```bash
# Linux/WSL
cd <copilot-extensions-checkout>/plugins/agent-worktrees
bash scripts/install.sh install --project-name my-project
```

### Remote Deployment

```bash
ssh my-machine "cd <copilot-extensions-checkout>/plugins/agent-worktrees && bash scripts/install.sh update"
```

---

## Config Reference

> **Full reference:** [config-reference.md](config-reference.md) documents
> **every** option — top-level keys, all per-repo keys, the `pr:` workflow
> block, the in-repo `.agent-worktrees.yaml` overlay, backend profiles, and
> the platform-keyed hook maps. The example below is just the common subset.

`~/.{project}/config.yaml`:

```yaml
srcroot: C:\Data\Src              # or ~/src on Linux
machine: my-machine
platform: windows                 # windows | wsl | linux
repo_name: my-project
auto_fast_forward: true           # auto-FF a stale clean worktree on resume (default true)

repos:
  my-project:
    anchor: C:\Data\Src\my-project
    # worktree_root is optional; it defaults to a sibling
    # <anchor>.worktrees folder (here C:\Data\Src\my-project.worktrees),
    # matching the Copilot CLI's /worktree layout. Set it only to override.
    default_branch: main
    remote: origin
```
