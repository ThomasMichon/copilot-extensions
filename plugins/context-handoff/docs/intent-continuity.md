# Durable Goal and steer continuity

The extension records root operator `user.message` inputs and peer-origin
candidate steers into immutable local records at receipt. Skill loads, child
instructions, system/plugin messages and bridge notify/status-check envelopes
are excluded; peer provenance is retained and never becomes operator authority.
Bridge prompt envelopes are conservatively retained as candidate significant
steers; this is origin classification, not authentication or semantic approval.

## Scope and persistence

The corpus lives under `~/.copilot/context-handoff/intent/<scope>/`, outside
the checkout and session folder. Linked worktrees use the canonical Git worktree
root and metadata incarnation, preserving accumulated history across sessions.
Anchor checkouts additionally key storage by the native session identity.
Independent anchor sessions never capture into or automatically recover from
one another's corpus, including the old shared anchor corpus. The same anchor
session retains its own history across reset, compaction and reconnect.
Git-file checkouts without linked-worktree metadata, such as separate Git
directories, are anchors too. Standalone use keys the canonical working directory.
A single optional, non-provisioning binding lookup after extension join keeps
bare resumes on their continuing worktree instead of the shell's home directory.
When session identity arrives late, the next receipt/read/lifecycle boundary
performs that lookup once and moves only still-provisional pending inputs into
the resolved scope. Automatic replay and Goal discovery wait for identity;
known captured inputs are never rebound.
Records retain exact prompt text, source, session/event identity and timestamps.
Ordering uses event time, then receipt time/order and a stable identity tie-break;
concurrent sessions with indistinguishable timestamps have no claimed causal
order. Exact event retries deduplicate; conflicting identities refuse visibly.
If a host omits event IDs, a generated identity preserves repeated genuine
prompts rather than guessing duplicates; redelivery dedup is then unqualified.
Writes fsync the file then atomically link it into place without replacing an
existing record. POSIX also syncs the containing directory; Windows does not
claim power-loss-proof directory barriers. Unsupported filesystems report
failure instead of silently switching to session-only storage.

## Reconstruction and paging

After startup/reconnect, the first root input/tool activity supplies current
intent through a system-origin immediate message, without starting an idle turn
merely because an extension loaded. Root `session.context_cleared` and successful
root compaction also supply it. Native pressure deferral does not disable this
path. `mode: off` suppresses automatic replay, while local receipt capture and
explicit facts/reads remain available.
Config loading and live reload follow the resolved continuing worktree, not the
extension launch directory. Queued replay rechecks its worktree after awaited
discovery and discards stale-scope data. Failed sends rearm on later root activity
without changing retained records.
Handoff generation and consumption include current corpus and Goal references.
Emergency drafting uses only cached, scope-local corpus/source pointers before
storing the baton: current Goal and corpus freshness are explicitly unqualified,
and later retained inputs may be absent from the cached page. It never performs
optional Goal discovery on that last-chance pre-store path.
With an active worktree effort binding, Goal is read fresh
from the resolved effort home; legacy Guiding Intent is explicitly labelled.
Anchor recovery does not consult the anchor-wide effort binding: its goal
excerpt comes only from that session's own captured operator input. Native
checkpoints remain owned by the host and are not copied between sessions.
For external-state pairs, that home is the owning knowledge worktree, not its
registered anchor checkout. Stale bindings retain their source pointer and
failure state instead of masquerading as absent bindings.
Missing optional worktree tooling never installs it or invents a binding.
History intentionally spans successive sessions in the same continuing
linked worktree, not only the current session; rereading it does not reactivate old
objectives.

### Explicit anchor startup references

Only when the user explicitly requests a prior-session link at startup, invoke
the selected payload's CLI:

```text
node handoff-cli.mjs reference-session --prior-session <prior-id> --session-id <current-id> --startup-reference --json
```

`--startup-reference` attests that startup request; it is not authorization
inferred by the tool. A new reference is accepted only before the session has
more than one captured input. Exact retries are idempotent. At most eight
references are retained, and linking a session to itself is refused.
Admission and publication share an exclusive per-session lock. A concurrent
writer receives `intent-reference-admission-busy` and can retry the same request.
An interrupted writer's lock is not reclaimed by age or guessed liveness; it
can block new optional links until the owner recovers it, not current-session
capture or recovery. Unavailable optional reference metadata is reported
separately and does not hide an intact current-session corpus.
The record contains only the prior session ID and `purpose: reference-only`.
It does not read or import the prior goal, corpus, effort or handoff. Recovery
lists the pointer for optional on-demand ramp-up, never as an inherited goal.
No prior session is linked by default. This command applies to anchors, not
linked worktrees, whose existing history remains unchanged.

Existing shared-anchor snapshots remain intact and can be read by explicitly
requesting their exact pinned snapshot through `read_intent_corpus` or
`intent-page`. That compatibility read never adds them to automatic recovery.
No stored record, snapshot or handoff is migrated or deleted.

## Bounded recovery outline

Snapshots pin all record hashes. Automatic recovery supplies an outline of at
most 4,096 UTF-8 bytes (plus the short event wrapper), not a corpus page. It
starts with one goal paragraph of at most 512 bytes, labelled as a source
excerpt. Without a canonical Goal, an original operator-request excerpt from a
fresh single-input current session stays neutral (telling the agent to follow
the full current request and standard charter/safety gates rather than emitting
alarmist authorization boilerplate); when prior-session or multi-turn retained
inputs exist, the outline notes that prior or later inputs may amend or cancel
it; and when capture or Goal discovery is degraded (`cached-unqualified`,
`unavailable`, `incomplete`, `unqualified`, or `oversized`), the excerpt stays
explicitly unqualified as the current goal. Short limits/holds, live obligations
and one next action follow, then source pointers with one-line descriptions.
An effort can supply those short lines through `Authorization Evidence & Limits`
(or `Scope Approvals`), `Outstanding Background Flows & External State`, and
`Next Action` sections. Missing summaries are never overstated as confirmed
absences of holds; shortened lines are not substitutes for the source approval
or completion gate.
Single-line locators preserve whitespace exactly. Locators that exceed the
display budget or contain line breaks use an explicit-facts marker, not a
modified or truncated path. Explicit facts retain the exact locators.

Read only the sources needed for the current next step. There is no full-history
reread prerequisite. Explicit facts retain the first bounded page; call
`read_intent_corpus` with its snapshot and optional record/offset cursor for
relevant exact text, following `next` only as needed. A long individual prompt
is split without discarding characters.
Each default page fits 12,000 UTF-8 bytes of compact serialized JSON, including
provenance, offsets and escaping; many short steers therefore page too.
An unchanged corpus reuses its immutable snapshot without another write.
Snapshots remain readable for in-flight readers and durable handoff pointers;
there is no automatic garbage collection or retention cap. Storage use therefore
grows with captured history and distinct boundary snapshots.
Without extension tools, the payload-local `handoff-cli.mjs facts --json`
returns the same local corpus/Goal pointers and first page; use
`handoff-cli.mjs intent-page --snapshot <id> --record <n> --offset <n> --json`
for continuation pages from that same working directory. This read-only
fallback does not retroactively capture prompts missed by an absent extension.
Oversized current or legacy intent keeps a canonical file pointer for bounded direct reading, not
a shortened replacement. Corpus inputs are historical evidence: research each
against current source, completed work, supersession, original approvals and
current holds before acting. No captured prompt grants permission or executes
an effect.

## Limits and privacy

Capture uses local synchronous file commits after extension readiness, with no
per-prompt CLI, network request or transcript crawl. Failures are visible and
retain exact pending input in the running observer for lifecycle retry; a crash
before a failed input commits cannot be claimed durable. These tests qualify
registered event/SDK-fixture behavior, not native-host scheduling or model
semantic reading. Event observation cannot intercept the host before its model
turn, enforce that the model read every page, or recover prompts missed while
the extension was absent. Host acceptance and end-to-end live qualification
must be reported separately. Records contain potentially sensitive prompt
content; they are local, created with restrictive permissions where supported,
not indexed/uploaded/committed, and have no automatic deletion policy.

## See Also

- [Context Handoff](../README.md)
- [Continuation procedure](../skills/context-handoff/SKILL.md)
