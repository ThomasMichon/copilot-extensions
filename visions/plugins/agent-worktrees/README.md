# agent-worktrees — Worktree Lifetime & Agency State — Vision

- **Subject:** **agent-worktrees** as the durable authority for repository and
  worktree identity, worktree-lifetime agency state, relationships, claims,
  obligations, disposition, and source-control completion.
- **Scope:** branch (worktree-lifetime authority; child of agent-fabric)
- **Status:** Active
- **Last revised:** 2026-12-04
- **Reality docs:** the agent-worktrees plugin `docs/`
- **Supersedes / superseded by:** none

## Purpose & Intent

agent-worktrees makes a repository worktree a durable, accountable **unit of
agency**. It answers which workspaces exist, what objective each worktree carries,
which sessions or controllers have acted for it, what resources it owns, whether
work remains, and whether its source-control lifecycle is safely complete.

Its north star is a passive, host-neutral state model. A worktree and its
responsibility survive terminals, processes, user interfaces, Copilot products,
and execution hosts. The same worktree record remains authoritative whether an
agent is driven through Copilot CLI in a multiplexer, an ordinary process, ACP,
the Copilot SDK, a graphical application, or a third-party rig.

agent-worktrees therefore owns **durable worktree-lifetime truth**, not the
interactive process that happens to animate it. Execution hosts publish bounded,
attributable observations and lifecycle assertions into the record; they do not
become competing owners of worktree identity or responsibility. Conversely,
agent-worktrees never needs to understand every way a Copilot process can be
launched, presented, prompted, reattached, or retired.

## Concepts & Components

### Repository and worktree identity

Repositories, source checkouts, worktrees, branches, remotes, contribution
contracts, and management classes form the stable spatial identity on which the
rest of the fabric coordinates. Paths vary by machine; identity and declared
relationships remain stable. agent-worktrees is the **canonical owner** of the
name-to-path mapping for a registered repo (its `repos.yaml`/`projects.yaml`):
every other component in the suite that needs a repo's current path resolves
it by name through agent-worktrees at the moment of use, rather than copying a
path into its own state — the suite-wide
[*identity-resolves-by-name-not-path*](../../plugin-services/README.md#identity-resolves-by-name-not-path)
guarantee, with agent-worktrees as its repo-identity anchor. A worktree
checkout's own directory name is a per-session, per-machine identifier that
must never be adopted downstream as if it were the repo's registered name.

A retained checkout registered in the receiving machine's local project store
is local by that registration and its repository evidence, not by a historical
hostname. Missing, invalid or incorrectly mapped optional machine topology must
not prevent entering that checkout or settling its original local ownership.
Host renames preserve worktree IDs, sessions, relationships and claim references;
they do not require identity migration to make existing work usable. Explicit
remote selection and new allocation retain their own execution-target checks.

Git is the canonical holder of local checkout/worktree membership. Copilot
session-state and its workspace CWD records are the canonical holder of
session/workspace membership. The service proactively maintains their joined
mapping in an operational store so ordinary concurrent operations do not need
to reconstruct it on demand, while converging to the mapping reconstructable
from those native sources and the nearby recovery catalog for intentionally
dehydrated worktrees. Checkout absence does not erase retained agency. The
selected user directory, project registry,
checkouts and Copilot roots already scope local execution; copied
machine/environment/platform fields are not a second qualification of a local
worktree or session mapping. This derived mapping does not replace durable
agency state: serialized writes, in-flight journals, idempotency, claims and
unknown outcomes remain preserved across reconciliation and reconstruction.

The resident agent-worktrees service maintains a flattened, attributable map of
registered repository information, including each repository's resolved local
root and management class. Consumers can obtain the whole map through one
bounded read instead of reconstructing it with one lookup or subprocess per
repository. Resolution belongs to the producer, not the request handler.
Unavailable, stale, or invalid inventory remains distinguishable from a
current, genuinely empty registry; a cached path never grants write or
execution authority.

A registered repo's identity extends beyond its path to its **contribution
posture**: the concrete answer to "how may I propose and land a change here,
and what is my standing to do so." agent-worktrees is the single durable
record of that posture for every repo a project relates to. A project never
needs a second, parallel catalog of the repos it works with, their
contribution rules, or an operator's standing in each — whatever such a
project previously tracked on its own converges into this one record instead.

### Source repositories and agent-hosting eligibility

A repository may participate in the fabric as a source repository without
offering an authoring agent. Its own explicit denial of agent exposure is
authoritative over machine-local adoption, cached discovery and explicit target
selection. Project adoption and suite-managed authoring launch or resume honor
that denial before changing adoption state or creating execution effects.
Neither a registered checkout nor review-agent instructions imply hosting
permission. Absence of a denial preserves compatibility; it does not grant
adoption or launch authority.

The distinction preserves source-only worktree allocation, inspection, editing,
tests and contribution workflows driven from another eligible harness. Existing
sessions, history, tracking and claims remain intact when policy changes;
reconciliation is deliberate and state-preserving, never automatic termination
or unregistration. Callers receive an actionable refusal, not a silently selected
replacement harness. This governs managed hosting, not a human's raw operating
system invocation or externally hosted code review.

### Per-repo account identity resolution

Two related but independent identity systems must each resolve to the account
an operator actually intends for the repo in play: the `gh`/git identity
(which account pushes, opens PRs, and calls the `gh` API) and Copilot CLI's
own inference identity (the account Copilot itself authenticates its own
requests as, tracked independently of `gh`). agent-worktrees is the durable
owner of both resolutions. The `gh` identity resolves through an explicit
per-repo `account` override, the decoupled owner-keyed `account_map`, or an
explicit preferred GitHub account where policy declares one. An organization
or user namespace describes repository ownership, not the operator's identity.
A dependency publisher must never become the consumer's inferred public login,
and a repository-only account exception must not spread to its siblings.
Operations governed by an explicit choice never depend
on whichever account happens to be globally active. Without an explicit
preference, ambient authentication remains a supported default, visibly
distinct from a pinned identity. The Copilot identity resolves separately and is
**repo-keyed, not owner-keyed** — a repo has no GitHub owner to derive an
identity from at all when hosted somewhere other than GitHub, yet an operator
can still need a specific Copilot identity pinned for it — falling back to a
machine-level default when a repo declares no explicit preference. This is
an **opt-in personal-accountability capability**: an operator who never
declares a Copilot-identity preference sees no change in behavior.

Account identity and repository routing are separate concerns. The identity
catalog describes which accounts exist and their authentication expectations;
repository policy decides where each identity is intended. Neither becomes a
second credential store. An explicit Git/gh identity choice is applied through
a scoped credential boundary rather than switching machine-global gh authentication.
Repository-local credential pinning can also align ordinary Git clients with
that intent without changing other repositories' identity choices.

Correcting a resolved Copilot-identity mismatch is inherently constrained by
one hazard: the identity file it corrects is shared machine-wide, not scoped
to the process about to launch, and an already-running Copilot CLI session
observably picks up a change to it live rather than only at its own next
startup. Switching it while another session is mid-flight risks splicing
that session's usage across two accounts, invalidating its prompt cache, and
provoking authentication errors. Correction therefore only proceeds
automatically when the machine looks otherwise idle for Copilot, and simply
surfaces the mismatch (never blocking the launch) the rest of the time,
unless an operator explicitly accepts the risk.

### Related-repo relationship and contribution posture

Beyond a registered repo's own identity, agent-worktrees records how a project
**relates** to each other repo it touches: the relationship's nature (the
project owns it, contributes to it, merely consumes it, and so on), where work
on it happens, and who else mediates that work. A related repo's contribution
posture is a first-class part of this record, derived primarily from the
target repo's own authoritative signals (its stated branch/review contract,
required approvals, fork-vs-branch requirement, and similar facts it already
publishes about itself) rather than from a hand-maintained duplicate. Where a
repo's real contribution etiquette cannot be read off any signal — a courtesy
convention, an expected wait before self-merging, how to coordinate with other
concurrent contributors — that nuance is layered on as curated narrative
alongside the derived facts, never invented to fill a gap the signals leave
open.

### The worktree as a unit of agency

A worktree record carries the objective-facing state that should outlive any one
session: current focus, asserted disposition, participants, session/controller
relationships, succession lineage, claims, obligations, and completion state.
The worktree is not itself a process. It is the durable vessel to which one or
more execution legs may bind over time.

### Durable worktree data

The [worktree data](worktree-data/README.md) child governs discoverable,
checkout-independent homes for domain-owned worktree state and its archival
lifetime. The agency record retains identity and locators, not an unbounded
agenda, transcript or history warehouse.

### Reversible checkout hydration

The [checkout hydration](checkout-hydration/README.md) child governs reversible
storage release for stopped, clean worktrees and restoration before ordinary
entry. Branches, agency and obligations survive checkout absence. A nearby
recovery catalog keeps dehydrated worktrees discoverable when Git membership or
operational tracking alone cannot describe them.

### Title and naming

A worktree's displayed title is durable identity, not a transcript of "what I'm
doing right now." When a worktree is bound to a canonical effort, the title is
**anchored to that effort's slug** for the binding's whole lifetime — a short
machine-relatable form (`slug:phase`) or a friendly-prose equivalent ("Improve
worktree tracking: Phase 4, slice A") — rather than a fresh, disconnected
headline each time an agent happens to describe its current activity. An
unbound worktree still carries a durable title, but nothing anchors it against
drift the way an effort slug does. This directly counters the churn where a
title mutates dramatically across a handoff because the successor summarized
only its own moment instead of the durable objective: a bound worktree's title
changes when the effort's phase changes, not when a new session merely
rephrases the same phase.

### Discovery for duplicate-effort detection

Before starting work that could already be underway elsewhere, an agent (or the
operator, through the agent) can cheaply enumerate the fleet's current worktrees
and their bound objectives to check for an existing claimant. Where a chain of
worktrees or repos relates to one activity (a driving worktree plus the repos it
touches), discovery surfaces the **root claimant** — the worktree actually
driving the effort — not merely the nearest or most-recently-touched member of
the chain, which may be a passive participant rather than an agent of its own.

### Execution legs and observations

An execution leg is an externally hosted session acting for a worktree. The
record identifies the leg, its provider, its relation to earlier and later legs,
and the lifecycle assertions or observations the provider can honestly supply.
Provider-specific process, pane, window, connection, and protocol identities
remain opaque host evidence rather than becoming worktree semantics.

### Binding and control are distinct

A session may bind as the current execution leg of one worktree while controlling
other worktrees or pull-request vessels. Control never impersonates binding.
Both relations are explicit, reciprocal where possible, and durable enough for
recovery.

### Current head and succession

The worktree carries one authoritative current head for its execution lineage.
Handoff records predecessor and successor relationships independently of the
mechanism that launched either session. Moving the head is a deliberate,
fenced state transition; a host reporting that it started a process is not by
itself proof of takeover.

Claiming the head is an **affirmative, exclusively-owned act**, never an
incidental side effect of an unrelated code path running first. Seating a head
where none has ever existed happens through exactly one authorized path; every
other observer of worktree state reads the current head rather than competing
to set it. Once a head exists, displacing it is never a two-phase "predecessor
clears, successor later claims": the predecessor remains authoritative until
the successor proves it can recover the baton, and that proof is what moves
authority — in one guaranteed step, not two independent ones a delayed or
failed launch could pull apart. A launch is provisional until that proof
lands; nothing is ever surrendered without it. (This generalizes the existing
`context-handoff-lifecycle` pattern's ownership invariant as the durable
head-succession guarantee, not an orchestration-layer-only rule — see that
pattern doc for the concrete mechanics.) A resuming session therefore always
lands as the *rightful* current leg — either the sole claimant of a truly
fresh head, or the acknowledged successor of a specific, still-identified
predecessor — never a second, uncoordinated voice re-entering a conversation
its predecessor already concluded, and never inheriting authority a
predecessor gave up before a successor was actually ready for it.

### Claims, leases, and obligations

The worktree owns the ledger of resources it creates or adopts: related
worktrees, pull requests, environments, sessions, connections, and other
scarce resources. Exclusive access is fenced, ownership is answerable in both
directions, and finalization is gated on settlement or an explicit transfer.

Remote allocation preserves that creator responsibility without moving either
machine's state authority. The origin coordinates the request and its obligation;
the receiving owner creates and tracks its own workspace. Selecting another
destination repository or execution environment never silently changes the
creator or makes the receiver authoritative over the origin's ledger.

### Artifact disposition

Agent-created artifacts remain accountable to their producing worktree until
their class-appropriate disposition is established. Disposable scratch,
execution history, durable knowledge, user deliverables and reusable caches
have distinct lifetimes. A retained allocation need not be deleted to complete
the producing work.

Verified user delivery closes the producing obligation and leaves bounded
historical evidence, not a permanent inventory of destination files.
Failed or unknown delivery preserves responsibility. Explicit destinations
and owner-resolved portable/machine preferences govern placement; changing a
default neither moves old content nor grants permission to do so.
The user may reorganize completed deliverables without reopening custody or
requiring the producing agent to monitor or repair those moves.

### Write guards are hygiene nudges, named for their plain, mundane reason

A family of `preToolUse` hooks (`anchor_write_guard`, `cross_repo_guard`,
`statelessness_guard`) nudges an agent before it writes somewhere it
shouldn't — the shared anchor checkout, a different agent-guarded repo, or
personal state inside a stateless harness. Each exists for an ordinary,
practical reason, stated plainly rather than dressed up as safety or
security, so a reviewer doesn't treat an uncovered edge case as more urgent
than it is: `anchor_write_guard` keeps the anchor clean so a later
deployment `pull` isn't blocked by dirty, unreported agent edits;
`statelessness_guard` keeps one party's personal state out of the shared
stateless harness repo so the harness *stays reusable* — a harness loaded
down with one party's knowledge no longer works well for another party who
adopts it; `cross_repo_guard` routes an edit through the guarded repo's own
owning agent so the change follows *that* repo's own rules instead of the
launching harness's, which otherwise tends to surface later as wasted
back-and-forth once that repo's own reviewer notices the mismatch — not a
guarantee, just a worthwhile thing to avoid up front. None of the three
polices a deliberately evasive adversary.
They assume a cooperative agent
that receives and acts on the reminder once it reaches the guard's covered
path; exhaustively closing every exotic invocation that could evade
pattern-matching is not the goal, and a gap of that kind is a coverage note,
not by itself a blocking defect.

Write guards should remain circumstance-based skills: acquire attributable
facts, cheaply evaluate the current edit, and deliver the relevant owner's
procedure at that occurrence. Startup instructions and a session-wide
acknowledgement should not replace this last line of defense. Acknowledging a
known rule should not authorize an edit, resolve its condition, or silence a
new circumstance. Advisory reminders need not force a blocking bounce.

Reusable computed facts should follow their canonical input and freshness
contract, while current ownership and the attempted action remain live inputs.
Complete empty discovery should remain distinct from unavailable or incomplete
evidence. An absent, uninstalled or broken backing suite that prevents ordinary
evaluation should default to fail open, preserving inspection, recovery and
repair. Any narrow required-installation exception should positively match its
documented protected condition from trusted available inputs, independently of
missing helpers, with a bounded error and reachable recovery. Suite absence or
validator failure should never prove the exception applies. Confirmed policy
outcomes should retain their explicit scoped meaning without fabricated success.
Existing runtime fallback and recovery selection should remain usable.
Failures should name the owner, operation effect and safe next action without
making global disable, reinstall or restart the default. Unknown lifecycle
mutation effects should remain the existing owner's reconciliation obligation.
Response delivery, bounded first-attempt/retry cost, cancellation and descendant
cleanup should preserve these responsibilities through any implementation change.
Hot-path hooks (`preToolUse`, `postToolUse`, and `sessionEnd`) remain narrow,
non-blocking on background reconciliation locks, and well within the host's
synchronous tool and shutdown budgets so a hygiene nudge never starves tool
execution or causes session teardown to be aborted.

### Pull-request capability

A pull request is more than a claimed resource on a worktree's ledger: it is
the subject of a provider-neutral capability in its own right, covering both
the author's and the reviewer's side of its life, addressable for a repo
regardless of local checkout, and verifiable against a fabricated provider
with the same confidence as a real one. See
[pull-requests](pull-requests/README.md) (child vision).

### Source-control completion

Creation, isolation, contribution-policy enforcement, publication, finalization,
and prune safety remain worktree-lifetime concerns. They do not depend on which
interactive host ran the agent that produced the change.

### Post-finalization archival

A finalized worktree whose on-disk checkout is reclaimed does not vanish from
the durable record — it transitions to a distinct **archived** state, strictly
after finalization, that tombstones its identity, lineage, and session history
rather than deleting them outright. Archival answers "what happened here" for a
worktree that no longer exists on disk, without pretending that worktree is
still live, resumable, or a member of the ordinary active set. It is the
natural terminus of the lifecycle — reap discards the checkout, never the
record of what the checkout was.

### Continuous worktree reclamation

The [continuous reclamation](continuous-reclamation/README.md) child governs
ongoing, host-wide collection of safely disposable workspaces, with bounded
resident maintenance, preserved responsibility and observable performance.

### Derived status

Overall status is a reduction over independently owned facts: source-control
state, claims and obligations, asserted disposition, effort focus, relationships,
and fresh provider observations. No observer writes the aggregate verdict.
Stale or absent execution observations reduce fidelity without erasing durable
responsibility. Owning producers materialize this reduction into an independently
readable, schema-bounded current-state projection. An ordinary status read
consumes that projection; it does not reconstruct the facts from journals,
ledgers, lists, or a growing worktree record. Explicit refresh and workflow
repair remain available, but a cold or missing projection is reported honestly
rather than silently turning the read into reconstruction. Whenever a resident accelerator is
reachable, a reader is a **thin, ref-counted subscriber** of it rather than an
independent computer of the same facts. A reader that finds none running boots
one on demand, waits for it to publish its reachable address, subscribes, reads
the answer, and exits; the accelerator's own lifetime is governed by its
subscriber count plus a bounded linger (not a fixed idle timer alone), so a
burst of callers shares one warm computation instead of each paying the cost —
and racing each other — independently. It remains an accelerator over the same
durable facts, never a second writer of the aggregate and never new
process-management authority. Where one runs, it is exactly **one** per host
regardless of how many worktrees, sessions, or CLI invocations reach it — the
suite-wide
[*process-count-scales-with-services-not-sessions*](../../plugin-services/README.md#process-count-scales-with-services-not-sessions)
guarantee, generalized here from session-lifecycle hooks to every ordinary
reader. This is the healthy steady-state guarantee while resident service is
demanded; intentional idle shutdown with no remaining demand may leave zero
residents. Across cold start,
replacement, restart, and promotion/cutover, at most one resident actively
serves, with intentional bounded zero-coverage windows — not a promise of
exactly one at every instant. The lifecycle standard is its own subject:
see [*status-monitor singleton correctness*](status-monitor-singleton/README.md).

The reduction's inputs are a fixed, small set of independently named facts —
whether the session has held activity since its last checkpoint, whether the
worktree's content is contained in its upstream default branch, whether the
working tree is locally dirty, whether any claim against the worktree remains
open, and whether a handoff is pending pickup — never a hand-authored combined
enum that grows a new case per situation. The costliest of these,
upstream-containment, depends on evidence (the repo's remote-tracking refs)
shared by every sibling worktree of the same repo; the resident accelerator
keeps that evidence current through its own periodic sweep and through
prompt, operation-triggered recomputation (a merge landing, a push, a sync, a
claim settling) — rather than trusting whichever individual caller happened
to request a fetch on its own call. Any fact whose current truth cannot be
confirmed is marked as such in the rendered result — never silently reported
as certain, and never given a separate, whole state of its own standing in
for "unverified."

The schema-bounded current-state projection is the read surface for derived
status, not a competing owner of the underlying observations. *The
resident daemon as the authoritative live-state database* below owns coherent
current state and its publication. Projection freshness never grants a reader
authority to reconstruct or overwrite it. Background reconciliation keeps its
own footprint bounded: it caches unchanged Git, path, and slot observations
across cycles, backs off persistently failing or oversized stale-worktree
classifications rather than re-timing-out on every sweep, bounds projection
and log growth when publication repeatedly fails, and never holds shared state
locks across Git, filesystem walks, or subprocess execution.

### The resident daemon as the authoritative live-state database

The accelerator's long-term direction is a reversal of *Derived status*'s
"never a second writer": the resident daemon becomes worktree-lifetime
state's **one live authority** — an in-memory database every read **and**
every mutation is funneled through — rather than a read-only cache layered
over YAML files that remain the actual read/write surface. The per-worktree
YAML record does not disappear; it becomes the daemon's own **durable
persistence**, written only by the daemon itself as a best-effort sidecar
sync of its in-memory state, never independently opened, parsed, or
hand-written by a CLI command, a script, or a sibling plugin as a side door
around it.

Under this direction, a read degrade to direct access to the same bounded
current-state projection remains available for resilience — the
daemon being unreachable must never wedge worktree state shut — but it stops
being coequal: it is a **degraded, advisory-only** path, clearly marked as
such to whatever surfaced it. Absence or unreadiness of that projection does
not authorize journal replay, ledger traversal, or a fleet scan inside the
read. A *write* degrades differently, deliberately:
when no daemon is reachable, a mutation runs the **exact same underlying
write logic the daemon itself would have called** — imported and invoked
in-process, never a second, forked implementation that could quietly drift
from what the daemon enforces — and the fact that it bypassed the daemon is
always explicitly logged, never silent. This keeps a mutation available even
when the daemon cannot be reached, while keeping exactly one implementation
of what a write means and a durable, inspectable trail of every time that
implementation ran outside the daemon's own mediation. A CLI command's
steady-state job is composing a request to the daemon and rendering its
answer, not independently computing or writing the record itself; the
logged direct-call fallback exists for the daemon-unreachable edge, not as
an equally-preferred alternative.

The daemon's authority is scoped to **one host**, matching *Derived
status*'s existing "exactly one [accelerator] per host" guarantee exactly —
it is not a cross-machine authority, and this direction does not introduce
one. Remote operations enter that machine's own named operation boundary:
its `agent-worktrees` CLI over SSH or an explicitly adopted Gateway route
to the same target-owned operation service. Both use the same local authority
and mutation implementation. A Gateway routes a request; it does not become
a second allocator or wider-scoped agency authority. Local reads use the local
owner; ordinary remote observation in an adopted fleet uses the Gateway's
push-backed federation view rather than a fresh per-client host query.

**A concrete instance of this pattern: claim-bundle acceptance
(#1090/#4527).** A remote consumer's `claims handoff accept <bundle-id>`
does not need — and must never grow — a bespoke daemon-to-daemon or
bridge-RPC transaction surface. The SSH path reaches the source machine's own
binstub, which runs the *exact same local mutation code* same-machine acceptance
already uses. An adopted Gateway route must enter that same named owner boundary,
not add a second claims transaction engine. A prior implementation pass
concluded no such reach existed because it looked for a purpose-built
`agent-bridge` verb instead of this already-established CLI-to-CLI
mechanism — a mistake worth naming here so a future reader doesn't
re-derive a second cross-machine authority for a problem this section
already answers.

The daemon's in-memory state is what "current" means; its durable YAML
persistence is a recovery mechanism (warm-restore after a restart), never a
second copy another reader/writer could race the daemon over. Every fact this
vision already names — identity, claims, lineage, disposition, the derived
status reduction — moves under this same single authority; none of them
retain a separate, daemon-bypassing read or write path once this direction is
realized.

### Declarative presentation contribution

agent-worktrees contributes machine-readable worktree semantics and actions to
optional human or agent control planes. Presentation clients render those
semantics and may invoke a selected execution host, but do not acquire ownership
of the worktree record.

## Features

### durable-worktree-agency-record

Each managed worktree carries a durable, bounded record of its identity,
objective-facing status, execution lineage, claims, obligations, and
source-control completion.

### host-neutral-execution-binding

Execution legs from different Copilot products and hosting technologies can bind
to the same worktree model without agent-worktrees learning their launch or
interaction mechanics.

### identity-preserving-checkout-relocation

An operator can deliberately relocate an inactive managed checkout, including
across storage volumes, without changing its durable worktree or conversation
identity, responsibility, relationships or source-control state. All actual
checkout content survives, including staged, unstaged, untracked and ignored
work. Inactive work-in-progress is not abandonment or finalization.

Relocation preserves the owning lifecycle and execution authorities, requires
qualified inactivity, and rebinds operational locations through their owners
without rewriting historical evidence indiscriminately. Interrupted moves
remain recoverable without premature data removal or replacement allocation;
unsupported preservation or owner semantics produce an actionable refusal.

Allocation defaults govern new workspaces, not the validity of retained ones.
Existing worktrees remain usable at their authoritative locations when old and
new allocation roots coexist, including paired repositories with independent
roots. Recovery retains an interrupted allocation's original intent rather
than silently creating another workspace from changed defaults.

A knowledge companion remains part of its harness's durable workspace
relationship, not a separately disposable checkout. An existing harness can
recover its missing aligned companion through the native owner without
restarting its agent or recreating a launch prompt. Recovery preserves provable
retained data, claims and identity; ambiguity never licenses an empty replacement.

Managed removal admits both paired checkouts in the same cleanup operation.
The harness must be provably non-executing, independent of finalized records or
Git state. Native lifecycle exclusion prevents launch or restoration from racing
that admission. Interrupted removal preserves recoverable responsibility and
history; a partial filesystem effect is not presented as atomic completion.

### replay-safe-workspace-allocation

Allocating a worktree creates an execution space, not a conversation. Every
caller, including a session-hosting component composing allocation with
embodiment, uses this same repository-qualified allocation authority.

A caller can retain one logical creation identity across retries and recover
the same allocation after an interrupted response or competing request.
Creation identity is distinct from the resulting worktree identity. Changed
target facts, an unresolved creation outcome, or a retired allocation never
silently authorize another worktree under the same logical request. Deliberate
replacement is a new logical revision, not a transport retry.

### origin-coordinated-remote-allocation

A caller acting from a managed worktree can allocate another worktree on a
selected machine and repository through the ordinary allocation authority.
The originating worktree remains responsible even when the destination
repository differs. A successful owned allocation means both the actual remote
workspace and the originating worktree's allocation responsibility are durable.
Exact child-claim linkage proceeds asynchronously without holding up a composing
host's agent startup once the receiving workspace is durably established.

Responsibility is recoverable before allocation effects begin. Interrupted
creation or acknowledgement remains an explicit unresolved obligation, never
an unowned success or permission to create a replacement. Parent completion
cannot strand an allocation whose outcome is still uncertain.
Pending linkage remains visible and recoverable independently of the child's
execution; unavailable claim acknowledgement is not an agent-launch dependency.

SSH and an explicitly adopted Gateway route reach the same receiving owner;
they do not introduce competing allocators. Correctness does not depend on
the receiver initiating a reverse connection to the caller. Session hosts and
task dispatchers compose this same allocation capability, and allocating space
alone never launches an agent.

### authoritative-head-and-lineage

The current execution head and reciprocal predecessor/successor lineage are
durable, explicit, and independent of process timestamps or UI attachment.

### single-authorized-head-claimant

A worktree's head-from-vacant claim (a fresh worktree, or a fully-recovered
abandoned one) has exactly **one** authoritative outcome, with no competing
path able to claim, overwrite, or race it once decided. Displacing an
*existing* head is a distinct, acknowledgement-gated transfer (see
*atomic-acknowledgement-transfer* below), never a second path to the same
vacant-slot claim.

### effort-anchored-title

A worktree bound to a canonical effort carries a title anchored to that
effort's slug and current phase, stable across handoffs and resumed sessions,
rather than a headline that reflects only the most recent session's framing of
"what we're doing now."

### duplicate-effort-discovery

A cheap, ambient path exists to check the fleet for a worktree already driving
a given effort or objective before starting parallel, duplicative work, and it
resolves to the **root claimant** in a related chain rather than a passive
downstream member.

### asserted-disposition

The acting agent deliberately states whether the worktree is resolved or still
has actionable follow-up. Git cleanliness, process exit, and session quietness
never manufacture that semantic conclusion.

### accountable-resource-ledger

Every resource a worktree creates or adopts remains attributable, fenced where
exclusive, and visible until settled or explicitly transferred.

### contribution-aware-lifecycle

Worktree publication and completion honor each repository's own contribution
contract, preserve isolated editing, and prove content safe before cleanup.

### auto-discovered-contribution-posture

For each repo a project relates to, agent-worktrees derives its contribution
posture — how a change may be proposed there, and what standing the operator
has to land it — primarily from that repo's own authoritative signals rather
than a hand-maintained duplicate a project curates separately. Curated
narrative supplements only the etiquette a signal cannot express; it never
substitutes for a derivable fact.

### ambient-cross-repo-contribution-guidance

A session working across related repos receives, unprompted, a concise brief
of its role and contribution posture for every repo relevant to its current
work — through the same ambient guidance channel that already carries other
session-scoped context — rather than requiring an explicit lookup before the
operator or agent can act correctly.

### inspectable-repository-account-choice

A caller can resolve the account intended for a repository independently of
the machine's active account and distinguish explicit policy from a derived
hint or an unconfigured ambient choice. Authentication availability and
provider-specific scope limitations remain distinguishable from the identity
the repository selected.

### provider-observation-ingestion

Execution hosts may publish bounded, attributable lifecycle and activity
observations. Each provider owns only its observation slot; the worktree state
owner derives the aggregate.

### provider-owned-worktrees-surface

The Worktrees presentation surface is described through machine-readable
semantics that any compatible control plane can render without importing the
engine or persisting a second copy of its state.

### external-status-consumer-contract

Any other capability that needs a worktree's current status — a Tasks-board
status card, a dashboard, a notification — is the same kind of reader
*Derived status* above already describes: it boots the resident accelerator
on demand if none is reachable, subscribes, and reads the answer from its
fast, coalesced cache, rather than independently recomputing git state,
session lineage, liveness, or the claims graph, or spawning its own
subprocess on a hot per-render or per-click path. The read is O(state-schema),
independent of growing records, histories, ledgers, lists and graphs.
The authority owns materialization; a stale or unreachable service does not
license a reader to compute a competing answer. The projection carries the same per-fact
freshness/unconfirmed markers *Derived status* already requires (never a
flattened, all-or-nothing "current" verdict); a consumer renders those
markers as given rather than presenting a successfully-fetched but stale or
unconfirmed fact as certain. Rich conversation/message history is explicitly
excluded from this cache (see *Not a transcript or event warehouse* below) —
a consumer that wants recent messages pulls them on demand from the owning
session host instead.

Every ordinary reader, including an in-process agent-worktrees caller,
retains the same bound when no accelerator is reachable. Where its own
access contract permits it, it may read the independently addressable bounded
durable projection as explicitly advisory; it never loads a growing record or
recomputes the facts instead. A separate plugin with a subprocess-free render
contract does not bypass that contract to recover missing state. Its bounded
subscribe attempt either succeeds or it presents last-good advisory facts or
explicit stale/unknown/unavailable state, never blocking its render or click
path and never silently reconstructing or guessing the answer.

### daemon-mediated-write-authority

Every mutation of worktree-lifetime state — a claim opened or settled, a
disposition asserted, a title set, a head transition acknowledged, a
follow-up dismissed, a session registered — is a request to the resident
daemon, which holds the current in-memory truth and is solely responsible
for persisting it to the durable YAML record. No command, script, or
sibling plugin opens, parses, or hand-writes a tracking YAML file directly;
doing so is a bypass of the one authority, not a second legitimate writer,
regardless of how carefully it locks the file.

### single-write-path-across-plugins

A sibling plugin that needs to read or change worktree state — agent-bridge,
agent-dispatch, agent-codespaces, agent-containers, agent-logger, or any
other — does so exclusively through agent-worktrees' own published surface
(its CLI, or the daemon's documented wire contract), never by importing
agent-worktrees' internals to read or write its tracking records directly.
This closes the specific atomicity/lock hazard of two independent writers
(agent-worktrees' own CLI and a sibling plugin) racing the same YAML file
through two different lock disciplines.

### registered-by-default-listing

Every enumeration of worktrees — a listing command, a session-to-worktree
lookup, a fleet-wide catalog — defaults to the **registered** set: worktrees
agent-worktrees actively tracks, excluding those that have transitioned to
**archived**. An archived worktree's durable record remains queryable by its
own identity (it is never deleted), but it never appears in a default listing
alongside active work — surfacing it requires an explicit ask.

### decomposed-status-facts

The status a worktree renders is a reduction over a fixed, small set of
independently named facts — activity since the last checkpoint,
upstream-containment, local dirtiness, open claims, and pending handoff —
never a hand-authored combined enum that grows a new case per situation.

### schema-bounded-status-read

Reading one worktree's daemon-cached status costs **O(state-schema)**: the
fixed schema and its bounded field sizes, not the cardinality or byte size of
any journal, ledger, list, handoff sequence, claims graph, or registered fleet.
The current-state projection is independently addressable; loading a growing
record and returning only a small part of it does not satisfy this guarantee.
Cold, warm, restart, and advisory-degrade reads retain the same boundary.

### pushed-claims-state

The owning write authority computes claims relationships and their derived
status, then pushes the relevant graph state into each affected worktree's
current-state projection. Ordinary readers never traverse the graph to obtain
it. Growing graph and ledger views remain separately, explicitly inspectable;
they are not unbounded collections hidden inside the bounded status schema.

### direct-current-handoff-head

Each worktree exposes its current handoff head through a directly readable
current-state slot. Ordinary status and monitoring read that head, not the
sequence that led to it. Historical succession and handoff reconstruction are
explicit workflow-repair operations, never prerequisites for reporting current
status. Advancing that head does not strand older unresolved predecessor
retirements: their owner preserves automatic retry through bounded current
work selection, separate from head reporting, while explicit repair can
inspect every outstanding duty.

### continuously-revalidated-freshness

The costliest fact — whether a worktree's content is contained in its
upstream default branch — is kept current by the resident accelerator itself:
a periodic background sweep (on the order of once a minute, not once per
render) plus prompt, operation-triggered recomputation, rather than trusting
whichever caller happened to request a fetch on its own call.

### repo-scoped-freshness

Sibling worktrees of one repo share the same remote-tracking refs, so
upstream-containment freshness is tracked once per repo, not once per
worktree. Any fetch — a background sweep, a finalize, a merge — refreshes
every sibling worktree's evidence at once.

### operation-triggered-recompute

Operations that plausibly change a sub-state's truth — a merge landing, a
push, a sync or rebase, a claim settling or releasing, a handoff resolving —
signal the resident accelerator to recompute promptly, rather than leaving
the affected worktrees to wait out the next periodic sweep.

### marked-not-multiplied-uncertainty

When a specific fact's truth cannot currently be confirmed, the rendered
status marks that one fact as unconfirmed rather than inventing a separate
whole state for the unverified case — the vocabulary of possible statuses
stays fixed size regardless of how many facts happen to be stale at any
moment.

## Behaviors

### durable-state-outlives-execution

Closing a terminal, replacing a session host, changing Copilot products, or
losing a provider does not erase the worktree's objective, claims, lineage, or
disposition.

### explicit-relations-never-sniffed-ownership

Binding, control, succession, and claim ownership are explicit state transitions.
Incidental cwd, process ancestry, pane membership, or connection presence may be
evidence supplied by a host, but never silently creates responsibility.

### launch-is-not-takeover

A newly launched process or newly observed session does not become the worktree
head until the governing lifecycle transition acknowledges it. Failed or
duplicate launches therefore cannot steal authority.

### atomic-acknowledgement-transfer

Moving the head from an existing predecessor to a successor is one atomic,
acknowledgement-gated step — never an independent "predecessor clears" action
followed later by "successor claims." The predecessor remains authoritative
until the successor proves it can recover the baton; that single verified
step both displaces the predecessor and seats the successor. A predecessor
that crashes or fails before acknowledgement leaves the head exactly where it
was — non-vacant, recoverable, and never falsely presumed conceded — rather
than opening a race window a delayed or failed launch could exploit.

### derive-dont-duplicate

Each durable fact has one owner. Execution providers own their runtime-specific
evidence; agent-worktrees owns worktree-lifetime state; presentation and
coordination layers derive over both rather than copying either.

### observation-loss-degrades-honestly

When a provider is unreachable, agent-worktrees reports stale or unknown live
state while preserving durable state. It does not infer that an objective is
resolved, a session is dead, or a claim is abandoned from missing telemetry.

### uncertainty-is-marked-not-multiplied

An unconfirmed fact renders as that fact's real value plus an explicit
marker, never as a different, separately-named state standing in for
"unverified." A consumer sees one fixed vocabulary of facts and,
independently, which of them are currently confirmed.

### freshness-is-pursued-not-assumed

No caller may treat a fact as confirmed merely because its own request
happened to include a fetch. The system actively keeps shared evidence
current — a periodic background sweep plus operation-triggered
recomputation — so an ordinary reader benefits from freshness without
personally requesting it.

### active-claims-closure-monitoring

Recurring monitoring follows authoritative active worktree and anchor roots
and the transitive claims closure of their unsettled responsibilities. An
inactive child in that closure remains accountable; an unrelated inactive
worktree does not acquire recurring monitoring merely because its durable
record exists or a historical listing once displayed it. Membership is pushed
with the owning lifecycle and claims state, not rediscovered by every reader.
Unavailable observations are marked as unknown without silently abandoning
custody or expanding ordinary monitoring into an unbounded historical sweep.

### history-is-repair-not-status

Journals, ledgers, and historical lists remain available to explicit
inspection, repair, migration, and archival workflows. They never supply an
ordinary current-status read, including a cache miss or degraded response.
Necessary producer-side derivation is distinct from serving the materialized
answer, and its cost is never hidden in that read.

### force-refresh-is-opt-in-not-implicit

A caller may force the resident accelerator to recompute a specific fact
immediately, funneled through the accelerator's own queue so concurrent
force-refresh requests coalesce rather than each triggering independent,
thrashing recomputation. This exists purely at explicit user or agent
discretion — no ordinary read path triggers a force-refresh merely to
produce an answer; the periodic sweep and operation-triggered recompute are
what keep an ordinary reader's answer current without it.

### a-full-health-check-leaves-nothing-stale

Running a full consistency/health pass over the accelerator's tracked state
is expected to leave every fact whose underlying observation **completed
successfully** confirmed fresh — not merely reachable — so a caller that
follows a health check with an ordinary read never needs its own
force-refresh to trust an answer the pass actually confirmed. This does not
override *observation-loss-degrades-honestly* or
*uncertainty-is-marked-not-multiplied* above: when a health check's own
fetch, provider probe, or git access fails or is unreachable, the affected
fact is reported as stale/unknown — its last-known value plus an explicit
unconfirmed marker — never silently claimed fresh just because a health
check ran.

### one-fetch-serves-every-sibling

A repo's upstream-containment evidence, once refreshed by any means, is
immediately available to every worktree of that repo — never re-fetched
independently per worktree for the same evidence.

### no-writer-bypasses-the-daemon

Every mutation runs through exactly one implementation of what that write
means — the daemon's own request handler in the steady state. When the
daemon cannot be reached, the identical implementation may run directly,
in-process, rather than forking a second write path — but that bypass is
always explicitly logged, never silent, and never treated as an equally-
preferred alternative to going through the daemon. A *second, independently
maintained* implementation of a write — one that could drift from what the
daemon enforces — is the thing this rules out, not a logged, same-code
emergency path.

### guard-gaps-are-tracked-not-treated-as-breaches

An unmatched invocation syntax in a write guard (an unusual flag, an
unconventional command shape) is a coverage gap to widen opportunistically,
not an urgent security bypass. The design goal is reminding an agent on the
paths it actually takes in practice, not exhaustively enumerating every way
a command could be phrased to evade detection.

### durable-files-are-persistence-not-a-side-door

The tracking YAML record exists so the daemon's in-memory state survives a
restart, and so a human or a break-glass script can read it when nothing
else is reachable — it is not a second, independently-writable copy of the
state a caller could reach around the daemon for convenience or perceived
speed.

### direct-read-is-a-degrade-not-a-peer

Direct access to bounded current-state projections remains available for resilience — the
daemon being unreachable must never wedge worktree state shut — but it is
strictly a **degraded, read-only** path, not a coequal one: it never writes,
and whatever surfaced it marks the answer as degraded rather than presenting
it with the same confidence as a daemon-mediated read. A missing projection
returns explicit unavailable or unready state, not a hidden replay or scan.

### contribution-posture-degrades-honestly

When a related repo's contribution posture cannot be discovered from its own
signals — the signal is unreachable, ambiguous, or simply doesn't exist —
agent-worktrees says so rather than guessing a posture or silently omitting
guidance. A gap in discovered fact is never quietly papered over with an
invented default.

### explicit-account-failure-is-not-ambient-consent

When an explicitly selected repository Git/gh account cannot authenticate an
operation, the operation refuses with a clear reason rather than acting under
another ambient identity. A warning does not authorize that substitution.
Ambient authentication remains valid where policy actually leaves the choice
unconfigured; a derived repository-owner hint is not automatically an explicit
account requirement.

### finalization-joins-durable-obligations

A worktree may complete only when its source-control content is safe and every
durable obligation is settled or transferred. Interactive process exit is
neither necessary nor sufficient evidence of completion.

Distinguish a driver's downstream obligations from its inbound assignment.
Before [submitting a task](../agent-dispatch/task-outputs-and-review/README.md#submission-retains-worktree-responsibility),
the driver finishes its own work and settles its child claims. It can then
report readiness for cleanup **on acceptance**. The inbound assignment is
deliberately retained: readiness must not conclude agency, detach the
worktree or authorize its removal while the result is being evaluated.
Acceptance allows final reclamation checks; rejection resumes the same
workspace and conversation, even if a child checkout must be created again.

Successful explicit finalization is a durable conclusion displayed as FINAL.
Ordinary polling, expired fetch freshness, and an attached concluding shell do
not demote that assertion to MERGED. Genuinely reopened responsibility or new
work invalidates it through the owning lifecycle. Displaying the conclusion
never substitutes for the fresh, atomic checks that authorize removal.

### finalization-is-reversible-under-live-resume

A worktree's completed/finalized state is not a one-way trap for a session
still actively resumed inside it. Finalization freezing the worktree's capacity
to originate new claims, obligations, or child worktrees — while continuing to
let the same live session read, write, and resume inside it — is an
inconsistent middle state, not a safety boundary: nothing protected by refusing
a new obligation is also protected by allowing the resumed session to keep
acting otherwise. The owning live session can reactivate a finalized worktree,
lifting exactly that frozen-ownership restriction, without discarding its
existing durable record, lineage, claims, or history. A worktree that is
genuinely done accepting new work is retired from active resumption entirely,
not left resumable-but-silently-crippled.

### archival-is-a-terminus-not-a-deletion

Reclaiming a finalized worktree's on-disk checkout retires it to **archived**,
strictly after finalization — it never deletes the durable record outright.
An archived worktree is unambiguously not resumable and not a member of any
default listing, but its identity, lineage, and session history remain
queryable by direct reference indefinitely. Nothing that already depended on a
worktree's past existence — a session's recorded binding, a lineage graph, an
audit trail — silently loses its anchor the moment the checkout is reclaimed.

### provider-replacement-preserves-agency

Changing the preferred session host affects future execution legs, not the
identity or meaning of the worktree. Existing legs retain their recorded
provider and semantics until they conclude or hand off.

### presentation-is-process-boundary-only

Control planes consume worktree state and actions through attributable
machine-readable boundaries. agent-worktrees never imports a TUI, terminal
manager, or session-host implementation.

## Non-Goals / Boundaries

- **Not a Copilot process manager.** agent-worktrees may directly request or
  hoist the [Copilot Driver](../agent-remote-driver/README.md) for a selected
  workspace, but does not implement Copilot spawning, mux wrapping, protocol
  brokering or process retirement itself.
- **Not a terminal or multiplexer owner.** TMux, PSMux, terminal windows, panes,
  and console choreography belong to an execution-host provider.
- **Not a Terminal Fragment owner.** Which launch targets a machine's terminal
  application (Windows Terminal, Tabby, ...) carries a profile for — the
  selection model, its persistence, and mirroring it into real terminal-app
  fragments — is being phased out of agent-worktrees into the Worktree Manager
  control-plane. Mux execution belongs to the Copilot Driver, while native AHP
  backend selection remains a hosting-client concern. Terminal-app *profile*/fragment handling of
  every kind is leaving this plugin; agent-worktrees ends up knowing nothing
  about how, or whether, a session is ever attached to a terminal-app profile
  at all. **This does not extend to per-project binstubs** (the PATH launcher
  scripts a registered project resolves to, e.g. `my-project` /
  `my-project.cmd`/`.ps1`): deploying, repairing, and reasoning about those
  remains squarely agent-worktrees' own responsibility — a different, unrelated
  artifact from a Terminal Fragment's WT/Tabby profile entry, and not part of
  this relocation.
- **Not a universal session host.** Copilot CLI, ACP, SDK, App, and third-party
  rigs retain their own hosting and interaction semantics.
- **Not a home for a provider-specific config union.** agent-worktrees does not
  carry a typed "session backend" field set with one branch per hosting
  technology (e.g. Mux fields beside AHP fields in the same record or config
  schema). Each execution leg it records is a provider id plus an opaque,
  provider-owned blob; the mechanics that establish and present a session —
  including the Copilot Driver's Session Host and mux wrapping —
  live outside agent-worktrees entirely.
- **Not the handoff transport.** It records lineage, head transitions, and
  durable responsibility; context transfer and live cutover are orchestrated
  above it through the selected execution host.
- **Not a transcript or event warehouse.** The worktree record remains bounded
  and objective-facing. Rich conversation history belongs to the session host or
  session archive.
- **Not the presentation host.** It contributes worktree semantics but does not
  render the operator experience.
- **Not a second background service.** The periodic freshness sweep and
  operation-triggered recomputation extend the existing resident accelerator
  (already required to exist as a single process per host); they do not
  introduce a second daemon.
- **Not a specification.** This vision fixes ownership boundaries and durable
  guarantees, not schemas, commands, endpoints, file layouts, or provider APIs.

## See Also

- Child vision: [Pull requests](pull-requests/README.md) - provider-neutral publication and review capability.
- Child vision: [Status-monitor singleton](status-monitor-singleton/README.md) - lifecycle exclusivity and bounded serving coverage.
- Child vision: [Continuous reclamation](continuous-reclamation/README.md) - safe cross-repository collection without accumulating manual recovery work.
- Child vision: [Worktree data](worktree-data/README.md) - predictable discovery and data retention independent of checkout disposal.
- Parent vision: [agent-fabric](../../agent-fabric/README.md)
- Cross-cutting sibling:
  [session-hosting](../../session-hosting/README.md) — pluggable ownership of
  user-interactive and headless Copilot execution.
- Presentation sibling: [picker](../../picker/README.md)
- Execution provider: [Copilot Driver](../agent-remote-driver/README.md)
- Coordination sibling:
  [plugins/agent-bridge](../agent-bridge/README.md)
- Reality docs: the agent-worktrees plugin `docs/`,
  [`docs/patterns/context-handoff-lifecycle.md`](../../../docs/patterns/context-handoff-lifecycle.md)
  (the ownership/retirement invariants this vision's head-succession guarantee
  generalizes)

## Provenance

- **2026-10-06 — Inception.** The
  [*status-monitor singleton correctness*](status-monitor-singleton/README.md)
  child specializes the healthy steady-state singleton into one standard
  for cold start, muxless/superseded-runtime replacement, restart and
  promotion/cutover. PR #5412 and issues #5453 / #5512 ground that distinction;
  the [effort Journal](../../../efforts/active/status-monitor-singleton-correctness/README.md#journal)
  preserves its planning history.
- **2026-10-08** — Reconciled account-catalog versus repository-routing
  ownership, scoped operation credentials, and explicit identity failure
  distinct from ambient consent. Preserved independent Copilot inference
  identity and the existing shared-auth correction boundary.

- **2026-09-26** — Refined *The resident daemon as the authoritative
  live-state database* and *no-writer-bypasses-the-daemon* to resolve three
  open questions the prior same-day entry below left for operator input:
  (1) a write with no daemon reachable runs the identical write
  implementation directly, in-process (never a forked second
  implementation), with the bypass always explicitly logged — not the
  read-only-only degrade the prior entry had speculatively asserted; (2)
  the daemon's authority is strictly **per-host**, matching *Derived
  status*'s existing "exactly one per host" guarantee — a different
  machine's worktree is reached through *that* machine's own
  `agent-worktrees` CLI, which talks to its own local daemon, never a
  direct cross-host daemon protocol; (3) sequencing against concurrent
  effort work is tracked in the `agent-worktrees-authoritative-daemon`
  effort's own Context, not the vision. Operator answers captured verbatim
  in that effort's Journal.
- **2026-09-26** — Added *The resident daemon as the authoritative
  live-state database* (Concepts & Components), *daemon-mediated-write-
  authority* and *single-write-path-across-plugins* (Features), and
  *no-writer-bypasses-the-daemon*, *durable-files-are-persistence-not-a-
  side-door*, and *direct-read-is-a-degrade-not-a-peer* (Behaviors) —
  asserting the deliberate long-term reversal of *Derived status*'s "never
  a second writer" and *external-status-consumer-contract*'s "warmth, not
  truth": both are marked as this vision's already-landed Phase 1, not its
  ceiling. Mined from an operator directive after diagnosing
  copilot-extensions#3751 (the resident status-monitor pinning ~80-85% CPU
  from an uncached, fleet-wide YAML reparse) and a session survey of every
  sibling plugin's `agent_worktrees.tracking` usage that found only
  read-only accessors today (`load_record_by_id`, `find_worktree_id_by_cwd`,
  `find_worktree_id_by_session`) — no unauthorized direct writer yet exists,
  but nothing durable prevented one from appearing. The operator's own
  framing: "the first vision pass was just getting the daemon to exist and
  get callers using it" (the accelerator effort, read-only); the long-term
  goal is an authoritative in-memory database for live state, carefully
  wrapped by CLI commands and the daemon, with the durable YAML record
  demoted to the daemon's own persistence rather than a second write
  surface any command or sibling plugin could still reach around it. A
  dedicated follow-on effort (design-first, mirroring how the accelerator
  itself was run) is expected to carry this from asserted vision to landed
  code.
- **2026-09-25** — Renamed the *terminal-app profile owner* Non-Goal to
  *Terminal Fragment owner* and added an explicit carve-out: per-project
  binstub deployment/repair (the PATH launcher scripts a registered project
  resolves to) is a different, unrelated artifact from a Terminal Fragment's
  WT/Tabby profile entry and is **not** part of this relocation — it remains
  agent-worktrees' own responsibility. Operator direction while landing Phase
  3e Step 6 (copilot-extensions#3390): the code-level cutover (deleting
  agent-worktrees' `profiles`/`terminal-fragment` CLI verbs) surfaced real
  ambiguity between "terminal handling of every kind" (the prior wording) and
  the still-owned `repair --binstubs` surface, so the vision is tightened to
  match the intended, narrower boundary before the remaining fallout (a
  broken `install.ps1` local fallback, and a separate `worktree-manager`
  repo still calling the removed CLI verbs) is resolved.
- **2026-09-23** — Added the Non-Goals *terminal-app profile owner* bullet.
  Operator direction while scoping copilot-extensions#3360 (retiring the
  Worktree Manager's in-process `_engine_runtime.py` boundary): terminal
  handling of every kind — not just Mux/PSMux presentation and the AHP
  backend (already relocating per #2062) but also the machine-local
  terminal-**profile** selection model (`profiles.py`) and its mirroring
  into real terminal-app fragments (`terminal_fragment.py`), today still
  agent-worktrees' own `profiles`/`terminal-fragment`/`repair` CLI verbs —
  is leaving this plugin for the Worktree Manager control-plane, in phases,
  the same way `agent-worktrees update` is expected to eventually become
  `worktree-manager update`. See the mirrored provenance entry in
  [`visions/installer`](../../installer/README.md) for the control-plane
  side of this relocation, and the `worktree-manager-control-plane` effort's
  Phase 3e for the tracked, ordered plan.
- **2026-09-20** — Added *external-status-consumer-contract* (Features),
  *force-refresh-is-opt-in-not-implicit* and *a-full-health-check-leaves-
  nothing-stale* (Behaviors). Mined from an operator directive during the
  `agent-dispatch-tasks-pane-ux-overhaul` effort's Phase 8 design pass: a
  worktree-status card (or any other external status consumer) needs a
  fast, coalesced read against the resident accelerator's own tracked
  state — worktree/session mapping, session lineage and lifecycle event
  history, last-known liveness, last-known git state, and the claims graph
  — never its own independent git/session polling on a hot per-render
  path. This is the same *warmth, not truth* accelerator already
  established elsewhere in this vision (*Derived status*) and in
  `docs/patterns/work-coalescing-singleton.md`: an unreachable accelerator
  falls back to *Derived status*'s existing direct-computation path only
  for a consumer that can actually perform that computation itself (an
  in-process agent-worktrees caller); a separate-plugin consumer with no
  access to that logic reports the affected facts as stale/unknown instead,
  never silently recomputing or blocking. Force-refresh exists, but
  strictly at explicit user or agent discretion (queued to coalesce
  concurrent requests, never triggered by an ordinary read just to
  function); a full health/consistency pass is expected to leave every
  successfully-observed fact fresh, without overriding the existing
  observation-loss/unconfirmed-marker discipline. Message/conversation
  history is explicitly excluded (reaffirming the existing *Not a
  transcript or event warehouse* non-goal) — a consumer pulls recent
  messages on demand from whichever session host owns that session
  instead (e.g. agent-bridge for a bridge-hosted one; CLI/mux, ACP, SDK,
  and third-party hosts are peers, not a single fixed source).
- **2026-09-20** — Added *Post-finalization archival* (Concepts & Components),
  *registered-by-default-listing* (Features), and
  *archival-is-a-terminus-not-a-deletion* (Behaviors): a reaped, unpaired
  worktree's tracking record is currently deleted outright
  (`retire_record`), leaving nothing for a consumer to answer "what
  happened here" beyond hand-reconstructing from an archived session corpus
  elsewhere. Mined from an operator directive during the `private-downstream-repo`
  `session-worktree-archive-linkout` effort's Phase 2b: agent-worktrees
  should itself be the durable authority for a worktree's post-life
  identity (a new **archived** state, strictly after finalized), every
  listing surface should default to the registered (non-archived) set, and
  a consumer (agent-bridge) should mirror that default rather than
  inventing its own archival reconstruction.
- **2026-09-15** — Refined *Derived status* into a decomposed sub-state model:
  a fixed set of independently named facts (checkpoint activity,
  upstream-containment, dirtiness, open claims, pending handoff), freshness
  actively and continuously maintained by the resident accelerator (a
  periodic sweep plus operation-triggered recomputation) rather than trusted
  from whichever caller's own request happened to pass a fetch flag, and
  unconfirmed facts marked individually rather than each spawning a separate
  whole state. Mined from an operator observation that every worktree read as
  `MERGED`, never `FINAL`, because the closure descriptor's freshness signal
  was scoped to a single call's own fetch rather than to the repo-wide
  remote-tracking refs every sibling worktree actually shares — refined via
  discussion into treating uncertainty as a per-fact marker instead of a
  parallel state space, and freshness as an actively pursued, resident-owned
  property instead of a passively hoped-for one.
- **2026-09-14** — Added *pull-request capability* (Concepts & Components),
  linking a new child leaf vision,
  [`pull-requests`](pull-requests/README.md), that generalizes the PR concept
  beyond "a claimed resource on the worktree's ledger" into its own
  provider-neutral capability (author+reviewer symmetric, foreign-repo
  addressable, mock-provider verifiable). Mined from a live private-downstream
  clean-room finding: a scenario-eval correctly reported BLOCKED for "no PR
  available" rather than fabricate a review, surfacing that reviewer-side PR
  operations, foreign-repo addressing, and a conformance-verified mock
  provider have no first-class home today.
- **2026-09-12** — Added *related-repo relationship and contribution posture*
  (Concepts & Components), *auto-discovered-contribution-posture* and
  *ambient-cross-repo-contribution-guidance* (Features), and
  *contribution-posture-degrades-honestly* (Behaviors). Mined from an operator
  observation that a project relating to several external repos had drifted
  into hand-curating a second, parallel catalog of those repos' contribution
  rules alongside agent-worktrees' own related-repo index — duplicating facts
  a target repo already publishes about itself, and going stale as those rules
  changed. Filed as
  [#2562](https://github.com/ThomasMichon/copilot-extensions/issues/2562).
- **2026-09-11** — Added *finalization-is-reversible-under-live-resume* after
  a live-reproduced defect: an actively resumed worktree (session count 2,
  resume count 6, still hosting the current session) was marked finalized —
  apparently by a stale or premature completion signal, not by any deliberate
  operator action — and this then blocked the same live session from creating
  a new child worktree ("creator ownership is frozen"), with no supported
  reversal short of abandoning the worktree entirely. The finalized state was
  otherwise transparent: reads, writes, and resumption all still worked. Filed
  as [#2467](https://github.com/ThomasMichon/copilot-extensions/issues/2467).
- **2026-09-09** — Strengthened "Derived status" from an optional accelerator
  to an explicit thin-client/ref-counted-subscriber expectation: an ordinary
  reader (CLI invocation or Picker), not only a session-lifecycle hook, should
  reach a reachable resident accelerator rather than independently recompute,
  boot one on demand when absent, and let the accelerator's own lifetime be
  governed by subscriber count plus a bounded linger. Direct computation
  remains the correct degrade path, never the steady-state target. Mined from
  a live-reproduced race: two independently-launched agent-worktrees
  invocations recomputing the same project's classification concurrently,
  racing each other, with no shared accelerator either could have deferred to.
- **2026-09-04** — Reframed agent-worktrees around durable worktree-lifetime
  agency state rather than Copilot process ownership. The revision separates
  repository/worktree identity, claims, relationships, status, and completion
  from the interchangeable technologies that host an interactive agent. It was
  mined from the requirement that the same agency model work across multiplexed
  Copilot CLI, plain CLI, ACP, SDK, graphical, and third-party hosting rigs.
