# SessionStart Static/Dynamic Content Conformance

- **Slug:** `sessionstart-static-dynamic-conformance`
- **Repo:** copilot-extensions (primary) + private-downstream-repo (consumer-side audit)
- **Branch(es):** `worktree/atlas-core-win-20260906-234309-1aa0`
- **Created:** 2026-09-08
- **Status:** Superseded (retired paradigm — see `docs/COMPATIBILITY.md` and #16260)
- **Vision:** vision-closing on the `session-scoped-dynamic-guidance` pattern
  (`docs/patterns/session-scoped-dynamic-guidance.md`) and the harness-guidance
  intent it codifies: hookless-safe, budget-bounded, provenance-locked ambient
  guidance. This effort enforces a rule the pattern already implies but never
  mechanically checks.
- **Umbrella issue:** ThomasMichon/copilot-extensions#2256
- **Related work:** successor/sibling of the now-archived
  `custom-context-aggregator-retirement` (copilot-extensions, still **Active**
  with 2 remaining launch-path validation items — see correction note in the
  Journal below) and `copilot-context-injection-decontamination` (private-downstream-repo,
  private, archived Done) effort pair, which established the static-pointer +
  exact-session-guidance-file baseline this effort now audits for actual
  conformance.

## Guiding Intent

The `session-scoped-dynamic-guidance` pattern says a plugin's ambient guidance
should split into **two** pieces: a checked-in static instruction file
(reviewed once, versioned, provenance-locked) plus a `sessionStart` hook that
supplies **only the facts that cannot be known until the session exists** —
the session/repo/cwd-specific state. The prior decontamination effort proved
the pattern's *shape* is correct and retired the old custom aggregator, but it
never mechanically verified that every plugin's `sessionStart` hook actually
**obeys** the split. It checked hook *output-freedom classification*, budget,
and lock provenance — not whether a hook's live-emitted text is itself static
prose that should have been a checked-in file instead.

This effort closes that gap: sweep every plugin's `sessionStart` hook (and any
sibling hook that emits `additionalContext`), classify each emitted
line/paragraph/field as **STATIC** (identical text regardless of session,
cwd, repo, or worktree state) or **DYNAMIC** (a fact that genuinely varies —
current worktree id, active effort binding, related-repo resolution, resolved
binary path, etc.), and correct any hook found emitting static content on a
recurring basis. The target end state, per plugin: the hook's `additionalContext`
payload contains **only** dynamic facts plus the minimal explanatory
header/sub-text needed to frame them (e.g. "State-root: X" or a JSON schema
label) — never restatable prose, command syntax, or policy that could instead
live in a static, checked-in `instructions/*.instructions.md` file.

## Coordination

The [#3947 size-policy intake](context-size-policy-acceptance.md) retains its
existing class/diagnostic/safety contract under these same owners.

The [inherited history, framing, catalog and reference intake](inherited-guidance-acceptance.md)
proposes direct current-home receiving for #907/#2221/#2396 source conformance/
#2523. Historical #2256 remains CLOSED/COMPLETED under its accepted audit
scope; this Active home and existing owners retain the unfinished outcomes.
Preserve the independent OPEN #2173 delivery lane and #1508/#1096 custody.
Reviewed merge and whole current-home/appendix readback precede campaign
gap resolution; no issue reopening, implementation or owner transfer follows.

The same [appendix's separate #1038 Windows tail](inherited-guidance-acceptance.md#1038---retained-windows-focus-guidance-failure-and-qualification-tail)
proposes the six remaining original native failure/qualification clauses.
The four earlier lanes are actually received through #15415; this new tail
remains pending reviewed merge and whole readback. Preserve exact test cases,
current writer/technical safety, existing native owners and original bounds;
no Windows execution, policy change or whole-audit completion follows.

The proposed finite #11239 guidance-floor and separate #11240 writer/
interpreter lanes below remain with the existing Worktrees startup,
exact-session guidance, runtime/interpreter, launch/write-claim, fixture and
source/resource owners. They qualify truthful dynamic-fact delivery without
moving standing policy back into hooks or reviving aggregation. Preserve
all incumbent classification, platform and consumer acceptance.

Ordinary review must deliver every applicable P11239/V11239/G11239 and
P11240/V11240/G11240 clause plus this Coordination and dated Journal.
Keep both sources OPEN during the proposal; current permitted whole
receiving/source/custody readback precedes separate source-specific tracking
judgments. No implementation appointment, generic ACK, hook execution,
runtime repair, rollout or source/resource transfer follows.

## Context

This surfaced mid-session while closing the `copilot-context-injection-decontamination`
effort (private-downstream-repo). Investigating "what happened to the worktree-conduct
instructions file" turned up a concrete counter-example:

- `agent-worktrees`'s `worktree-conduct.md` and `account-conduct.md`
  (`plugins/agent-worktrees/scripts/conduct/*.md`) are **100% static text** —
  literal command names (`agent-worktrees status`, `agent-worktrees finalize`,
  `agent-worktrees repos gh`), no placeholders, no session-specific
  substitution anywhere in either file.
- Yet both are delivered through the live `session-conduct` `sessionStart`
  hook (`agent_worktrees/conduct.py`, invoked via `hook_client.py sessionStart`)
  as `additionalContext`, re-emitted on **every single session**, rather than
  checked in as a static instructions projection the way `ai-attribution` and
  (per its own `session-context.json`, `sessionStart.context: "none"`)
  `agent-worktrees`'s own compatibility manifest already claim to prefer.
- The hook *does* legitimately inject real dynamic facts alongside those
  fragments — `AW_CONDUCT_DEFINITION` (state-root definition),
  `AW_CONDUCT_RELATED` (cross-repo related-guidance resolution), and
  `AW_CONDUCT_HISTORY` (this worktree's effort binding / succession chain) —
  but the static prose rides along with them for no architectural reason; it
  was migrated to the hook (per `dotfiles#1054`/`dotfiles#1053`) specifically to keep
  the *dynamic* additions fresh, and the static half came along by omission,
  not by design.
- By contrast, `plugins/agent-worktrees/scripts/emit-command-catalog.{sh,ps1}`
  is the pattern working *correctly*: it emits **only** a tiny JSON envelope
  resolving the live `argv[0]` path for the installed binary — nothing else —
  because that path genuinely cannot be known statically (it depends on the
  local install layout).

Given the marketplace has at least 19 plugins with a `hooks.json` +
`session-context.json` pair (`agent-bridge`, `agent-codespaces`,
`agent-containers`, `agent-dispatch`, `agent-index`, `agent-logger`,
`agent-machines`, `agent-mcp`, `agent-ssh`, `agent-vault`, `agent-worktrees`,
`ai-attribution`, `budget-guidance`, `context-handoff`,
`copilot-extensions-harness`, `customizing-copilot`, `delegation-guidance`,
`efforts`, `harness-knowledge`, `visions`, `wsl-setup` — some without hooks;
exact roster to be confirmed in Phase 0), the `agent-worktrees` conduct case is
unlikely to be the only instance. `ai-attribution` was spot-checked in this
same session and is clean (`sessionStart.context: "none"`, no
`additionalContext` emission at all — everything lives in its checked-in
`publication-safety.instructions.md` / `session-guidance.instructions.md`
projections).

The `customizing-copilot` skill's `reviewing-customizations` skill already
carries the methodology for this class of audit
(`session-guidance-conformance.md` runbook, **Mode B: Conform a Plugin
Suite**) — this effort is the first full execution of Mode B across the
*entire* marketplace roster, not just the plugins the decontamination effort
touched directly.

## Request

Operator's verbatim ask (this session):

> Do thorough sweeps for all sessionStart hooks and their injected contexts,
> and analyze how static vs dyanmic any part is. Static parts get checked in,
> only dynamic parts and their explanatory headers and sub-text get put in
> session state via sessionStart.

Followed by, after the operator noted the just-closed decontamination effort
was "the point of this effort, or so I thought":

> Make a new effort to re-guide it.

## Plan

### Phase 0 — Inventory and umbrella tracking
- [ ] Enumerate every plugin with a registered `sessionStart` hook (`hooks.json`)
  and/or a `session-context.json` classification manifest across the full
  marketplace catalog (`.github/plugin/marketplace.json`), not just the
  roster a given adopting repo happens to enable. Confirm the ~19-plugin list
  above and record the exact source (script vs. declared manifest) each hook
  resolves to.
- [x] File the umbrella GitHub issue on `ThomasMichon/copilot-extensions` (and
  link it here) before starting Phase 1 execution, per this repo's own
  `planning-efforts` tracking convention. **2026-09-08:** filed as
  ThomasMichon/copilot-extensions#2256 (see Umbrella issue field above).
- [ ] Land this effort README through copilot-extensions' own review/contribution
  gate before executing (see `contributing-to-copilot-extensions`), mirroring
  the "propose before you do" rule the decontamination effort's cross-repo work
  followed.

### Phase 1 — Sweep and classify every hook's emitted context
- [x] For each plugin from Phase 0, capture the hook's actual
  `additionalContext` output (or confirm `sessionStart.context: "none"`) across
  representative session states: fresh worktree, resumed worktree, no active
  effort, active effort bound, related-repo present/absent, hookless/App path.
  **2026-09-08:** completed for all 14 hook-registering plugins via three
  parallel read-only sweeps; see
  [sweep-findings.md](sweep-findings.md) for the full per-plugin breakdown.
  (Representative-session-state variation, e.g. active-effort-bound vs. not,
  was inferred from source tracing rather than literally re-run across live
  sessions for every plugin — flagged as a residual gap, not blocking.)
- [x] Classify every distinct line/paragraph/field of each capture as
  **STATIC** (byte-identical regardless of session/cwd/repo/state — a
  candidate for a checked-in instructions projection) or **DYNAMIC** (varies
  with session, cwd, repo, worktree, or install-layout state — a legitimate
  hook responsibility). Record the classification in a per-plugin table in a
  sibling sub-doc (`sweep-findings.md`) rather than inline here, per the
  effort schema's decompose-liberally bias. **Done, including a corrective
  follow-up pass** — see [sweep-findings.md](sweep-findings.md) for the final
  picture. Result: **2 confirmed high-severity violations**
  (`agent-worktrees` conduct fragments — unconditional every session;
  `agent-index` scope-binding usage essay — unconditional whenever the repo
  is opted in), **1 low-severity shared finding** (a conditional
  fallback-boilerplate duplication across all 11
  `write_session_guidance.py`-using plugins, only rendering when a plugin has
  no dynamic content to report), and **2 fully clean** (`budget-guidance`,
  `ai-attribution`). The initial sweep pass overclaimed a flat "5 confirmed +
  4 pending" split; a direct source-inspection follow-up corrected this to
  the severity-ranked picture above — see the findings doc's Revision
  history.
- [x] For any field that is dynamic **only** in the trivial "path differs per
  machine" sense (like `emit-command-catalog`'s `argv[0]`), confirm it is
  already minimal (schema envelope + the one dynamic value) and needs no
  further trimming — this is the reference-correct shape. **Confirmed done:**
  both the `emit-command-catalog` framing sentence and its per-command
  `purpose` strings are correctly static-and-checked-in already (the latter
  is baked into the generated, version-controlled script itself, not
  recomputed per session) — no Phase 2 action needed for either.

### Phase 2 — Correct the found violations
- [ ] **High priority:** migrate `agent-worktrees`'s
  `worktree-conduct.md`/`account-conduct.md` to a checked-in
  `instructions/*.instructions.md` projection; trim the `session-conduct`
  hook to emit only the dynamic definition/related/history remainder plus a
  minimal explanatory header.
- [ ] **High priority:** migrate `agent-index`'s `emit_scope_binding.py`
  static usage-guidance essay to a checked-in, repo-opt-in-gated projection;
  trim the hook's session-guidance-file write to the dynamic source-list
  `rows` plus a minimal header.
- [ ] **Low priority:** dedupe the shared `write_session_guidance.py`
  generator template's conditional fallback/size-limit boilerplate (11
  plugins) to one source location, since it is currently 11 near-identical
  hand-copies rather than a genuine session-materialization violation
  (it's conditional, not unconditional). Sequence after the two high-priority
  items.
- [ ] Verify no plugin regresses its budget, provenance lock, or
  `proven-output-free` classification as a result (rerun
  `scan-customizations.py --strict` and `manage-instruction-projections.py
  scan` after each correction).
- [ ] Land each corrected plugin as its own PR (one plugin, or one closely
  related group, per PR) rather than one monolithic diff, per this repo's
  "short PR cycles, follow-ups expected" norm.

### Phase 3 — Enforce the rule mechanically (prevent regression)
- [ ] Extend the plugin-suite guard (`scan-customizations.py` Mode B roster
  checks, or a dedicated new check) to flag a `sessionStart` hook whose
  emitted `additionalContext` contains a paragraph that is byte-identical
  across two or more independent invocations with different session/cwd/repo
  inputs — the mechanical signature of smuggled-in static content.
- [ ] Document the enforced rule in
  `docs/patterns/session-scoped-dynamic-guidance.md` and the
  `reviewing-customizations` skill's Mode B section, citing the
  `agent-worktrees` conduct case as the canonical example this effort fixed.
- [ ] Resolve the seven [#3947 size-policy clauses and local validation](context-size-policy-acceptance.md)
  without a blanket Markdown cap, dropped sources or weakened independent safety.

### Retained history, framing, catalog and reference outcomes

- [ ] Resolve every P907/V907 [record-first recovery clause](inherited-guidance-acceptance.md#907---record-first-recovery-through-the-current-delivery-path) under the current startup/guidance owners.
- [ ] Resolve every P2221/V2221 [catalog-framing clause](inherited-guidance-acceptance.md#2221---reconcile-the-catalog-framing-choice-without-blind-deletion) without silently selecting the classification alternative or deleting current consumer protocol text.
- [ ] Resolve every P2396/V2396 [source-conformance clause](inherited-guidance-acceptance.md#2396---source-conformance-distinct-from-ordinary-delivery), preserving the separate OPEN #2173 all-enabled/native/fidelity lane.
- [ ] Resolve every P2523/V2523 [foreign-reference clause](inherited-guidance-acceptance.md#2523---qualified-foreign-references-within-publication-boundaries), with privacy preceding qualification and no new provider authority.
- [ ] Resolve every P1038/V1038 [finite Windows failure/qualification clause](inherited-guidance-acceptance.md#1038---retained-windows-focus-guidance-failure-and-qualification-tail) without substituting source, unrelated fixes or matrix movement for the original native evidence.

### Phase 4 — Facility-side (private-downstream-repo) audit
- [ ] Once the plugin-suite-side fixes land and reach the version floor this
  facility adopts, re-run the private-downstream-repo launch/budget matrix (the same
  `manage-instruction-projections.py sync` + `scan-customizations.py --strict`
  pairing used to close Phase 11 of the decontamination effort) to confirm
  the corrected plugins' new checked-in projections land cleanly and the
  aggregate budget stays within the facility's 32 KiB override.
- [ ] Record a short completion note in the (archived)
  `copilot-context-injection-decontamination` effort's journal pointing here,
  since this is the follow-through the operator expected that effort to have
  covered — without reopening the archived effort itself.

### Finite truthful Worktrees guidance floor from #11239

Agent-recommended correctness lane under the existing startup/conformance owner.

- [ ] **P11239-1:** On session-start enrichment failure for any reason,
  including import/unsupported-interpreter and runtime-helper-unavailable
  paths, retain the exact-session minimal truthful guidance floor and one
  bounded provider/reason warning without a stack trace. Name direct
  `get worktree-dir` and `state-root --pair --json` lifecycle-fact reads and
  explicitly report that this session's command catalog is unavailable.
- [ ] **P11239-2:** Degrade catalog construction to an empty catalog with
  its diagnostic on import-time failures rather than aborting enrichment
  and both guidance writes. Prefer a non-WindowsApps Python >=3.10 for
  Windows sessionStart; when none is supported, retain the first non-
  WindowsApps candidate fallback and truthful floor rather than silent success.
- [ ] **P11239-3:** Preserve healthy-path output unchanged. Credit the
  earlier six-object Dev/Main old-Python/ParamSpec source alignment and
  defined regressions without claiming Windows execution. The identified
  runtime-helper-unavailable floor gap and before/after healthy-output
  comparison remain explicit unfinished acceptance, not delivered fixes.

#### Local Validation for #11239

- [ ] **V11239-1:** Exercise actual session-start enrichment, catalog import
  failure, unsupported interpreter and unavailable runtime-helper paths;
  assert the exact-session truthful floor, bounded warning, empty/unavailable
  catalog and usable direct-fact directions rather than only exit zero.
- [ ] **V11239-2:** Cover older Python before supported Python, WindowsApps
  exclusion and no-supported-candidate fallback through the real selected
  hook/interpreter boundary; record Windows execution versus skips honestly.
- [ ] **V11239-3:** Compare healthy guidance before/after at equivalent
  session inputs, preserving current output and launch/write-claim behavior.
  Keep source assertions distinct from executed native/installed evidence.

### Finite independent guidance writer and hook interpreters from #11240

This is the separate failure-isolation and remaining-hook continuation,
not proof that #11239's narrower catalog correction supplies it.

- [ ] **P11240-1:** Publish exact-session Worktrees guidance through an
  independent provider-owned writer that survives lifecycle-hook failure
  OR timeout. Reconcile hook declarations, generator/contract and actual
  launch/write-claim arbitration while preserving healthy output; the
  separate Bridge writer is a comparison pattern, not isolation proof.
- [ ] **P11240-2:** Make ALL remaining Windows paths that run `hook_client.py`
  use a supported interpreter: postToolUse inline/script fallback, preToolUse
  inline last resort including WindowsApps exclusion, and pre-tool/managed-
  session fallback lookups. Reuse an existing resolved/cached interpreter
  without adding a version-probe subprocess on every tool call.
- [ ] **P11240-3:** Keep package-slot selection separate from interpreter
  version/cache guarantees. Earlier complete/current/last-good/newest slot
  resolver findings are only package/path facts; uninspected caller caching
  remains unknown. Preserve valid runtime/source resolution and existing
  writer custody rather than substituting a second selector or supervisor.

#### Local Validation for #11240

- [ ] **V11240-1:** Fault-inject lifecycle failure AND timeout through the
  independent writer's actual boundary, proving delivered exact-session
  guidance, healthy-output equivalence and noncompeting launch/write claims.
- [ ] **V11240-2:** Cover every P11240-2 Windows hook path with supported,
  older/unsupported and unavailable candidates as applicable; prove the
  supported-interpreter guarantee without per-tool-call probes. Record
  cache/reuse, fallback/refusal and native-versus-source evidence separately.

### Bug sweep — linked open bugs (2026-09-24)

_Correlated via a facility-driven sweep of open `bug`-labeled issues against active efforts (VEI + direct review). Not yet triaged into a numbered phase — listed here as upcoming work for whoever picks this effort back up._

- [ ] **#1946** diagnostics: Transient CLI resume stalls after plugin reconciliation drains
  - A CLI resume stall after plugin reconciliation is this effort's session-start conformance scope.

### Direct unresolved post-reconciliation resume case from #1946

<!-- backlog-reconciliation:7556:transfer:1946:to:efforts/active/sessionstart-static-dynamic-conformance/README.md -->

Retain the existing #1946 correlation as its own bounded Plan/Validation lane under this
reviewed Active effort and existing open #2256 umbrella. Preserve all prior
content/native/inherited acceptance and original startup/conformance ownership. Host-CLI
readiness and Bridge registration/takeover remain separate attributed domains; this
grants neither vendor authority nor takeover/termination permission.

- [ ] Classify the actual resumed interactive failure after session.resume/model
  warmup/session.info, ready extensions, completed MCP/skill inventory and drained
  reconciliation. Preserve failed and successful-retry evidence with exact source/CLI
  version/session/process attribution; do not conflate it with an earlier
  extension-generation race or infer cause from retry success.
- [ ] Reach interactivity OR emit a bounded actionable failure naming the still-pending
  readiness/barrier participants. Add/preserve useful participant/lifecycle diagnostics
  while Loading/Resuming; queue drain, ready receipts and a diagnostic skill alone are
  not the readiness outcome.
- [ ] Separate actual host-CLI barrier responsibility from Bridge
  registration/null-worktree takeover behavior. Obtain actual failure-boundary evidence
  and route any externally owned runtime correction under its real authority rather than
  pretending a plugin procedure implements it. Keep unresolved external obligations
  explicit and tracked.
- [ ] Preserve live-session/process and worktree custody. Never force takeover,
  terminate/recreate a session or discard the persisted state simply to get a passing
  observation; existing explicit authorization and recovery semantics remain.
- [ ] Qualify the finite repair through actual supported resumed-session behavior,
  including bounded diagnostic/refusal outcomes and successful retry without losing
  identity. Existing diagnostic docs, source availability and a one-off
  termination/retry are partials, not newly observed or installed proof. Do not require
  every unrelated parent/native item to finish this case.
- [ ] Add matching own Validation rows for participant attribution, the exact
  interactivity-OR-actionable-failure outcome, independent host/Bridge responsibility
  and unchanged custody. Preserve current nonblocking per-owner guidance delivery,
  #2173/#2256/#1508 boundaries and all incoming native acceptance; do not revive custom
  aggregation or weaken authorization gates.

Receiving gate: normal reviewed source publication must actually merge this complete
unchecked lane into the existing effort's own Plan AND Validation. Read back the merged
current full Plan/Validation/Coordination and retain the existing open umbrella before
superseding #1946. If full scope or custody is not accepted, keep #1946 open. This is
not behavioral completion, a new driver or permission to execute a native probe.

## Validation Plan

- [ ] **G907:** Resolve every P907/V907 and continuing C1-C3 [history-recovery obligation](inherited-guidance-acceptance.md) at its original evidence tier.
- [ ] **G2221:** Resolve every P2221/V2221 and C1-C3 [framing/classification obligation](inherited-guidance-acceptance.md), preserving the reviewed choice and complete consumer migration/compatibility where selected.
- [ ] **G2396:** Resolve every P2396/V2396 and C1-C3 [source-conformance obligation](inherited-guidance-acceptance.md); source parity never substitutes for #2173 native/model-facing acceptance.
- [ ] **G2523:** Resolve every P2523/V2523 and C1-C3 [reference-guidance obligation](inherited-guidance-acceptance.md), including actual permitted delivery and publication-restricted cases.
- [ ] **G1038:** Resolve every P1038/V1038 and C1-C3 [Windows-tail obligation](inherited-guidance-acceptance.md), preserving all four exact contracts, positive/neutral behavior, current writer, evidence tiers and original bounds.

- [ ] **G3947:** Resolve every P3947/V3947 [size-policy obligation](context-size-policy-acceptance.md)
  at its actual evidence tier under unchanged owners and independent safety.

- [ ] **G11239:** Resolve every P11239/V11239 and continuing Coordination
  clause, including the any-enrichment-failure truthful floor, import-time
  catalog degradation, Windows interpreter/fallback behavior and actual
  healthy-output comparison. Retain credited source fixes and remaining
  evidence tiers; documentary acceptance is not execution or runtime repair.
- [ ] **G11240:** Resolve every P11240/V11240 and continuing Coordination
  clause: independent failure/timeout survival, healthy-output and write-
  claim compatibility, ALL remaining supported-Python hook paths and no
  per-call probe. Preserve existing source/runtime owners and distinguish
  package resolution from version/cache proof; no rollout or custody release.

- [ ] Complete every directly retained #1946 Plan/Validation clause above at its original evidence tier and bounds; preserve current owners, holds and unfinished acceptance. Tracker consolidation is not implementation.

- [ ] Every plugin in the Phase 0 roster has a recorded classification in
  `sweep-findings.md` — no plugin left unaudited.
- [ ] Every STATIC finding either already lives in a checked-in instructions
  projection (no action needed) or has been migrated there in Phase 2 (a
  before/after diff exists in the corrected PR).
- [ ] Every DYNAMIC finding is justified: rerunning the hook with two
  different session/cwd/repo/worktree inputs produces two different payload
  values for that field.
- [ ] `scan-customizations.py --from-settings --strict` and
  `manage-instruction-projections.py scan --from-settings --json` report 0
  blocking findings across the full marketplace roster after Phase 2 lands.
- [ ] The Phase 3 mechanical guard exists, is tested (a fixture hook that
  smuggles static prose fails the check; a clean hook passes), and runs in the
  suite's normal CI/guard invocation.
- [ ] The private-downstream-repo launch/budget matrix (Phase 4) stays within budget and
  reports 0 blocking findings after adopting the corrected plugin versions.

## Proposal

**Vision-alignment steering (2026-12-04, `#15438`):** Re-anchor Phases 0–3 to
the consolidated `sessionStart` architecture landed in `#15387`, `#15405`,
`#15412`, `#15420`, and `#15423` and ratified in
[`visions/plugin-services/README.md`](../../../visions/plugin-services/README.md)
(`consolidated-session-hooks-and-batched-discovery`,
`self-auditing-drop-in-composition`),
[`docs/patterns/session-scoped-dynamic-guidance.md`](../../../docs/patterns/session-scoped-dynamic-guidance.md),
and [`docs/patterns/runtime-agent-plugin.md`](../../../docs/patterns/runtime-agent-plugin.md):

1. **Per-plugin `write-session-guidance` `sessionStart` hooks are retired
   (32 -> 1).** Static command catalogs are projected declaratively in one pass
   by `session_catalog_consolidator.py` (with `$SESSION_STATE/.local/bin`
   launchers); static policy prose is projected via
   `.github/instructions/agent-worktrees-generated/**/*.local.instructions.md`;
   genuine per-session dynamic facts execute concurrently inside the single
   consolidated runner (`session_dynamic_guidance.py`, registered in both
   `DYNAMIC_PLUGIN_SPECS` and `_DYNAMIC_GUIDANCE_PLUGINS`) under the 16 KiB
   `agent-worktrees` budget.
2. **Steer Phase 2 and Phase 3 accordingly:**
   - Phase 2's low-priority item (deduping 11 copies of per-plugin
     `write_session_guidance.py` boilerplate) is superseded by the consolidated
     runner; keep the two high-priority static-prose migrations
     (`agent-worktrees` conduct fragments and `agent-index` scope-binding
     essay) focused on trimming the consolidated dynamic emitter output.
   - Phase 3's mechanical conformance guard must audit the consolidated
     dynamic guidance modules and enforce the **single-consolidated-`sessionStart`
     invariant** (rejecting new per-plugin `bootstrap-check`, `register-*`, or
     `write-session-guidance` `sessionStart` hooks) rather than normalizing a
     fleet of per-plugin `sessionStart` hooks.
3. Preserve all retained `#907`/`#2221`/`#2396`/`#2523`/`#1038`/`#3947`/
   `#11239`/`#11240`/`#1946` acceptance clauses and owners unchanged.

## Journal

### 2026-12-04 — Vision alignment steering (`#15438`)

- Steered Proposal to reflect the landed 32 -> 1 marketplace `sessionStart`
  consolidation (`#15387`–`#15423`) and `#15438`'s vision/pattern updates.
- Clarified that per-plugin `write-session-guidance` hooks are retired,
  superseding Phase 2's 11-copy template dedupe, and aligned Phase 3's
  mechanical check to audit consolidated dynamic emitters
  (`session_dynamic_guidance.py`) and reject new per-plugin `sessionStart`
  hooks. All retained acceptance clauses remain unchecked and unchanged.

### 2026-12-04 - Accepted guidance receiving and proposed Windows tail

The four-lane appendix actually merged in #15415. The complete 527-line
parent and 168-line appendix were read back with all 21 Plan, nine local
Validation, three Coordination and own-root links present and unchecked.
The later six-Plan/four-Validation #1038 tail is proposed separately; historical
#2256 stays CLOSED/COMPLETED and no technical or native pass is claimed.

### 2026-12-04 - Proposed complete inherited guidance receiving

The [finite appendix](inherited-guidance-acceptance.md) retains all 21 direct
history/framing/catalog/reference Plan clauses with paired local and own-root
Validation. It preserves historical #2256 acceptance, both #2396 lanes and
all incumbent clauses; reviewed merge and whole readback remain pending.
No implementation, issue effect, source/resource transfer or rollout follows.

### 2026-12-03 - Proposed retained size-policy receiving

The [#3947 intake](context-size-policy-acceptance.md) retains seven existing clauses; no implementation, #2256 reopening or parent completion follows.

### 2026-11-19 - Proposed distinct guidance-floor and writer receiving

Complete qualified #11239/#11240 originals and discussions were compared
with this entire current ROOT. Separate unchecked Plan/local and actual
global Validation retain all floor/catalog/interpreter and independent-
writer/remaining-hook obligations, including healthy-output and actual
write-claim proof. The [six-source receiving record](../backlog-reconciliation/journal/2026/11.19-bounded-readers-guidance-and-recipes-receiving.md)
preserves credited source findings and separate disposition gates. Neither
source is declared fixed; no hook, runtime, native test or rollout ran.

### 2026-10-22 - Complete retained acceptance from #1946

- Retained the complete #1946 scope directly in the Plan and Validation,
  without declaring feature completion or transferring source/resource custody.
  Normal reviewed merge and current full readback precede administrative
  supersession; all substantive acceptance remains unfinished.

### 2026-09-08 — Kickoff

- Effort created after the operator flagged, while closing
  `copilot-context-injection-decontamination` (private-downstream-repo), that a full
  static-vs-dynamic sweep of every `sessionStart` hook was expected to be part
  of that effort's own validation and was not actually performed — that
  effort validated budget/lock/output-classification, not per-hook
  content-shape correctness.
- Confirmed one concrete violation during the triggering conversation:
  `agent-worktrees`'s `worktree-conduct.md` / `account-conduct.md` fragments
  are fully static text delivered through the live `session-conduct` hook on
  every session, rather than through a checked-in instructions projection.
  Spot-checked `ai-attribution` as a clean counter-example
  (`sessionStart.context: "none"`, fully static-projection-based).
- Scoped Phase 0-4 plan; did not yet execute the full marketplace sweep —
  that is Phase 1's job, gated on filing the umbrella issue and landing this
  README through review first (Phase 0), per the "propose before you do"
  cross-repo/effort convention this facility follows.
- **Correction:** while writing this effort's Related-work pointer, discovered
  `custom-context-aggregator-retirement`'s own README is still
  `Status: Active` with 2 unchecked Validation Plan items (fresh/resume/ACP
  launch-path proof; checked-in pointer + exact-session-writer completeness) —
  **not** Done as the private-downstream-repo `copilot-context-injection-decontamination`
  effort's Phase 11 closure (this same session) had stated. The upstream
  substantive fact that closure relied on — PR #2218 merged, `context-injection`
  plugin actually removed from `copilot-extensions` — is independently
  confirmed true and unaffected; only the "the public sibling effort is Done"
  characterization was inaccurate. Filed as a follow-up correction to the
  archived private-downstream-repo effort's journal rather than reopening it, since the
  Phase 11 gate itself did not depend on the sibling effort's own remaining
  (unrelated) launch-path items.
- Opened this effort as `copilot-extensions` PR #2236 (Draft-status plan) and
  landed the downstream correction PR (merged).

### 2026-09-08 — Phase 1 sweep executed, then corrected

- Ran the full marketplace sweep across all 14 `sessionStart`-registering
  plugins via three parallel read-only explore passes (4-5 plugins each),
  plus the 2 already classified pre-effort (`agent-worktrees`,
  `ai-attribution`).
- Surfaced a methodological split worth keeping: **stdout output-freedom**
  (what the existing `scan-customizations.py` `proven-output-free`
  classification checks) is a different, weaker test than this effort's
  **content-shape conformance** test. Every plugin passes test 1 (hook
  stdout is always `{}`; real content, when present, is written to a
  session-scoped guidance file instead) — but that alone doesn't prove test 2.
- The initial sweep pass's raw verdicts ("5 confirmed + 4 pending, largely on
  the strength of `write_session_guidance.py`'s fallback boilerplate")
  turned out to be imprecise. A direct source-inspection follow-up found: (a)
  that fallback boilerplate is shared identically across **all 11**
  `write_session_guidance.py`-using plugins, not just the 4-7 originally
  flagged, and (b) — the more important correction — it is **conditional**
  (only renders when a plugin's own dynamic content is absent), which is a
  materially weaker case than genuinely unconditional static prose.
  Restructured [sweep-findings.md](sweep-findings.md) around severity:
  **2 confirmed high-severity violations** (`agent-worktrees` conduct
  fragments; `agent-index`'s `emit_scope_binding.py` usage essay — both
  unconditional, every qualifying session), **1 low-severity shared finding**
  (the 11-plugin conditional fallback duplication — real, but lower priority),
  and **2 fully clean** (`budget-guidance`, `ai-attribution`). Also confirmed
  both `emit-command-catalog` open questions (the framing sentence, the
  per-command `purpose` strings) are non-issues — already correctly static
  and checked in.
- Re-scoped Phase 2 to two high-priority migration targets plus one
  low-priority generator-dedupe cleanup, in that order.

### 2026-09-08 — Reconciliation pass (coordination + status)

- Filed the umbrella GitHub issue,
  ThomasMichon/copilot-extensions#2256, closing the outstanding Phase 0 gap;
  the effort README's Umbrella issue field and the `efforts/README.md` index
  row now reference it in place of the prior `TBD` placeholder.
- Fully qualified the cross-repo `dotfiles` reference in the Context section
  (`dotfiles#1053` instead of a bare `#1053`, which would otherwise resolve to
  this repo per the fully-qualify-other-repos convention).
- Corrected **Status: Draft → Active** here and in the effort index: Phase 1's
  full marketplace sweep already executed and its findings
  (`sweep-findings.md`) are included in this PR, so `Draft` no longer
  accurately described the effort's state. Updated the PR description to
  match.
- Rebased onto current `main` to reconcile; no plugin payload changed, so no
  version-bump triplet applies.

