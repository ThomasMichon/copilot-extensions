# Cold-Spawn Hygiene — Session-Start Hooks & Extensions

- **Slug:** `cold-spawn-hygiene`
- **Repo:** copilot-extensions
- **Branch(es):** `effort/cold-spawn-hygiene`
- **Created:** 2026-09-21
- **Status:** Active <!-- Draft | Active | Blocked | Done -->
- **Umbrella issue:** a downstream tracker entry (facility Gitea; this repo's own
  issue-linking convention doesn't apply cross-repo — see Context)
- **Sub-issues:** _none yet — file per-phase as scope firms up_

## Guiding Intent

Reduce the number and cost of Windows process spawns triggered by plugin
hooks and extensions at session start. This does not aim to fix the
Windows-only extension-host `ready-timeout` race directly (the downstream ready-timeout report
— that race is inside the CLI host's own process, outside this repo) — it
aims to reduce the facility's own contribution to concurrent process-creation
load at the exact moment that race is decided, on the theory (not yet
proven) that fewer simultaneous cold spawns means less contention for
whatever margin the host's fixed timeout allows.

## Participants

Single-repo, single-agent effort for now — no cross-machine dispatch.

## Context

- **Origin:** a live investigation into the downstream ready-timeout race (Windows-only
  `ready-timeout` mass-reload/never-loaded extension race) led to empirical
  process-spawn diagnostics on a Windows facility machine, which surfaced two
  independently un-optimized flows:
  - **Extensions:** one `node.exe` per enabled plugin extension, batch
    -launched at session start. ~67ms cold-start measured for a representative
    workload.
  - **Hooks:** `hooks.json`'s `"type": "command"` contract mandates an inline
    `"powershell"`/`"bash"` script body per declared hook entry; the host
    spawns a fresh `powershell.exe` (~210ms measured) or `pwsh.exe` (~290ms)
    per entry. Several plugins declare 2+ `sessionStart` entries each.
    `agent-worktrees` additionally spawns a second cold interpreter
    (`python.exe` running `hook_client.py`) from inside that already-heavy
    `powershell.exe` process — though that script is itself a thin, already
    -correct dispatcher to a warm daemon per `work-coalescing-singleton`, so
    the avoidable cost is the process hop, not redundant computation.
  - A synthetic concurrency test showed Windows `CreateProcess` tail latency
    spikes non-linearly under concurrent load: one 5-way simultaneous batch
    hit 282ms vs. a 60-110ms typical range, with in-process logic staying
    flat at ~4ms regardless.
- **New pattern doc:** [`docs/patterns/cold-spawn-latency-budget.md`](../../docs/patterns/cold-spawn-latency-budget.md)
  captures the measured numbers and the standard approach this effort
  implements. Read it before touching any phase below.
- **Prior art this builds on:** [`docs/patterns/work-coalescing-singleton.md`](../../docs/patterns/work-coalescing-singleton.md)
  (the warm-daemon dispatch shape, already implemented for agent-worktrees'
  classify/list accelerator and agent-mcp's multiplexer) and the completed
  `efforts/2026/09/13 plugin-process-hygiene/README.md` effort this
  generalizes to the session-start launch batch specifically.
- **Cross-repo issue note:** this repo's `planning-efforts` skill states
  "only issues in *this* repo may directly link effort files in this repo."
  The facility (private-downstream-repo monorepo) that operates this machine files all
  tracking issues in its own Gitea instance regardless of which repo the code
  lives in (its `file-issue` skill's Gitea-only filing policy) — so the
  umbrella issue for this effort lives in a downstream tracker, referenced by name/
  URL rather than a direct in-repo link. Sub-issues, if filed, follow the same
  convention.

## Request

Operator (in a facility Copilot CLI session investigating the downstream ready-timeout race):
> "What seems the most-optimum way to define our hooks and extensions? Stick
> with JS until we feel compelled to hand off to python?"

Followed by, after the diagnostic answer:
> "Yes, do that [write it up], then let's get an effort going to make
> improvements based on these ideas."

## Plan

### Phase 1 — Audit current hook/extension footprint
- [ ] Enumerate every enabled plugin's `hooks.json`: count declared entries
      per event (`sessionStart`/`preToolUse`/`postToolUse`/`sessionEnd`),
      and classify each entry's body as (a) trivial/inline-only work, (b) a
      dispatcher to an existing warm daemon (`work-coalescing-singleton`
      consumer), or (c) real cold work with no daemon path today.
- [ ] Confirm which plugins' extensions currently do any work before
      signaling `ready` (candidates for the "optimize time-to-ready" lever in
      the new pattern doc) — start with agent-bridge, the one plugin already
      flagged for this in #3098.
- [ ] Produce a short table (plugin, event, entry count, classification) as
      the baseline this effort measures improvement against.

### Phase 2 — Merge safe sibling hook entries
- [ ] _(Steered 2026-12-04 — superseded for marketplace `sessionStart` hooks)_
      Marketplace-wide `sessionStart` consolidation (`#15387`, `#15405`,
      `#15412`, `#15420`, `#15423`) retired the per-plugin `bootstrap-check`,
      `register-*`, and `write-session-guidance` hooks into one consolidated
      `agent-worktrees` `sessionStart` pass (32 -> 1). Do **not** design around
      or re-introduce per-plugin `sessionStart` entries; instead, verify that
      no marketplace plugin adds a standalone `sessionStart` entry and focus
      any remaining sibling-entry merges on non-`sessionStart` events
      (`preToolUse`, `postToolUse`, `sessionEnd`) and consumer hooks.
- [ ] Re-measure per-session hook spawn count across the consolidated
      `sessionStart` pass and remaining `preToolUse`/`postToolUse`/`sessionEnd`
      hooks (confirming `sessionEnd` stays within the host's 1.5 s shutdown
      ceiling and binstub runtime stays `<= 1.0 s`).

### Phase 3 — Native wire-protocol client prototype
- [ ] Prototype a PowerShell (and bash) client for `hook_ipc.py`'s existing
      wire protocol, scoped to the "check for a warm daemon, dispatch, else
      report unavailable" path `hook_client.py` implements today.
- [ ] Compare cold-spawn cost: `powershell.exe` (mandatory) → `python.exe`
      (`hook_client.py`) → warm daemon, vs. `powershell.exe` (mandatory) →
      warm daemon directly, no `python.exe` hop.
- [ ] If the native client proves out, apply it to `agent-worktrees`' hooks
      first (the one confirmed two-hop consumer today); preserve
      `work-coalescing-singleton`'s invariants exactly (bounded wait, correct
      inline fallback) — do not regress correctness for latency.

### Phase 4 — Re-measure and report
- [ ] Re-run the Phase 1 audit and the original diagnostic harness after
      Phases 2-3 land; quantify the reduction in per-session cold-spawn count
      and total wall-clock at session start.
- [ ] If facility tooling allows correlating session-start spawn load against
      `ready-timeout` frequency over time, report that correlation on
      the downstream ready-timeout report — but do not claim this effort fixes that host-side race unless
      that correlation is actually observed; the host-side race is a
      separate, unconfirmed causal link.

## Validation Plan

- [ ] Phase 1's audit table is checked into this effort (or a linked sub-doc)
      and cited by later phases — no phase proceeds on an unverified count.
- [ ] Each hook merge (Phase 2) keeps existing plugin test suites green
      (`tools/run-plugin-tests.py <plugin>`) and is validated by a live
      session-start check that the merged hook still produces the same
      observable effect (e.g. `instructions/<plugin>/*.instructions.md`
      still gets written) as the two separate entries did.
- [ ] The native client prototype (Phase 3) is validated against
      `work-coalescing-singleton`'s own adversarial scenarios where
      applicable (absent-daemon, daemon-dies-mid-request) — a faster hop that
      loses the correct-fallback guarantee is a regression, not an
      improvement.
- [ ] Phase 4's before/after numbers are captured from the same machine/CLI
      version pairing where possible, to keep the comparison meaningful.

## Proposal

**Vision-alignment steering (2026-12-04, `#15438`):** Align remaining work with
[`visions/plugin-services/README.md`](../../../visions/plugin-services/README.md)
(`consolidated-session-hooks-and-batched-discovery`,
`proportionate-cooperation-safeguards`) and the updated
[`docs/patterns/cold-spawn-latency-budget.md`](../../../docs/patterns/cold-spawn-latency-budget.md):

1. Marketplace `sessionStart` hooks have already consolidated from 32 to 1
   (`#15387`, `#15405`, `#15412`, `#15420`, `#15423`). Do not re-scope Phase 2
   around merging per-plugin `sessionStart` entries; enforce the single-pass
   `sessionStart` invariant instead.
2. Focus Phase 1, Phase 3, and Phase 4 on the remaining cold-spawn surface:
   eliminating multi-hop shell wrapper chains (`cmd -> conhost -> pwsh ->
   python`) on the consolidated `sessionStart` pass and hot-path
   `preToolUse`/`postToolUse`/`sessionEnd` hooks (preferring warm local IPC or
   direct invocation and respecting the host's 1.5 s `sessionEnd` shutdown
   ceiling), plus minimizing work before `ready` in concurrent `node.exe`
   extension launches.
3. Preserve `work-coalescing-singleton` fallback correctness without holding
   shared-data locks across subprocesses or I/O.

_Pending Phase 1's updated post-consolidation audit table before selecting
Phase 3 implementation slices._

## Journal

### 2026-12-04 — Vision alignment steering (`#15438`)
- Steered Phase 2 and Proposal after the 32 -> 1 marketplace `sessionStart`
  consolidation (`#15387`–`#15423`) and `#15438`'s vision/pattern updates
  (`consolidated-session-hooks-and-batched-discovery`,
  `proportionate-cooperation-safeguards`, `cold-spawn-latency-budget.md`).
- Original Phase 2 assumed plugins still shipped multiple independent
  `sessionStart` entries (`context-handoff`, `agent-machines`, `agent-bridge`).
  Remaining cold-spawn work now targets the single consolidated `sessionStart`
  pass, hot-path `preToolUse`/`postToolUse`/`sessionEnd` wrapper hops (within
  the 1.5 s `sessionEnd` budget), and extension `ready` latency.

### 2026-09-21 — Kickoff
- Effort created directly off the downstream tracker investigation and the
  operator's explicit ask to turn the resulting diagnostics into planned
  work. Umbrella tracker filed as the downstream tracker. New pattern doc
  `docs/patterns/cold-spawn-latency-budget.md` written and indexed in
  `docs/patterns/README.md` in the same change.
- Scope deliberately kept to the session-start hook/extension launch batch —
  the narrower cross-version-runtime-consolidation idea (a separate downstream tracker)
  is related but not required for this effort's phases and is left as its
  own separate thread.
