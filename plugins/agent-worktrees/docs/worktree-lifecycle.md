# Worktree Lifecycle & Change Management

The single, browsable walkthrough of a worktree's life — from creation through
landing its change to cleanup — and how the two landing paths (direct-push and
pull-request) work. This is the **map**. For the exact operator steps inside a
Copilot session, use the **`worktree` skill**; for the deep PR reference (head
schemes, provider delegation, recovery), see
[`skills/worktree/references/pr-workflow.md`](../skills/worktree/references/pr-workflow.md);
for every config key, see [config-reference.md](config-reference.md); for the
full verb catalog, see [cli-reference.md](cli-reference.md).

> All commands use the `agent-worktrees` binstub (or a project binstub /
> `--project <name>`). Never call the Python modules or raw `git worktree`
> directly — the binstub owns squash, rebase, push, and prune. Context resolves
> **from the current directory**, the way git does.

## The lifecycle at a glance

1. **Allocate.** Create the branch, checkout and tracking record. A checkout
   can exist without a live Copilot session.
2. **Land source changes.** Use direct publication or the repository's PR flow.
   After a merge, `pr-complete` reconciles the local branch with the landed
   result. A clean working directory alone does not prove that commits landed.
3. **Finalize responsibility.** `finalize` checks content, PRs and outstanding
   claims. A `finalized` checkout can still be on disk or in use.
4. **Remove eligible storage.** Before removing a retained managed checkout,
   cleanup rechecks activity, content, claims, follow-ups and retention.

The [worktree flow diagram](../../../docs/agent-lifecycle/worktree.md#what-moves-and-who-moves-it)
shows the decisions rather than treating display labels as sequential writes.

## Agent-bound vs. owned/driven worktrees

Two independent axes describe how a worktree participates in work: **session
binding** (whether the worktree has its own head Copilot session) and
**upstream ownership** (whether another worktree or session created or drives
it). Keep them separate during inventory, tracing, finalization, and cleanup:

| | **Root** (no upstream `owner_ref`) | **Owned child** (has `owner_ref` or active `controllers`) |
|---|---|---|
| **Agent-bound** (`reciprocal_relation.binding.state` is `bound-here` or `handed-off`) | Owns an objective directly through its own head session (for example, a user-launched worktree). | Hybrid agent-bound child: runs its own head session *and* answers to an upstream owner (for example, a dispatched worker session). |
| **Owned / driven (headless)** (`reciprocal_relation.binding.state` is `unbound` or `terminal`) | Standalone checkout with no bound agent (for example, a manually allocated workspace). | Companion or child checkout driven indirectly by another worktree or session (for example, a paired knowledge checkout or a cross-repo child checkout). |

- **Identifying agent-bound worktrees:** inspect `reciprocal_relation.binding.state`
  in `list --json` (`bound-here` or `handed-off` means the worktree has a head
  session; `unbound` or `terminal` means it does not).
- **Tracing upstream and outbound claims:** run
  `claims show --worktree-id <id> --json` to read `owner_ref` (recorded creator)
  and `outbound` (resources this worktree holds as `active` or `at-rest`
  claims). Because `claims show` omits controller records and a
  controller-owned child can have an empty `owner_ref`, also inspect active
  `controllers` and `controller_findings` in `list --json`, following
  `controller_ref` or tracing `controller_session_id` (and leaving unresolved
  responsibility unknown rather than assuming a root). Use
  `claimant-liveness "<owner_ref>" --json` to check whether the upstream owner
  is still alive, and `claims transitive --worktree-id <id> --json` to walk
  nested child worktrees. Close out owned children and paired companions
  bottom-up before finalizing an agent-bound parent.

### Tracking `status: finalized` vs. closure label `FINAL`

Keep tracking state, durable display state, and fresh removal proof separate:

- **`status: finalized`** records only that `finalize` completed at least once.
- **`closure.display.label == "FINAL"`** is a durable lifecycle display
  projection that can survive fetch-free cached polling and settled `at-rest`
  session claims; it shows completed closeout, not permission to delete storage.
- **Fresh `closure.closure.final: true`** requires confirmed default-branch
  containment, zero effective held claims, zero open follow-ups, and a
  cleanable disposition. Removal always relies on the owning cleanup
  operation's fresh revalidation checks, never a cached display label.

A worktree whose tracking record says `status: finalized` still renders as
`MERGED` (not `FINAL`) when lingering self-session claims, unreleased outbound
claims, or open follow-ups remain. Inventory and closeout workflows must check
the closure descriptor (`closure.closure.final`, `closure.label`,
`closure.display.label`, and `cleanup_bucket`) rather than trusting
`status: finalized` alone.

**Committed ≠ merged ≠ deployed.** A commit lives only on the worktree branch;
**merged** (via the default-branch landing) makes the change shared and *primes*
deployment; **deployed** means a running system reflects it (a separate install
step for runtime plugins). Don't call a merged change "deployed."

Creation can select a registered destination with `--machine` and `--repo`
without starting an agent. The
[origin-owned allocation contract](worktree-allocation.md#ordinary-destination-selection)
owns remote capability negotiation, stable retry identity and the distinction
between durable receiving creation and asynchronous origin-claim linkage.

### Background status freshness

The resident status monitor uses a 30-second default correctness backstop.
Existing lifecycle and advisory pushes interrupt that wait immediately; this
does not delay pushed updates or change request, lease, or shutdown deadlines.
The explicit `status-monitor --interval <seconds>` override remains available
with its existing two-second minimum.

Unavailable passive roster reads renew project demand but wake the producer only
once while the same unavailable read-demand episode remains active. Repeated
polls do not pull the full producer forward; the periodic backstop still retries.
Successful owned publication, demand expiry and reactivation rearm the next
unavailable wake. A successful passive read is not a producer-completion receipt:
interleaved healthy reads cannot continually rearm failing-reader retries.
Explicit Picker bootstrap and lifecycle wakes are unchanged.

### Creation starts from freshly resolved repository state

New authoring preflight validates the selected repository's configured knowledge
binding. An absent binding permits basic local managed sessions: worktree and
session bookkeeping stay in the existing machine-local tracking store, with no
knowledge pair or implicit repository creation. A configured but unresolved
binding still refuses before worktree allocation or source preparation; repair
that binding and retry. Valid bindings retain automatic pairing and composition.
Personal-state writes and claim-producing coordination keep their separate
external-root requirements; local launch does not make `state-root` or
`coordination-readiness` ready. Source-only allocation, existing-session entry
and explicit recovery retain their existing admission rules. This check is not
provider authentication or complete application health.
Structured New requests check before their first durable admission, so a denied
request can retain its original identity for retry after readiness is repaired.
The creation-time preflight also completes before the request is marked started,
and creation consumes that validated result. A refusal at either read does not
poison an otherwise unstarted request's fixed allocation.
Previously admitted request recovery keeps its existing ownership checks.
The existing ordinary and structured New syntax and response shapes are
unchanged. Older engines can still refuse an absent binding; callers must not
work around that refusal by disabling statelessness or selecting another store.
If project configuration itself cannot resolve, `coordination-readiness` and
JSON `resolve` return a nonzero error envelope, not invented readiness facts.
The readiness JSON also advertises optional receiver support in an additive
`capabilities` array. `lease-acquire-released-only-v1` describes the
[no-stale-takeover acquisition mode](../skills/worktree/references/leases.md#acquisition-without-stale-takeover);
it does not change `ready`, grant ownership or make expiry a release.
`lease-return-proof-v1` describes optional
[generation-qualified return evidence](../skills/worktree/references/leases.md#generation-qualified-return-evidence)
in the existing lease payload. Callers must discover support before opting a
resource into that contract; legacy receivers refuse opted-in state on rollback.

Before creating an ordinary or paired worktree, agent-worktrees fetches the
configured remote default branch explicitly, even when the remote's ordinary
fetch refspec excludes it. The committed reader's recorded `origin/HEAD`
policy bootstrap and its declared policy branch are related refresh inputs,
including when the configured creation remote is not `origin`. Each required
source/destination ref is attempted once within one shared fetch deadline.
That deadline includes remote and credential lookup and is checked again
immediately before each subprocess. The entire preparation operation, including
base selection and anchor advancement, isolates inherited repository selectors
to the supplied anchor. Existing command-scoped credential settings survive
that isolation, without restoring repository selectors or remote URL overrides.
The update-auth owner may still replace them with its authorized overlay.
Policy tracking aliases retain their configured source. Equivalent source names
use Git's remote resolution order and exclusions apply to resolved names before
ambiguity is assessed; an already
refreshed matching base can be reused despite its ordinary fetch exclusion.
An explicitly configured short source can require a narrow advertisement lookup
of its possible full names, cached only for this operation within the same
deadline. An explicitly configured HEAD uses a narrow symbolic-target lookup
for source identity and fetch selection; exclusions still match its native HEAD
name. Fully qualified names and object IDs need no such lookup. Authenticated
probe timeouts report credential-free diagnostics rather than command arguments.
Before a potentially shared base/policy destination is written, conflicting
remote/source identities are detected using actual destination refs, including
overlapping remote names. Conflicting or unavailable preflight mappings leave
refs and the anchor untouched. Creation then selects a verified local default
branch or refuses if none exists; it never selects the unusable tracking ref,
an unrelated HEAD or a tag instead.
A missing base or policy branch does not prevent refreshing surviving refs;
failures and unavailable policy reads still report degraded freshness. A
policy-only failure reports a refreshed base rather than calling it last-known.
A failed HEAD fetch can still use its available last-known bootstrap to refresh
the first declared policy hop, retaining the degradation warning. Non-symbolic
optional policy HEAD does not block the configured base. The policy reader
itself remains offline.
Only preparation's explicit tracking destinations ignore configured refmaps;
unrelated tracking refs and unchecked-out local branches are not refreshed.
Ordinary explicit-branch fetch callers retain their configured policy mappings.
It chooses the fetched configured default branch as the start point when
available. A clean anchor checked out on its default branch is also
fast-forwarded opportunistically. Dirty, detached, non-default, ahead, and
diverged anchors are never rewritten; creation still uses the fetched remote
ref, or a last-known local fallback when the fetch is unavailable.

Registered repositories used as local marketplace sources receive the same
safe refresh before a directory override is materialized during explicit creation,
adoption, or reconciliation. The bounded session-start hook remains
refresh-free. Fetch failure is non-fatal and is reported as degraded freshness
rather than as a successful refresh. The existing `auto_fast_forward` policy
disables opportunistic anchor movement during creation without preventing
remote-ref-based worktree creation.

### Folder trust follows admitted checkout entry

Creation (including paired knowledge and retained-creation repair), non-preview
resume planning, cold managed `embody`, and successful `register-session` /
`bind-session` entry ensure the native checkout is in Copilot's `config.json`
`trustedFolders`. Cold embodiment establishes trust after launch admission and
the final live-owner checks, before starting Copilot; an unreadable or malformed
trust configuration refuses launch rather than starting an unattended trust prompt.
Cold embodiment currently supports only the active Copilot home (`$COPILOT_HOME`
when absolute, otherwise `~/.copilot`), matching finalization and reap cleanup.
A launch overlay, account-home override, or relative `COPILOT_HOME` that resolves
to a different home refuses launch before trust-file mutation until per-launch
cleanup is supported. Relative launch homes resolve against the admitted checkout.
The active home is passed explicitly to the mux, so a retained mux server cannot
select a different configuration; the parent environment is unchanged.
An already-live embodiment does not change folder trust. Resume
planning does this before local guidance rendering even with
`--defer-projections`; bare resume trusts the recorded checkout, not HOME.
Restore establishes required trust before reclaiming an existing owner;
projection preparation remains separate from that destructive boundary.
On Windows, Restore resolves the live owner from the worktree's registered
sessions, not from its latest resumable conversation or the process cwd.
It preserves the selected PID/birth identity through reclaim, waits for native
process exit, then checks current bindings again before ordinary Resume.
An owner that exited before Restore may resume normally only after the same
clear-state check. Unknown retirement, a concurrent owner or failed observation
refuses Resume; a termination request alone never clears live lock evidence.
For a tracked worktree, Reclaim also waits up to 35 seconds for the existing
resident producer to publish a current, non-stale row observed after that
ownership check, with no bound process or mux. It does not recompute the roster
in the reader. Its `publication` result retains that generation/revision.
Timeout reports native retirement separately as `native_state_clear` with
roster confirmation pending; it does not report `state_clear` or allow Restore
to continue to Resume. This is a bounded clear-state observation, not the
general mutation/publication receipt contract tracked separately.
Legacy labels must also resolve to a local record on the actual native
platform; a coincidentally existing path is not authority. Declared aliases
and record-scoped legacy WSL mappings remain supported.
Read-only inspection, dry runs and rejected ownership/lifecycle admission do
not grant trust. Folder trust neither clones tool permissions nor approves
extensions; those remain separate creation-time operations.

The update is idempotent and shares the user-wide configuration sidecar lock
with existing trust mutations. A missing configuration is initialized. Checkout
existence is checked again after acquiring the lock so a waiting
ensure cannot restore trust after confirmed removal. Existing
trust entries, unrelated settings and the managed leading comment header
survive. Malformed settings, a failed write or lock contention are explicit
entry errors, not “already trusted.” Session registration may already be
recorded when a trust error is reported; after fixing the cause, repeat the
same entry command rather than creating a replacement session.

Finalization preserves trust and checkout-specific permissions when it retains
the directory, including an unsuccessful removal attempt. The existing cleanup
flow removes them only after the checkout is actually absent. This does not
enable automatic cleanup or change its eligibility and custody gates.

### Paired knowledge is an owned obligation

A harness paired with a knowledge **worktree** holds a durable `worktree` claim
on that exact sibling. Pair creation journals it with the reciprocal link.
Finalization reconciles missing or stale legacy claims before checking the
ordinary obligation gate, reopening a falsely finalized harness when needed.
An anchor-kind pair does not allocate a sibling worktree claim.

The claim remains active until the reciprocal knowledge worktree is explicitly
finalized. A clean or unused checkout, published commits, a stopped session,
or an absent checkout does not substitute for that conclusion. Settle, release,
remove, sweep, overwrite, handoff, and `finalize --abandon` cannot clear an
unfinished pair's responsibility; missing, foreign, or unreadable sibling
records preserve the claim.

Land the knowledge changes through that repository's configured publication
flow, finalize the knowledge sibling, then finalize the harness. The sibling's
successful finalization settles the parent claim bottom-up. Even an unused
sibling requires that explicit conclusion; no cascade infers it complete.
Both records remain subject to the BOTH-finalized removal gate. Finalize
retains paired checkouts even after both records are finalized. Physical removal
requires the explicit joint operation below, not two independent cleanup calls.

The final sibling probe and physical removal share a bounded sibling-record
lock through the terminal save. Contention refuses cleanup rather than trusting
a stale finalized state. Both pairing directions require reciprocal identity;
a foreign finalized record is not permission to delete. Legacy pairs without
a claim cannot erase their links or become terminal to bypass this check.
Dispatch cleanup likewise waits for explicit sibling finalization, retaining
its exact reciprocal creator link and interrupted-unlink receipt checks.
It releases only the exact settled paired claim under both lifecycle locks;
unrelated held resources still block conclusion. Reconciliation of a newly
settled legacy claim uses the same finalized-proof fence. A refused paired
tombstone write preserves its ledger instead of falling back to deletion.
Repeated sibling finalization leaves an already released parent pair claim
released. Pair-only reconciliation can repair completed managed owners without
admitting unrelated allocations or overwriting handoff/producer custody.
The first paired save fences and validates a proposed settled claim even
before the harness's pairing metadata has been committed.
Retargeting a settled pair verifies and fences both the old sibling's discharge
and the replacement sibling's finalized state through that same save.
If a sibling reopens during a repeated finalize, failed rollback of the old
finalized state restores an active harness and an active paired obligation.
The checkout and reopened work remain intact, and reconciliation can retry.

### Recover an existing harness's missing companion

Use the selected runtime's native operation; it does not consume, recreate or
reset a New prompt, launch another agent, or stop the existing harness:

```text
agent-worktrees knowledge repair-pair --worktree-id <harness-id> --json
agent-worktrees knowledge repair-pair --worktree-id <harness-id> --apply --creation-nonce <inspected-nonce> --json
```

The first call inspects and returns the harness incarnation (`creation_nonce`).
The second requires that exact incarnation and revalidates the allocation, binding and
receiving namespaces under native launch, lifecycle and record locks. It uses
normal paired allocation, permission preparation, reciprocal claims and plugin
composition. An unpaired harness with no retained companion can obtain its
original aligned allocation. A retained, clean, inactive companion can be
reassociated after interrupted harness publication. A lost directory with an
exact retained companion record and branch is rebuilt from that branch, not
from the current default branch. The operation retains the companion's record,
creation nonce, claims and committed content. Repetition reuses that allocation.

When both the companion record and checkout registration are absent, inspection
can identify an unoccupied retained companion branch. Apply requires both the
harness incarnation and `--adopt-retained-head <inspected-retained-head>`.
This explicit adoption creates a new companion record around the original Git
branch. It preserves committed work and does not reset or replace a branch,
checkout or registration. A changed branch head or retained parent pair/claim
evidence refuses adoption. Adoption cannot recover missing record or session
history; use retained-record recovery when that history exists.
Existing dehydration catalogs and branch reservations remain with the native
hydration recovery owner. Pair repair refuses them instead of replacing their
retained agency or claims with a new record.
Local checkout publication requires Git's `--no-lazy-fetch` support and checks
that capability before allocation. Missing promised objects refuse rather than
fetch while tracking-record locks are held. Prepare the required source objects
outside recovery's publication locks, then inspect and retry; no empty
replacement or automatic data discard is authorized.

Missing records with retained pair/data evidence, missing retained branches,
dirty or live companions, unknown execution, foreign ownership, changed
binding and conflicting pair identities refuse rather than overwrite data or
create a fresh empty replacement. Lost uncommitted bytes cannot be reconstructed
from Git. Interrupted allocation or composition is reported as an error with
retained effects; inspect and repeat the same operation. An interrupted joint
cleanup must finish before restoration can reuse that pair.

### Remove a pair in one admitted cleanup pass

After both members have been explicitly finalized and the harness has stopped:

Independent companion dehydration is also refused. Reversible storage removal
must not remove the knowledge checkout that a retained harness can still use.

```text
agent-worktrees cleanup --worktree-id <harness-id> --paired --json
```

Select the harness, not the companion. This composes both canonical cleanup
admissions under both projects' finalization locks and both launch admissions.
Each member retains its native lifecycle and record fence through removal.
Both content/claim/follow-up checks must pass. Strict mux, registered session
lock and process-use checks run for both members at each physical boundary.
Live, foreign or unavailable execution evidence vetoes removal, even when both
records say finalized. `--force` is not accepted. The explicit-unused and
conversation retention choices remain separate options.

Ordinary per-item cleanup, bulk cleanup, managed sweeps and finalize do not
remove paired checkouts independently. Orphan GC conservatively retains `-k`
directories whose companion ownership is no longer provable.

Deletion is not filesystem-wide atomic. Before the first removal, the owner
retains an exact pair/incarnation journal beside the harness record. A failed
checkout or branch removal retains both records and that journal. Retry the
same joint command; it rechecks both members and completes the remaining work.
The native receiving authority recognizes that operation's exact reciprocal
child after its own parent checkout is removed. This command-local authority
requires the retained operation receipt and both identity fences; an absent
parent without that receipt does not authorize companion removal. The same
refusal applies to an already-missing companion, including its retained branch.
The receipt binds both original locations to their receiving Git families, so
an allocation-root change does not erase the authority of this operation's
already-removed member. A changed Git family or allocation incarnation remains
a hold.
Successful joint cleanup retains both history-bearing terminal records rather
than hard-deleting their session and claim history. It atomically marks the
journal completed. Record history is flushed before physical removal and before durable completion.
A failed history barrier retains the operation evidence for retry. `removed`
reports that both checkout directories are absent; `ok` requires completed
record retirement and durable completion publication.
Routine session sweeps skip those completed histories; repeating the command
reports the pair already retired without deleting a
later branch. Changed identities or new obligations remain holds. This protects supported
managed lifecycle operations, not arbitrary manual operating-system deletion.

These are additive CLI operations. Discover support with the selected
executable's `knowledge repair-pair --help` and `cleanup --help`. Older runtimes
reject the new syntax; do not substitute creation-tail repair or independent
companion deletion. Deploy the provider before adopting these calls. Rollback
does not authorize an older cleanup implementation to discharge an unfinished
joint-removal journal.

### Finished-session cleanup cadence

The automatic startup/exit sweep excludes archived records and finalized
tombstones whose `reaped_at` is set and whose checkout is absent. Retained
history does not repeat session scanning, ownership/configuration checks,
branch deletion, permission cleanup or tombstone publication on every exit.
A reaped pair is selected again when its exact reciprocal sibling is also
finalized and reaped, allowing the existing BOTH-retirement path to finish.
Missing, unreadable or nonreciprocal siblings leave the tombstone intact.

This is a selection optimization, not cached cleanup authorization. Reopened
records and recreated checkouts remain candidates for inspection, and every
selected candidate still receives fresh liveness, identity, responsibility
and pair checks under the existing cleanup locks. Explicit cleanup retains
its existing behavior, including retries for residual branch cleanup.

### Session worktree names

Seeded and unseeded session creation use the same timestamp and four-character
hexadecimal suffix. The platform is appended only when the logical machine name
does not already end in that environment (`example-wsl`, not
`example-wsl-wsl`). Windows accepts either `-win` or `-windows` as the existing
environment suffix.
Platform labels are matched case-insensitively without rewriting the logical
machine name.

Remote prompt admission keeps its request and seed identities in a durable
receipt, separate from the generated worktree name. Replaying the same request
recovers that receipt's original allocation. Short-allocation receipts must
agree with their recorded worktree ID, timestamp and suffix; inconsistent
receipts are refused without rewriting the worktree record or staged prompt.
Completed receipts with a complete allocation also prove the original record,
creation nonce, owner/pair evidence, checkout and receiving project namespace
before applying naming compatibility. New admissions retain the observed
execution origin, so a later optional machine-map customization does not
invalidate an otherwise identical completed replay. Older receipts are not
backfilled: an original OS-derived identity can be independently reconstructed,
but an unprovable former custom owner still requires ordinary ownership checks.
The same-request replay and status read preserve the original record and seed;
they do not grant mutation or seed-replacement authority. Fresh/unstarted
allocations, first completion, Resume and actual seed writes keep their ordinary
execution-authority checks. Consumed or superseded intent cannot be restored by
replaying its admission.
Existing worktrees and historical
UUID-suffixed admissions retain their exact names, including during creation
repair and paired-knowledge recovery.
When a caller's record is absent, delegate host inference accepts both complete
allocation formats, not partial machine/environment prefixes. Matches for
different host identities remain unresolved rather than authorizing finalization
from an ambiguous host.

### Advisory creation diagnostics

Nonessential claim/branch notices and allocation/Git-creation progress do not
reject a persisted owner claim or replace an actual allocation failure when
stderr raises `OSError`. The existing activity log receives a sanitized
`creation_diagnostic` event with its scope, error type and available numeric
errno/winerror. Logging remains best-effort with its existing failure counter;
it does not guarantee caller delivery. Required JSON output, real storage/Git
failures and progress outside these creation scopes retain their normal
semantics. This does not resume or reset an already-pending creation request.

### Replay-safe programmatic creation

`create --creation-key <opaque-key> --json` binds one logical request to its
allocation facts and generated worktree identity. It creates space only:
the keyed result contains `worktree` plus versioned `creation` metadata,
not an executable session launch plan. Existing unkeyed creation is unchanged.
The key is not a worktree ID. Callers choose a different logical revision
only for a deliberate replacement, never for a transport retry or dispatch
attempt.

The per-project, installation-qualified owner journal records intent before
allocation effects and completion before returning. An exact completed replay
returns the original result after checking the owner record, path, branch, and
creation nonce. Changed allocation facts conflict; removed or retired results
refuse rather than allocating again. Concurrent or interrupted creation returns
an explicit pending/recovery error (exit 3), including the reserved identity
when known. It never treats a missing response as permission to repeat create.
Pending effects require reconciliation; no automatic replacement is authorized
by an absent local receipt. Callers may discover support via
`create --capabilities` and pass `--reconcile-pending` alongside a non-empty
`--creation-key` and the exact original local options (rejected for remote
`--machine` destinations before effects) to inspect and promote an interrupted
creation once its per-key creator lease is clear (for lease-participating
intents) and its original tracking record, checkout directory, retained
creation nonce, required companion pairing, and requested `--seed` staging are
verified durable; live creators, legacy unleased rows, missing records/checkouts,
or incomplete pairing/seeding remain explicitly `pending` (exit 3), mismatched
identities or replaced records report `conflict` (exit 1), and verified
retired/finalized records transition to `terminal` (exit 1) while preserving the
original worktree identity in the journal receipt.
Profile, readiness, pairing and codename validation (including the under-lock
recheck) precede reservation of the allocation identity. Source/root preparation
may already have occurred, but no checkout, tracking record or reciprocal child
claim exists yet. A positively refused validation before that workspace-effects
boundary preserves the bound facts and permits same-key retry after repair.
Once an identity is reserved, even a later failed call stays pending and cannot
reset the key or authorize another allocation.

## Worktree states

The tracker stores a lifecycle `status` in YAML. Git and session observations
produce a separate classification; the picker also derives closure labels.
For example, `active` in a new **record** means the allocation exists, not
that a live session was observed. In the following table the rows describe
the displayed observations unless marked **record**:

| Tracking state | Bar block | Meaning |
|----------------|-----------|---------|
| `active` | — | Live Copilot session detected |
| `dirty` | `DIRTY` (red) | Uncommitted changes in the working tree |
| `wip` | `WIP` (amber) | Clean; ahead with commits not yet on upstream |
| `unused` | `UNUSED` (grey) | Clean; no commits **and** no conversation since the fork point |
| `convo` | `CONVO` (teal) | Clean; no commits, but the session held conversation turns (`💬N`) |
| `pushed` (record) | — | Changes pushed to the default branch, awaiting finalization |
| `completed` | `FINAL` (green) or `MERGED` (orange) | All content landed on the default branch -- see below for which label shows |
| `finalized` (record) | — | Logical finalization recorded; the directory may still exist |
| `gone` | — | Worktree directory missing |
| `orphan` | `ORPHAN` (magenta) | No merge base with upstream |
| `unknown` | `UNKNOWN` | Git observation unavailable; not evidence of landed content |

`unused` vs `convo` is why cleanup never auto-purges a commit-less worktree: it
may hold planning or conversation. See
[cli-reference.md § status-segment](cli-reference.md) for the bar detail.

Git classification observes the current branch, dirtiness and local refs on
each pass. After patch-equivalence checks, its content fallback reads a raw
branch diff and batches exact upstream tree-entry lookups instead of launching
two blob lookups per changed path. It considers only paths changed by the branch since its merge
base; unrelated upstream changes do not make the branch WIP. Full blob/gitlink
object IDs, not file modes, determine content equality. Rename detection and
submodule hiding are disabled for this fallback so an outstanding old-path
deletion or gitlink change cannot disappear from the evidence. Literal
NUL-delimited paths support whitespace and Unicode without Git's display
quoting. Literal, nonrecursive `ls-tree` requests are split under a conservative
24-K argument budget, with ancestors and descendants in separate batches:
they never enumerate unrelated upstream files. Oversized individual path
arguments, failed commands and malformed tree evidence report `UNKNOWN`, never a clean
or completed state. This is per-pass batching, not a persistent fact cache or
a change to daemon authority, fetch freshness, or session/tracking refinements.

On Windows, the first branch query, default-branch resolution and subsequent classification
commands share one monotonic Git-observation deadline (15 seconds by default),
including a five-second cleanup reservation rather than another allowance
after timeout. Rendered and JSON `status-segment` use the same rule; optional
remote-default lookup also retains its ten-second cap. A supplied shorter
deadline dominates and is never restarted by a helper. At most five seconds
remaining means no new Git child is started. This is not a whole-render,
whole-roster, startup or real-time OS scheduling guarantee.

Unavailable/timed-out observation yields `UNKNOWN`, not clean, detached,
ORPHAN or fresh cleanup evidence. Confirmed live activity remains `ACTIVE`
with unavailable branch metadata; missing checkouts remain `GONE`. A fetch
counts as requested evidence only after an actual attempt. The observation
runner requires its own independently owned Windows Job; unavailable
capability is refused before spawn. Cleanup failure
is an explicit error, not a successful observation. Full capability/access
checks precede launch; failed cleanup retains native custody for the owner
to settle, and does not permit default-branch fallback or another Git probe.
The existing monitor segment-cache instance owns retained cleanup across its
callbacks; the standalone updater retains its frame and native lease.
Pending scopes preserve last-good bytes/ages or return unconfirmed UNKNOWN
without direct fallback. Invalidation, shutdown grace and thread join cannot
discard custody; independent known scopes continue. Settlement is a
nonblocking native step, not a renewed observation deadline.

Ordinary POSIX initial/default/classification behavior remains unchanged,
including its existing limitations; POSIX total-deadline work remains open.
Explicit bounded Windows APIs refuse POSIX before launch. No unreaped-group
or per-probe global-census substitute is introduced. General Git calls and
foreground push timeout/binary-input/inherited-group behavior are unchanged.
Monitor admission-lock separation and passive fsmonitor restart prevention
remain separately gated work; this local deadline does not establish them.

#### `FINAL` vs `MERGED` -- the closure descriptor split

A `completed` worktree (its content is fully on the default branch) does not
always render as `FINAL`. The canonical closure descriptor
(`prune.assemble_closure_descriptor`, worktree-finality-and-obligations Phase
5) splits it into two distinct labels, shared by the status bar, `list --json
--classify`'s additive `closure` field, and the Picker/Worktree Manager table:

- **`FINAL`** (green) -- a `completed` worktree that is genuinely, currently
  *proven* safe to clean: the evidence came from a **refreshed** (fetched)
  classification, it has **zero held claims**, **zero open follow-ups**, and
  no other blocker (e.g. `rec.status == "finalizing"`).
- **`MERGED`** (orange) -- `completed`, but not (yet) provably settled. Any of
  the following forces `MERGED` instead of `FINAL`: no tracking record at all
  (there is no evidence to prove `FINAL` with), a fetch-free/cached poll (the
  default `status-interval` tick never fetches), a requested `--fetch` that
  itself failed, one or more held claims, or one or more open follow-ups. A
  `MERGED` block may carry a compact `C<N>`/`F<N>` marker suffix for held
  claims / open follow-ups, plus an `XM<N>` marker (see below) when some of
  those held claims are purely cross-machine.

Successful explicit `finalize` is also a durable **display** assertion. The
descriptor's additive `display` projection reports `FINAL` while the record
remains finalized and its recorded HEAD/branch identity still matches, without
requiring every normal poll to fetch again. Legacy records without a checkout
stamp remain conservative until explicitly finalized again. An
attached concluding shell does not erase that assertion; liveness remains
visible independently and continues to prevent removal. New downstream
claims or follow-ups reopen responsibility through their owning writers;
observed dirtiness, checkout drift, open PRs, and pending handoffs suppress
the finalized display.

Finalize is a one-way **latch** at the stamped HEAD. Continued conversation,
tool calls, or a session resuming/re-registering on a finalized worktree do
not reopen it: registration records an `at-rest` session claim, and session
claims never reopen a finalized owner. Only uncommitted/untracked changes,
commits beyond the stamped finalized HEAD (still ahead of the base), a new
downstream claim, or a follow-up do.

Session self-claims are **activity leases** that need no explicit release.
The lease is renewed by the session's own Copilot session-state activity
(`events.jsonl`/`workspace.yaml` mtimes, written on every prompt and tool
call; no extra hook writes). An `active` session claim expires after 2 hours
of inactivity (`AGENT_WORKTREES_SESSION_LEASE_TTL_S`); an `at-rest` claim on a
finalized worktree after 30 minutes (`AGENT_WORKTREES_SESSION_LEASE_GRACE_S`).
An expired lease makes the claim gone for sweeps and stops an idle open pane
from keeping a finalized worktree ACTIVE. Missing activity data (for example a
cross-machine session) stays unknown and is spared.

This does not change destructive authorization: the existing `closure.final`
and `action` fields still require fresh evidence. A cached descriptor can
therefore display `FINAL` while its cleanup action remains blocked, including
when a paired sibling is not yet removable. Older consumers that do not
understand `display` retain the conservative legacy label.

##### Decomposed sub-state facts (Phase 9)

Internally, `prune.assemble_closure_descriptor` (schema `version: 2`)
decomposes the descriptor into five named, independently freshness-tracked
`facts` rather than one all-or-nothing `evidence_mode`/`evidence_complete`
pair: `checkpoint_activity`, `upstream_containment`, `local_dirtiness`,
`open_claims`, and `pending_handoff`. Each carries its own `confirmed` flag.
`checkpoint_activity`, `local_dirtiness`, and `pending_handoff` are always
locally computed (`pending_handoff` reads `rec.pending_handoffs` --
agent-worktrees' own already-tracked opened-but-unlinked session
handoffs), so always `confirmed` and purely informational (never gate
`FINAL`); `upstream_containment` and `open_claims` require fresh evidence
(a fetch, a provider PR lookup) to be `confirmed`, and `FINAL` requires
BOTH to be independently confirmed. This is additive plumbing: the
`FINAL`/`MERGED` label rules above are unchanged; the Picker does not yet
render each fact's own freshness marker (still a separate, unstarted
slice) the way `list --json` and this status segment already do (see
below).

##### Per-fact freshness markers (Phase 9)

`compact` additionally carries an `U*`/`OC*` marker whenever
`upstream_containment`/`open_claims` (respectively) is unconfirmed --
independent of each other and of the `C<N>`/`F<N>` held-claim/follow-up
markers above, and independent of the base label (a `DIRTY`/`WIP`/etc.
worktree can carry either marker too, not just `MERGED`). This is the
general marker convention the Plan calls for: an unconfirmed fact is marked
**in place**, never spawning a separate whole state. `FINAL` never carries
either marker (both facts are confirmed by construction whenever `final` is
true). The mux/PSMux status segment (below) renders `compact` directly, so
it picks up both markers automatically; the Picker does not yet consume
`compact` (still a separate, unstarted slice -- see the 2026-09-15 Journal
entry on Picker label parity).

The resident status monitor keeps the per-repo fetch-freshness ledger warm
only for repos that still have an **active** worktree on this machine, and
fetches each such repo at most once per 300s. The ledger's freshness window
is 360s; after its cooldown the sweep re-checks the ledger whenever its
bounded record scan next visits one of the repo's active records, and
fetches once the ledger has lapsed. An active repo is therefore unconfirmed
only until that revisit: one tick while the catalog fits the per-tick record
budget, or one full catalog pass when it does not. A repo whose worktrees
are all finalized, archived or completed is no longer fetched in the
background, so its records can carry `U*` until an on-demand caller --
`status`, the status bar, `sync`, `finalize`, or a PR command -- fetches it
again. This only withholds confirmation; it never upgrades a label.

##### Cross-machine held claims (worktree-claims-transitive-finalization, Phase 4)

An outbound `worktree`-kind claim whose ref names a **different** machine
targets a worktree hosted remotely -- it isn't a LOCAL blocker, since this
worktree holds the claim but the claimed resource lives elsewhere. This
proves only that the target is remote, nothing about its state: a
cross-machine claim may target a genuinely busy remote worktree, not an
idle/settled one, and nothing today actually sweeps/settles this kind of
claim either way (`sweep.py`'s `gone_of`/`safe_of` both spare an
unjudgeable cross-machine ref, and `worktree` isn't in
`sweep._LEASEABLE_KINDS`). This bucket names WHERE the target lives, not
that the claim needs no further look or clears itself. When **every** held
claim on a worktree is one of these, `cleanup_disposition` reports the
`held-claims-cross-machine` bucket instead of the generic `held-claims` --
same safety posture (still not cleanable, still `blocked`), but a distinct
reason ("claim(s) on a worktree hosted remotely") so an operator isn't left
thinking an otherwise-clean worktree is blocked on something local. A
single same-machine or non-`worktree`-kind claim in the mix keeps the
generic bucket -- never collapsed into the cross-machine reading when
something might genuinely need local attention. The sub-count rides the
`open_claims` fact as `cross_machine_held` and renders its own `XM<N>`
`compact` marker (alongside the ordinary `C<N>`) -- both additive: the
wire-safe `held-claims` blocker code and `DESCRIPTOR_VERSION` are
unchanged, so an older consumer degrades
gracefully to the generic reading.

### The status core — an orthogonal disposition layer

The tracking state above is **git-derived** (what the tree/branch look like). Over
it rides a second, independent layer — the **status core** — that answers *"does
this worktree still need a human?"* even when git says it's clean. It has two
parts:

- **Asserted disposition** (written by the agent/operator via
  `agent-worktrees status`): a **`follow_up`** flag plus a one-line **`summary`**.
  This is the durable "I'm done" / "there's more to do" signal. `--follow-up`
  raises it, `--resolved` clears it, `--summary "…"` sets the line
  (`agent-dispatch focus "…"` writes the same field).
- **Live pulse** (derived, never asserted): `live_intent` / `live_pulse` /
  `live_rest` — a dim, self-refreshing line from the session's intent/rest
  stream (or a bounded event-tail fallback for coarse busy/idle). It is
  presentation only and **never** sets `follow_up`.

An optional **active-effort focus** is identity on the same worktree record, not
a third status register. `effort-focus bind` stores one contained,
repository-relative effort README plus its declared participant/slice. While
that effort remains open, reads derive `follow_up=true` and an effort summary
through the existing status core; `status --resolved` refuses to bypass any
binding. `effort-focus release --completed` verifies `Status: Done` and resolved
Plan/Validation Plan checkboxes at the active or standard dated archive path,
while `--transfer "<tracked objective>"` records an explicit transfer. Missing
or stale pointers are never presented as active.
Bind writes `follow_up=true` and an effort summary; release clears that flag and
replaces the summary. Re-assert any follow-up unrelated to the effort after
release.

The crucial rule: **`follow_up` is orthogonal to state, and it gates cleanup.** A
worktree can have a `finalized` record or landed content yet still
carry `follow_up=true` — its cleanup bucket is then downgraded from the auto-prune
**`clean`** verdict to the review-class **`follow-up`** bucket, so cleanup/gc leave
it alone. Two common cases:

- **Genuinely more to do** — the flag is correct; resume and land it (or file an
  issue and clear the flag).
- **Stale flag** — the work is actually done but the agent finalized *without*
  running `status --resolved`. The worktree looks done but won't reap. The fix is
  a "landing pass": confirm nothing remains, then clear the flag.

For an effort-bound worktree, use `effort-focus release` rather than treating
the derived flag as stale.

**Full asserted titles.** `status --title`, `push-changes --title-only` and
the legacy `mark-complete` title paths retain the full normalized assertion in
the existing `title` field and its new disposition-history entry. Normalization
removes illegal controls, collapses tabs/newlines and strips outer whitespace;
allowed Unicode is retained. The bound is 512 normalized characters.
An oversized assertion returns an explicit error before changing the record,
history or other requested disposition fields, rather than silently truncating.
An empty normalized assertion clears the title and its asserted marker.
Non-title writes preserve the existing value without revalidating it.
Title serialization explicitly quotes strings, so numeric assertions remain
strings and Unicode line separators round-trip through YAML. New history
escapes Unicode in its JSON line for legacy-reader compatibility; current
history readers use LF delimiters and also preserve older literal Unicode.

Ordinary record/list/status/history JSON carries the full value. Compact
consumers shorten at display time: the status bar keeps its own 48-character
projection and the Picker fits the available row width without changing the
record. Existing records/history are not migrated or reconstructed; text lost
through an older short writer remains unavailable. Publication-title
normalization is a separate, unchanged contract.

The status mutation's running receiver advertises
`status_disposition_write` version 3 for the explicit
`retain_full_title: true` request semantic. A qualified title caller requires
that support; non-title writes also require version 3 because they reserialize
the existing title. Requests
without the selector retain the legacy 30-character projection, including
empty-title clearing, so old callers are not claimed to provide full retention.
The existing per-verb discovery selects the running generation, not a package
version. An incompatible receiver is never sent the new request: only the
existing logged, same-code, locked pre-send fallback is allowed. A sent request
with an unknown outcome is not replayed. Both request forms remain supported
through the prior/current-generation upgrade and rollback window; no form,
daemon or runtime is retired by this change.

**Title sigils.** The picker prefixes scannable glyphs onto a worktree's title,
independent of the state column:

| Sigil | Meaning |
|-------|---------|
| `✚` | `follow_up` flag set (needs attention / not auto-prunable) |
| `⏳` | live session parked **awaiting the operator** ("this needs me") |
| `⚠` | bound-but-un-muxed Copilot (a **bare orphan** session) |
| `⚭` | one half of a carved **pair** (harness/knowledge) |
| `[system]` / `[delegate]` / `[acp]` | origin/interface tag (see [picker.md](picker.md)) |

## 1. Create

| Way | Command | Use when |
|-----|---------|----------|
| Interactive | `my-project` (bare binstub) or `agent-worktrees resolve` | A human at a terminal picks/creates a worktree and launches a session (the **Picker**). |
| Muxed launch | `agent-worktrees resolve --new` | Create **and** launch a multiplexed interactive session (refused without a TTY). |
| Programmatic | `agent-worktrees create [--json]` | An agent or daemon needs a worktree path with **no launch and no mux** — prints id + directory. |

A fresh worktree branches from the up-to-date default branch into a
`<anchor>.worktrees/<id>` sibling folder. Until it has commits or a live
session it lists as `unused`.

For an interactive muxed launch, worktree creation and session creation are
separate recoverable steps. The launcher retries mux creation three times and,
after interactive exhaustion, offers another retry. If launch is cancelled or
still fails, the worktree remains registered and the error names both its path
and the command for reopening that same worktree; recovery does not create a
replacement worktree.

## 2. Active — work and commit

Commit freely on the worktree branch; commits are cheap and isolated, and the
branch is never shared until you land it. Idle worktrees are kept aligned with
the default branch **fast-forward only** (never rebased or discarded) — a clean,
strictly-behind worktree auto-fast-forwards on resume (`--no-fast-forward` or
`auto_fast_forward: false` to disable). A worktree that is ahead or diverged is
left untouched.

## 3. Landing the change

There are two landing paths. Which one applies is a **repo config choice**
(`pr.enabled` / `pr.required`), not a per-session decision. Check it first:

```bash
agent-worktrees get pr-profile     # direct | pr-human-merge | pr-agent-merge
agent-worktrees get pr-required    # "true" ⇒ direct-to-default-branch is blocked
```

### 3a. Direct-push (no PR) — two-phase sign-off

```bash
agent-worktrees push-changes --title "concise description"   # squash → rebase → push to default branch
agent-worktrees finalize                                      # validate content is upstream, then prune when idle
```

`push-changes` squashes the worktree's commits, rebases onto the current default
branch, and pushes. `finalize` verifies the content actually landed before
removing the worktree/branch — and defers the prune while a session is still
live. Never hand-run `git merge`/`push`/`worktree remove`.

A direct-push repository can still track a PR that was opened out of band
(`set-pr`). `finalize` refuses while that PR is open or its state is
unverified. When the PR URL is a hosted Azure DevOps URL that names the
repository's own `origin` remote, `finalize` reads the PR from Azure DevOps
without inferring or writing any `pr.*` setting, and accepts the answer only
if it names the same project and repository. A completed PR then settles its
claim, so a retried `finalize` can proceed.

### Pausing a worktree instead of finalizing (a runbook, not a subcommand)

`closeout-plan` recommends only the read-only `claims sweep --json` preview
for blockers needing a project-wide sweep. Those steps are manual: the plan
for one worktree does not authorize applying a sweep to unrelated owners.

`finalize` is all-or-nothing on its resource-obligation-settlement gate: any
unsettled outbound legacy claim either blocks it outright, or `--abandon
--handoff-to <recipient>` re-homes the *entire* unsettled set elsewhere.
Disposable-owned producer claims are stricter: verified close or an explicitly
accepted bound-claim handoff is required, and abandon, sweep, disconnect, generic
release and gate-mode overrides cannot discharge them. Pending/allocating/unknown producer
claims always block. See [the producer ABI](resource-producer.md).
Neither fits "sync and tidy everything that's actually done, but leave this
one claim open on purpose" — e.g. a deliberate pending `context-handoff` task
meant to resume in this exact worktree, or any other genuinely-still-open
piece of work. There is no dedicated `pause` subcommand for this — compose
the existing primitives instead:

```bash
agent-worktrees git sync                       # pull the branch forward onto the latest default branch
agent-worktrees claims sweep --apply            # auto-settle whatever the never-wedge sweep can PROVE is resolved
agent-worktrees claims                          # see what's still genuinely open
# settle/release anything you've independently confirmed is safe:
agent-worktrees claims settle <ref> [--released]
# mark the worktree as intentionally idle, with a note on what's left:
agent-worktrees status --paused --summary "<why it's paused / what's still open>"
```

1. **Sync first.** `git sync` rebases the branch forward (never force-pushes,
   never prunes) so the worktree builds on the latest default branch before
   you report anything.
2. **Auto-settle only what's provably safe.** `claims sweep --apply` is the
   repo's own never-wedge reclaim sweep — it flips a claim to `released`
   (a provably-merged hand-back) or `abandoned` (every other case where its
   holder is provably gone *and* its resource is provably safe, e.g. an
   off-box CodeSpace). It never guesses. Settle anything else you've
   independently verified via `claims settle <ref>` / `claims release <ref>`.
3. **Report what remains — don't force it.** `claims` (no args) prints the
   full outbound ledger. Whatever is left open after the sweep is exactly
   what the operator needs to see; do not release, abandon, or force a
   disposition on a claim you can't prove is already safe.
4. **Mark the worktree `--paused`.** This never affects `finalize`'s
   obligation gate or `cleanup`'s prune eligibility, but it lets a human (or
   Picker) immediately see "this worktree has work left open on purpose, not
   abandoned" -- a scannable glyph in the Picker title and the
   `status`/`list` JSON payload (the plain-table view is unmarked, same as
   any other JSON-only field), and it does stamp `status_note_at` like any
   other disposition write. Pair it with `--summary` naming what's still
   open and why. Clear it later with `agent-worktrees status --unpaused`
   once the worktree is active again (or genuinely done — run `finalize`
   instead).

Settling a specific claim, then re-running `finalize`, is how a paused
worktree eventually becomes finalizable — `pause` itself never settles
anything `claims sweep` couldn't already prove safe.

### 3b. PR mode — the `pr-*` command family

When the repo is PR-gated, sign-off becomes **create-pr → review → merge →
reconcile**, and `push-changes` targets the *feature* branch, never the default
branch. Three profiles decide which verbs apply:

- **`pr-human-merge`** — PR-gated, a human approves + merges. Use `create-pr`,
  `pr-watch`, `pr-status`, `pr-complete`. `pr-merge` **does not apply** (no
  consent label bound).
- **`pr-agent-merge`** — an auto-merge consent label/native auto-complete marker
  is bound: after approval the author runs `pr-merge` to signal consent and the
  review gate merges. The full family applies.
- **`pr-self-merge`** — the submitter is authorized to merge directly after
  provider-required checks/reviews. On GitHub this never means self-approval. Bare
  `pr-merge` refuses; use `pr-merge <pr> --now`, which prefers native
  CI-gated auto-merge when the provider supports it and otherwise performs the
  configured merge.

The base config has a pure, offline **configured profile** (`get pr-profile`).
Networked actor-specific verbs resolve an **effective actor profile** from that
base + live provider permission + a matching GitHub `pr.roles` override.
`pr-status` prints the effective `flow:` and its configured source;
`pr-status --no-live` remains configured-only. `pr-merge` uses the same
resolver before deciding whether `--now` applies, and `pr-watch wait` uses the
same effective review posture. Believe those live surfaces; never hand-merge
past a verb that says it doesn't apply.

| Verb | Role in the loop |
|------|------------------|
| `create-pr [--title][--body/--body-file][--draft][--new]` | Squash + publish the PR head branch and open the PR. `--draft` opens it not-ready-for-review. |
| `pr-ready` | Move a draft PR **out of draft** (request review). |
| `set-pr --url URL --number N` | Record PR metadata when a sub-agent/provider opened the PR out of band. |
| `pr-status` | Tracked PR metadata + live verdict / conflict / merge state; flags pull-forward when merged. |
| `pr-watch wait <repo> <pr>` | Block until the PR moves (approved / changes_requested / conflict / mergeable / merged / closed) and wake the caller with a race-proof cursor. |
| `pr-merge <repo> <pr>` | Signal **merge consent** on an approved PR (applies the bound `automerge_label`); the gate merges when satisfied. |
| `pr-complete` | Reconcile the worktree after its PR merged — fast-forward past the squash-merge (or rebase), dropping the local commits the squash already absorbed. |

**Merge consent is a deliberate, post-approval act.** Opening a PR invites
*review*; only after an approval does the author run `pr-merge` to authorize the
*merge*. "Please review" is never silently "ship it."

**An opened PR is final by default.** Land everything *before* `create-pr` — a
late push races the merge. If you need to keep iterating, open it as a
`--draft` and run `pr-ready` when it's genuinely ready for review.

A typical PR-mode loop:

```bash
agent-worktrees create-pr --title "add the thing"      # squash + open PR
agent-worktrees pr-watch wait owner/name 123 --json     # sleep until a review lands
# ...on approval...
agent-worktrees pr-merge owner/name 123                  # signal consent → gate merges
agent-worktrees pr-watch wait owner/name 123 --until merged --json
agent-worktrees pr-complete                              # reconcile the worktree forward
```

See [`references/pr-workflow.md`](../skills/worktree/references/pr-workflow.md)
for head-scheme/branch topology, provider delegation, comment-thread handling,
and the disposition modes.

`finalize --explain-landing` reports the bases checked for the live checkout
without fetching or changing refs. If a retained branch from an earlier PR
cannot be verified against those bases, the landing check can also use that
branch's own target after the provider confirms the merge. That target does
not apply to the live checkout or other branches. If a ref lock forces
`finalize` to fetch commit IDs instead of updating tracking refs, an
unfetched target cannot satisfy the check.

### Held and follow-up PRs

- **Held / draft.** A PR you're not ready to have reviewed is a **draft**
  (`create-pr --draft`); `pr-ready` releases it. A repo may also bind
  `hold_labels` (e.g. a "needs-rebase" or explicit block) that keep consent from
  applying — `pr-status` surfaces them.
- **Follow-up PRs.** A merged PR that missed a piece doesn't get reopened —
  land a **follow-up** PR. Short review cycles + a cheap second PR beat one giant
  anxiety-preserved PR.

### Serial vs parallel PRs

- **Serial (default, recommended).** From one worktree, open a PR, see it
  through, then open the next. Sequential PRs avoid tangled local branch state.
- **Parallel.** Multiple in-flight PRs are supported (`create-pr --new` forces a
  fresh head branch), but only when each PR leaves the default branch green on
  its own. Prefer independent worktrees for genuinely parallel work.

The details of both — including how a `--new` PR picks its head ref — are in
[`references/pr-workflow.md` § Multiple PRs per worktree](../skills/worktree/references/pr-workflow.md).

## 4. Finalize, prune, and resume

`finalize` marks a landed worktree **prune-eligible**; the actual removal
happens once the session is idle, or explicitly via `cleanup`:

```bash
agent-worktrees cleanup --clean                    # remove completed + gone worktrees
agent-worktrees cleanup --clean --include-unused   # also purge commit-less worktrees (asks first)
```

Cleanup never auto-purges an `unused`/`convo` worktree — a commit-less worktree
may still hold planning or conversation. For a `gone` worktree the branch is
deleted only when its content is verified on the default branch.

**Finalized is not terminal.** Until it is pruned, a finalized worktree still
appears in the picker and can be resumed to carry follow-up work — open a fresh
PR for the new change. It can also still journal a fresh outbound resource
claim (`claims add`) or take part in a claim handoff: `finalized` only stamps
"no obligations as of this validation," not "frozen." (Only the in-flight
`finalizing` RMW window and a genuinely broken `orphaned` record refuse new
claims.) If a PR-mode worktree was already torn down (the `detach`
disposition), recover it via
[`references/pr-workflow.md` § Recovering a PR after teardown](../skills/worktree/references/pr-workflow.md).
When in doubt, just `create` a fresh worktree and continue there.

Historical WSL claim-bundle actors may retain native-host labels. Local
offer/accept routing requires each complete qualified reference to resolve under
its receiving project's record, platform and namespace authority; host-label
similarity alone never authorizes a transfer. Stored bundle/claim references and
machine/platform fields are preserved while the accepted ownership changes.
Anchor actors are checked against their receiving repository's configured anchor,
not a synthetic worktree-root child. Equivalence uses the referenced project's
topology; an unregistered foreign source uses the fenced remote leg, while invalid
local authority still refuses the transfer.

## 5. What's cleanable, and what's never reaped

"Can this worktree be removed?" is **not** the same question as its tracking
state. The authoritative answer is the **maintenance disposition** — a bucket
each worktree falls into, graded SAFE / REVIEW / UNSAFE (neutral buckets carry no
chip). `list --json --classify` emits it, and the picker uses the same
disposition in its Cleanup/Sync dialogs on the Worktrees row (the old standalone
Maintenance view has been folded into those actions).

| Disposition | Buckets | Cleanup behavior |
|-------------|---------|------------------|
| **SAFE** | `clean` (landed on default branch) | Auto-prunable — `cleanup --clean` removes it. |
| **REVIEW** | `unused`, `conversation`, `follow-up`, `closed-unmerged`, `gone` | Cleanable but **confirmed first** (the flag/opt-in gate) — never silently purged. |
| **UNSAFE** | `dirty`, `wip`, `unmerged`, `orphan`, `active`, `dehydrated` | **Never** auto-pruned — it holds un-landed work, is in use, or is a [dehydrated checkout](checkout-hydration.md) whose branch and agency are stored. |
| neutral | `open-pr` (healthy, in review), `unknown` (remote too old to classify) | No chip; not offered for cleanup. |

Two things move a worktree *out* of SAFE even when git says it's clean: an
**`open-pr`** (a healthy end state — leave it), and the **`follow_up`** flag,
which downgrades `clean` → the REVIEW `follow-up` bucket (see § The status core).

### The reaping surface — which command clears what

`cleanup` is only one of several reapers; each targets a different kind of
residue, and each **spares anything in use**:

| Command | Reaps | Spares |
|---------|-------|--------|
| `cleanup --clean` | `completed`/`gone` (SAFE); `--include-unused` / `--include-conversations` opt into those REVIEW buckets | live-session worktrees, and any UNSAFE bucket |
| `gc` | tracked reap (the cleanup verdict) **+ leaked system/bridge worktrees + on-disk orphan dirs + git prune** | see the managed-reap invariant below |
| `reap-sessions` | leaked `wt-<id>` mux sessions whose worktree is finalized/gone/untracked **and** idle past grace | **attached, active, or recently-busy** sessions |
| `reap-shells` | orphaned launcher shells (pwsh/python scaffolding stranded by a force-closed terminal) | anything with a live descendant; reports-only unless `--yes` |
| `remove-system <id>` | one **system worktree** by id (the manual escape hatch) | dirty working tree, unmerged/unpushed branch content, branch drift or a detached HEAD, an unclassifiable git state, a live PR (open/creating/unpopulated), a live outbound resource claim, or (for a resource this worktree itself is, via `owner_ref`) a live/unconfirmed inbound claimant -- refused by default; an unadvertised `--force` overrides |

### System worktrees (`sys-*`, `[system]`/`[delegate]`)

Worktrees whose `kind` is **`system`** or **`bridge`** — Neuron Forge / agent-bridge
sessions, and background/scheduled agents (e.g. per-task writer worktrees) — are
**deliberately exempt from routine `cleanup`**: they're owned and torn down by
their service, and hidden behind the picker's Toggle-hidden (see
[picker.md § Worktree types & visibility](picker.md)). When a service crashes or
finalizes without tearing its worktree down, they **leak**, and because their
tracking status stays `active` (never marked complete) `gc`'s managed sweep
records them as `not-final-or-unused` and keeps them — so they can accumulate.
Clear a *provably dead* one with **`remove-system <id>`** (verify it isn't a live
session first) -- it also independently guards against discarding real content:
it refuses (by default) a worktree with uncommitted changes, unmerged/unpushed
branch content (squash-merge-aware), checkout branch drift or a detached HEAD,
an unclassifiable git state (a zombie checkout with no `.git`, an
orphaned/unrelated-history checkout, or a timed-out probe), a live PR record, a
live outbound resource claim, or -- when this worktree is itself another
worktree's outbound resource (`owner_ref`) -- a live or liveness-unconfirmed
inbound claimant (unless this resource has itself finished: `finalized` status,
or its branch content is already merged upstream), naming the blocker so the
caller can resolve it; an unadvertised `--force` exists for a caller that has
already confirmed discarding is correct. The durable fix is for the owning
service to `remove-system` on task
completion.

An unclean shutdown can leave a just-created `sys-*` tracking record as 0 bytes.
`gc` skips such an unparseable record, so `remove-system <id>` retires it: it
deletes the empty record once no checkout remains at `<worktree_root>/<id>` in
any configured repository, and otherwise names the remaining checkout to remove
first. The branch, if any, is left in place. Every record write is flushed before
its atomic replace so this truncation should not recur.

### The managed-reap invariant — what `gc` will never touch

A **system/bridge** worktree is reaped only when **all** hold: it is **FINAL or
UNUSED** (work done or never happened), has **no live process** (no live mux, no
**attached** client, no live Copilot session), carries **no `follow_up` flag**,
and has been **idle past the grace window** (≈1h, so a just-created worktree
isn't yanked out from under a daemon). Anything else is spared, with an
inspectable reason: `follow-up`, `attached`, `live-mux`, `live-session`,
`not-final-or-unused`, `activity-unknown`, or `idle-grace`. In short — **`gc`
never reaps un-landed work, a flagged follow-up, or anything in use**, which is
why running it after resolving follow-ups only removes what genuinely landed.

> **Never reap a "literally active" worktree.** A live session you did not spawn
> — an operator's **attached** terminal, or an autonomous session mid-task — is
> hands-off. The reapers already spare it (the `attached` / `live-session`
> skips); don't defeat that by hand. `cleanup` prints `⚠️ Skipping … active
> Copilot session in use` for exactly these — believe it.

## Command map

| Stage | Direct-push | PR mode |
|-------|-------------|---------|
| Create | `resolve` / `create [--json]` / `resolve --new` | same |
| Work | commit on the worktree branch | same |
| Land | `push-changes --title` | `create-pr` → `pr-watch` → `pr-merge` → `pr-complete` |
| Draft/hold | — | `create-pr --draft` → `pr-ready` |
| Inspect | `status` | `pr-status` |
| Clean up | `finalize` → `cleanup` / `gc` if retained | Same, after source reconciliation |
| Reap residue | `reap-sessions` (mux) · `reap-shells` (launchers) · `remove-system <id>` (system worktree) | same |
| Store checkout (manual) | `dehydrate <id>` → `rehydrate <id>`; see [checkout dehydration](checkout-hydration.md) | same |

## See also

- [Getting Started](getting-started.md) — install, register, first session.
- [The Worktree Picker](picker.md) — the interactive launcher the lifecycle
  starts from (screen, navigation, resume/create/clean/sync).
- [Multiplexed Sessions](mux.md) — why a launched session runs in tmux/psmux
  (persistence, detach/rejoin) and when to skip the mux.
- [CLI Reference](cli-reference.md) — every subcommand and flag.
- [Configuration Reference](config-reference.md) — the `pr:` block
  (`enabled` / `required` / `provider` / `strategy` / `automerge_label` /
  `hold_labels` / …) and where it resolves (machine-local vs in-repo).
- [`worktree` skill](../skills/worktree/SKILL.md) — the in-session operator flow
  and its [PR-workflow reference](../skills/worktree/references/pr-workflow.md).
- [Architecture](architecture.md) — worktree internals and the picker.
