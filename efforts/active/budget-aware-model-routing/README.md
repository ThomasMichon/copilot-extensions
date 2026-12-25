# Budget-Aware Model Routing

- **Slug:** `budget-aware-model-routing`
- **Repo:** copilot-extensions
- **Branch(es):** serial per-slice worktrees and pull requests
- **Created:** 2026-09-05
- **Status:** Active
- **Vision:** [`visions/harness-guidance`](../../../visions/harness-guidance/README.md)
  - `budget-aware-model-routing`
  - `adapter-based-budget-posture`
  - `concise-current-budget-guidance`
  - `budget-refines-but-never-qualifies`
  - `unavailable-is-not-zero`
  - `one-posture-many-surfaces`
- **Continuing coordination:** This Active Plan, Validation Plan and Journal;
  [#2137](https://github.com/ThomasMichon/copilot-extensions/issues/2137) is
  historical tracking only after complete reviewed intake and readback.
- **Foundation:** [Evidence-Calibrated Model Routing](../evidence-calibrated-model-routing/README.md)
  (independent eligibility, trial and outcome authority; historical #2014 origin).

## Guiding Intent

**Supersession (2026-12-18, #16810):** [Session quota only](../../2026/12/18%20session-quota-only/README.md)
replaces the budget product requirements below, including the later intake,
Plan and Validation Plan. The receiving effort owns session attribution,
units, raw reset, freshness, unavailable states and packaged extension
qualification. Do not restore the CLI, adapters, startup cue, forecasts or
advice to finish historical checklists. Prior evidence and native deferrals
remain historical, not live adoption. Independent model eligibility, explicit
choices, existing claims and rollout limits are unchanged.

Give a harness a portable, current view of finite AI-usage budget posture before
it chooses among otherwise-eligible model classes. Keep allowance, usage, reset
horizon, freshness, and errors attributable; calculate sustainable pace and
projection deterministically; and expose one resolved result to both concise
session guidance and machine-readable consumers.

Compose with evidence-calibrated model routing rather than rebuilding it.
Budget posture may refine qualified choices, but it never qualifies an unproven
model, lowers a product gate, or overrides an explicit operator choice.

## Participants

| Participant | Role in this effort | Reached via |
|-------------|---------------------|-------------|
| Public effort host | Owns issue, plan, serial PRs, and final synthesis | managed worktree |
| Budget-contract implementer | Owns posture schema, arithmetic, and adapters | bounded implementation slice |
| Routing integrator | Composes posture with existing eligibility output | bounded implementation slice |
| Independent reviewer | Reviews contracts, failure semantics, and public safety | repository review workflow |

## Coordination

- **Topology:** serial per-slice PRs; one open implementation PR at a time.
- **Host (owns PRs):** public effort host.
- **Continuing intake:** Keep remaining quota/account/reset, applicable native,
  release and adoption acceptance with the same effort host and bounded quota
  owners. Use this Plan/Validation/Journal plus eligible open bounded source
  issues for overlap and reviewed contributions; retain every original claim,
  accepted deferral and operational permission. Closed historical tracking is
  not current entitlement, completed acceptance or model-selection authority.
- **Delegates:** implementation and review scopes remain disjoint; no delegate
  owns publication, promotion, or completion.
- **Handoff:** every merged slice records its result and next boundary here
  before another slice begins.

## Context

The evidence-calibrated routing effort (#2014) already owns task
classification, model eligibility, demonstrated/candidate/held/failed states,
selection reasons, trial admission, and outcome provenance. Its design
deliberately keeps provider billing and longitudinal accounting external.

Issue #2137 identifies a sibling delta: a finite account budget can be consumed
too quickly even when every individual model choice is evidence-qualified and
locally economical. Provider billing APIs may expose detailed usage while an
account entitlement or reset horizon comes from a separate source. A portable
harness therefore needs one small posture contract over multiple partial
adapters, with explicit source, freshness, and failure semantics.

The intended implementation is a new independently usable `budget-guidance`
plugin. It owns budget posture, arithmetic, adapters, current status, and a
concise context contribution. The delegation module in `agent-conduct-guidance`
(formerly `delegation-guidance`) owns routing strategy and eligibility; it may
consume budget-guidance output when both are enabled.
The checked-in pointer plus exact-session guidance file owns current
delivery; native host composition may later carry direct plugin output after
supported-version proof. External accounting systems remain the owners of
longitudinal ledgers and detailed cost attribution.

## Request

> Add a shareable harness primitive that can obtain current AI-usage allowance
> and consumption through pluggable adapters, calculate sustainable run-rate and
> reset projection, inject concise budget-aware model-routing guidance, and
> expose the same posture as machine-readable status without depending on a
> private service.

### Follow-up — agent-owned quota and advisory pacing

**Public-safe summary of operator intent:** add an on-demand skill and helper
that reads Copilot allowance, consumption, and next reset for the requesting
agent's account. Use run-rate projections to advise autonomous background-worker
and parallel-fleet concurrency. Warn about projected overages at session launch,
but generally do not block operator-directed work on harness pacing grounds.
Cooperative sleeps and suspensions are sparing options, not automatic remedies.
Monthly entitlement can change; one period's increased allowance must not become
a permanent default.

**Agent-recommended constraints:** prefer supported, in-session SDK surfaces;
retain runtime/version, account provenance, quantity kind, source acquisition
status, and reset-source diagnostics. Do not call a new client's current-account
quota the requesting session's quota without verifying the identity. Keep
credentials and unrelated account metadata out of helper output. An SDK read
timestamp is not proof that the provider metadata was refreshed.

## Plan

### Phase 0 - Reviewed intent and architecture

- [x] Search existing issues, visions, and efforts; file and claim #2137 without
  duplicating #2014.
- [x] Extend the harness-guidance vision with budget-aware routing and explicit
  adapter/failure semantics.
- [x] Assign ownership: `budget-guidance` owns posture; `delegation-guidance`
  owns eligibility and routing policy; each plugin owns its exact-session
  guidance file; external accounting owns longitudinal history.
- [x] Land this vision and effort through the repository review gate before
  plugin implementation.

### Phase 1 - Budget posture contract and arithmetic

- [x] Define a versioned inert configuration and reading contract for allowance,
  consumption, reset instant, capture time, source, freshness, optional trailing
  rates, and explicit availability/error state.
- [x] Define field-level source precedence so partial allowance and usage
  readings can compose without silently replacing one another.
- [x] Calculate remaining allowance, overspend, time remaining, sustainable
  daily rate, effective configured ceiling, projected position at reset, and
  warning bands.
- [x] Handle partial days, reset boundaries, zero time remaining, stale
  readings, contradictory readings, and consumption beyond allowance.
- [x] Keep configuration inert, strictly parsed, and default-off.

### Phase 2 - Portable adapters

- [x] Add a manual/static adapter that can provide a complete posture without
  network access or another service.
- [x] Add a provider API adapter for available personal or organization
  AI-usage reports, preserving empty, unauthorized, and unsupported results.
  The personal GitHub report adapter keeps report quantities separate from
  current entitlement, reset, provider observation time, and session identity.
- [x] Add a bounded external-command adapter contract for account surfaces or
  organization-specific readers that cannot live in the public plugin.
- [x] Make adapter order and field authority configurable without allowing
  repository data to override operator-owned credentials or safety policy.
- [x] Ensure no adapter failure becomes a zero-consumption success.

### Phase 3 - Plugin, status, and context delivery

- [x] Add the independently installable `budget-guidance` plugin using the
  repository's runtime-plugin and configuration patterns.
- [x] Expose one machine-readable status result for hooks, dashboards, scripts,
  and routing consumers.
- [x] Contribute a concise, attributable session-start cue through the
  checked-in pointer plus exact-session guidance-file pattern.
- [x] Keep injected output inside a declared byte/token budget and avoid loading
  the detailed adapter/config reference into every session.
- [x] Preserve source, capture time, freshness, projection, and error status in
  both human and machine-readable output.

### Phase 4 - Routing composition

- [x] Let the delegation module in agent-conduct-guidance consume budget posture
  when available without a hard dependency on budget-guidance.
- [x] Refine only demonstrated eligible choices; never qualify candidates,
  bypass holds, or weaken trial admission.
- [x] Preserve explicit operator model/profile choices as authoritative.
- [x] Return legible budget-based recommendation, caution, escalation, and
  no-fit reasons without changing direct-versus-delegate decisions.
- [x] Keep standalone budget-guidance useful when the delegation module is absent.

### Phase 5 - Validation, publication, and adoption

- [x] Add focused tests for arithmetic, source precedence, stale/unavailable
  adapters, empty provider reports, reset boundaries, config precedence,
  injection size, and routing composition.
- [ ] Validate Bash and PowerShell paths plus clean-room installation when
  practical. The credential-free `budget-guidance-solo` Bash scenario now
  passes fresh install, first-use provisioning, installed identity/offline
  posture, and the installed extension fixture; native Windows evidence is
  not inferred from that Linux proof.
- [ ] Keep marketplace, manifest, package, and runtime versions aligned.
- [x] Publish the implemented slices through the repository's normal review
  and self-merge flow, through #7104. Release/adoption remain separate gates.
- [ ] Deploy through the unified update path and verify source/runtime identity.

### Phase 6 - Agent-owned quota helper and pacing advice

- [x] Add a reusable helper and discoverable on-demand skill for Copilot runtime
  quota acquisition on behalf of the requesting session.
- [x] Preserve exact session/account attribution; report missing session context,
  mismatched account, unsupported RPCs, and cached provider metadata explicitly.
  The opt-in helper matches credential-free session GitHub status around quota
  acquisition; its observed identity is explicitly not an atomic quota binding.
- [ ] Read raw account next-reset metadata separately from normalized category
  snapshots. Reject missing, zero-epoch, or past reset values for current
  forecasting; diagnose disagreements instead of silently selecting a date.
- [x] Distinguish token-based credits from premium-request quantities and
  unlimited entitlements before interpreting numeric values.
- [x] Calculate sustainable remaining pace and projection from attributable
  same-period rate evidence. Label assumed period starts and cycle-average
  estimates; do not manufacture measured daily/weekly rates from one snapshot.
- [x] Emit advice for autonomous worker/fleet aggressiveness and overrun warnings,
  without blocking operator-directed work or mutating worker state.
- [x] Document explicit, sparing cooperative pacing separately from read-only
  quota acquisition. Do not add automatic sleeps or suspension control in this
  slice.
- [x] Add regressions for changing allowance, selected-account mismatch,
  malformed/missing/stale reset, unit ambiguity, cached metadata, and advice-only
  behavior. The isolated quota, provider-quota/pacing, session-identity and host
  fixtures cover these contracts; live requesting-account qualification remains
  separate.

### Phase 6a - Credential-free host integration

- [x] Review and implement the bounded
  [foreground-session integration contract](host-integration.md), including its
  isolated validation plan, without creating a new client or accessing
  credential-bearing internal APIs.
- [x] Preserve unsupported raw-reset and live-host evidence explicitly; this
  implementation slice does not authorize extension reload, runtime update,
  account switching, deployment, or service restart.

### Phase 7 - Completion

- [ ] Resolve every Plan and Validation Plan item, including quota-helper and
  pacing validation, or transfer it to an accepted named objective; record
  evidence and only then archive this effort. Administrative supersession of
  #2137 does not complete the quota, native, release or adoption gates.

### Direct continuing acceptance from the budget-posture tracker

<!-- backlog-reconciliation:7556:transfer:2137:to:efforts/active/budget-aware-model-routing/README.md -->

Append to the live Plan and Validation without rewriting historical comments or Journal.
This is administrative tracking consolidation into the already Active budget owner, not
feature completion. Delivered baseline remains credited: versioned posture/manual
arithmetic/status, explicit unavailable states and optional expiring routing advice; the
historical credential-free Linux install receipt and isolated regression reconciliation
are not new executions or live/native adoption. Preserve every existing unchecked
Plan/Validation item and accepted attributed deferral.

#### Plan

- [ ] Keep one portable resolved posture for allowance, consumption, reset,
  capture/source/freshness, optional trailing rates and explicit availability/error.
  Preserve deterministic remaining/overspend, partial-day/zero-time/reset,
  sustainable-rate, projection and warning semantics without rebuilding delivered
  arithmetic.
- [ ] Preserve manual/static OR provider/account/external adapter use without a
  mandatory private service. Missing, stale, unauthorized, contradictory, empty, expired
  and failed readings remain explicit, never zero/full-allowance success; unknown
  rates/projections remain unknown.
- [ ] Maintain concise attributable session guidance and machine-readable status from
  the same owner-calculated result, with bounded current/cache data. Keep longitudinal
  ledgers, billing history and dashboards external; no real account, model, provider,
  organization, allowance or host is hardcoded.
- [ ] Finish the existing on-demand requesting-session/account quota qualification and
  trustworthy raw next-reset acquisition. Keep observed identity distinct from atomic
  quota binding; distinguish acquisition time from provider observation freshness,
  quantity/unit kinds and raw versus normalized reset. Reject missing, zero-epoch, past,
  stale or contradictory reset evidence for current forecasting rather than inventing a
  period.
- [ ] Preserve fresh per-period entitlement and attributable same-period pacing; label
  inferred starts/cycle averages instead of manufacturing measured rates from one
  observation. Advice may caution about worker/fleet concurrency but cannot mutate
  workers, block operator-directed work, automatically sleep/suspend, qualify a model,
  clear a hold or override explicit model/profile choice. Independent
  eligibility/trial/provenance/promotion ownership and every product gate remain
  unchanged.
- [ ] Resolve only the still-applicable native Windows/external-reader/session-cue,
  cross-platform/fresh-install, version/release/source-runtime and authorized-adoption
  items already accepted by this Plan/Validation. Preserve existing accepted native
  deferrals and source-specific receipts; do not duplicate their work, reopen a stopped
  investigation or infer desktop/live-account qualification from Linux fixtures.
- [ ] Continue through this effort's existing host and bounded quota/routing owners. The
  prior documentation-only reconciliation remains documentation-only and is not
  authority for implementation, live account use or umbrella completion. Preserve every
  current bounded claim and resource/rollout permission; update active coordination
  pointers to this direct section before administrative closure without inventing
  another owner-ACK source gate.
- [ ] Amend the active Phase7 tracker reference so administrative supersession of the
  source issue cannot be mistaken for feature completion. The effort stays Active until
  every own Plan/Validation item is resolved or transferred to an accepted named
  objective. Preserve historical statements that the tracker remained open as historical
  facts, and journal any actual reviewed consolidation separately.

#### Validation

- [ ] Preserve original arithmetic partial-day/reset/overspend/zero-time, source
  precedence, explicit adapter failure, offline/manual, concise attribution and
  same-result interoperability coverage; credit existing receipts rather than requiring
  unrelated exhaustive/native portfolios.
- [ ] Establish the remaining real requesting-account/raw-reset/freshness evidence
  through the existing supported on-demand owner, with unit/account/reset mismatch and
  unavailable outcomes explicit. Fixture coverage and a supported helper declaration are
  not live requesting-account proof.
- [ ] Resolve the current applicable platform/install/release/runtime/adoption lanes or
  preserve their accepted named disposition and exact missing evidence. No account
  query, authentication, runtime update, model/settings change, worker control or
  deployment is authorized by this intake.
- [ ] Before closing the administrative source, obtain the actual normally reviewed
  merge containing this entire direct section plus the active completion-reference
  correction, read back the complete live Plan/Validation and continuing Coordination,
  and verify no original clause/claim/deferred gate was dropped. A proposed patch or
  earlier creation/installation PR is not this receipt.

## Validation Plan

- [ ] Complete every directly retained #2137 Plan/Validation clause above at its original evidence tier and bounds; preserve current owners, holds and accepted deferrals. Administrative supersession is not completion.

- [x] Native Windows external-reader lifecycle validation observes a real
  windowless parent, two console-descendant cycles, no visible windows/focus or
  Default Terminal acquisitions, and complete timeout cleanup; batch/stream
  grant refusals run in the same native lane.
- [x] Deferred to `ThomasMichon/copilot-extensions#6644`: complete native Windows
  session-cue acceptance and diagnose the subsequent reader-mode deadline
  failure. The earlier external-reader receipt remains source-specific; the
  new hook is not claimed desktop-verified.
- [ ] The quota skill/helper identifies the requesting session's account rather
  than silently reading a fresh runtime's global default.
- [x] Acquisition time and provider-observation freshness are distinct; cached
  metadata is not advertised as a confirmed fresh provider reading.
- [x] Monthly allocations are read per period, not carried forward as constants.
- [x] Advice neither blocks operator work nor sleeps, suspends, or changes
  autonomous workers.

- [x] The posture contract is provider-neutral and contains no real account,
  allowance, organization, host, or private service.
- [x] Manual/static configuration works with no network or external service.
- [x] Provider and external adapters retain source, capture time, freshness, and
  explicit availability/error status.
  External-command coverage landed in #6450; the personal report adapter
  explicitly leaves provider observation freshness unknown.
- [x] Missing, stale, unauthorized, empty, or contradictory readings are never
  represented as zero consumption or full remaining allowance.
- [x] Arithmetic handles partial days, reset boundaries, overspend, and zero
  remaining time deterministically.
- [x] Field-level precedence composes partial sources without allowing a lower
  authority to overwrite a higher-authority field silently.
- [x] Machine-readable status and injected guidance derive from the same
  resolved posture.
- [x] Context output stays within its declared budget and carries stable owner
  attribution.
- [x] Budget posture cannot qualify an unproven model, clear a hold, arm a
  trial, or override an explicit operator choice.
- [x] Product correctness, safety, review, publication, and deployment gates
  remain unchanged.
- [x] The plugin has no dependency on a private hostname, service, account, or
  downstream repository.
- [x] Detailed longitudinal accounting and billing-event storage remain outside
  the plugin.
- [ ] Focused plugin tests, guards, docs consistency, install contracts, and
  cross-platform behavior pass without requiring the repository-wide exhaustive
  portfolio.

## Proposal

Build `budget-guidance` as a small runtime plugin with four layers:

1. **Posture core:** strict configuration/reading models plus pure deterministic
   arithmetic and field-level source resolution.
2. **Adapters:** manual/static, provider API, and bounded external-command
   readers that return partial attributable readings rather than mutating global
   state.
3. **Presentation:** one status command and one concise context contributor
   derived from the same resolved posture.
4. **Optional routing integration:** agent-conduct-guidance's delegation module
   reads posture status and adds budget-based reasons after eligibility
   resolution; either plugin remains usable alone.

The plugin stores at most bounded current/cache state needed for freshness and
resilience. It does not become a historical billing ledger, model benchmark,
promotion authority, task queue, or dashboard.

## Journal

### 2026-10-22 - Complete retained acceptance from #2137

- Retained the full #2137 remainder directly in the Plan and Validation,
  preserving delivered partials, existing source/resource custodians and gates.
  Reviewed actual merge and current full readback precede administrative
  supersession; no capability, native trial or adoption is declared complete.

### 2026-10-20 - Reconcile merged installation proof and isolated regressions

- PR [#7104](https://github.com/ThomasMichon/copilot-extensions/pull/7104)
  merged on October 17 as `781763dd0f2d264acd011ba13b3d59470211f6ac`.
  Its credential-free `budget-guidance-solo` run passed all five phases:
  clean plugin-specific baseline, self-contained stamp, first-use provision
  without the original copy, installed identity/offline posture, and the
  installed extension's fake-SDK contract. This records the existing reviewed
  run; it is not a new execution or a claim of native Windows acceptance.
- Reconciled the isolated regression item against the existing
  [quota tests](../../../plugins/budget-guidance/tests/test_quota.py),
  [provider quota tests](../../../plugins/budget-guidance/tests/test_provider_quota.py),
  [pacing tests](../../../plugins/budget-guidance/tests/test_provider_pacing.py),
  [session identity tests](../../../plugins/budget-guidance/tests/test_session_identity.py)
  and [host fixtures](../../../plugins/budget-guidance/tests/host-quota.test.mjs).
  They exercise per-capture entitlement, withheld mismatched-session/account
  values, invalid or untrusted reset/freshness, unit ambiguity and advice-only
  behavior. This completion mark covers fixture coverage, not live acquisition.
- Preserve the remaining gates: safe public raw-reset acquisition, live
  requesting-account evidence, native Windows session-cue acceptance in #6644,
  release/source-runtime alignment and authorized rollout. No provider account
  values, current deployment result or atomic account/quota binding are claimed.
  The effort remains Active and #2137 remains open.

### 2026-10-16 - Plugin-specific clean-slate check

- Narrowed the baseline refusal to the budget runtime or its specific binstub,
  including dangling stubs, rather than rejecting an unrelated empty/shared
  bin directory.
- Confirmed the shared `envdump` implementation is already an allowlist of
  tool versions/paths and configuration-file presence; it does not dump
  environment variables, index URLs, or configuration values. Retained that
  existing contract rather than adding a redundant redaction mechanism.

### 2026-10-16 - Exact fixture version forms

- Replaced global version-text replacement with a full match of the
  repository's release/`-devN` forms; unsupported forms fail explicitly.
  This keeps the isolated version check precise without adding a runtime
  packaging dependency.
- Declared the candidate-cleanup `rm` prerequisite and made the shell-side
  manifest read UTF-8 as well as the installed verifier.

### 2026-10-16 - Verifier cannot pass with assertions disabled

- Added an explicit optimization-mode refusal before installed-package
  imports, and a negative scenario probe requiring that exact refusal.
  Assertion stripping therefore cannot turn this validation into a false pass,
  even if the helper is invoked manually with `-O`.
- Made manifest decoding explicitly UTF-8. The actual scenario continues to
  invoke the positive verifier through isolated, non-optimized Python.

### 2026-10-16 - Clean-room candidate lifetime and output contract

- Added exit/failure cleanup for the scenario-owned temporary candidate root,
  with an explicit diagnostic if temporary-directory creation fails. Report
  logs remain outside that root.
- Retained the exact `"680"` balance assertion: posture version 1 intentionally
  serializes Decimal quantities as strings. Coercing it to a number would hide
  a real output-schema regression rather than improve compatibility.

### 2026-10-16 - Clean-room prerequisite clarity

- Addressed source-review findings by declaring the scenario's standard Bash
  utilities and enforcing Python 3.10+/Node.js 20+ before installation. Older
  toolchains stop with a classified prerequisite diagnostic rather than
  appearing to fail an otherwise valid plugin contract.

### 2026-10-16 - Credential-free isolated installation proof

- Added the Tier-P/F1 `budget-guidance-solo` scenario using the established
  no-auth local-snapshot pattern. The candidate mounts read-only; only the
  budget payload and its local process utility are copied into a fresh
  disposable machine.
- All five phases pass: clean environment, self-contained stamp with no early
  runtime, first-use provision after deleting the container-local original,
  installed source/version and static/unavailable posture, and the installed
  extension's isolated fake-SDK contract.
- The initial scenario incorrectly expected tests inside the installed
  snapshot. That phase failed visibly; the corrected scenario supplies
  candidate-owned test fixtures while taking production extension files from
  the actual snapshot. The installer was not changed to ship tests.
- The owned container was removed with verified bounded-run cleanup. No host
  credential was borrowed, live session created, or host runtime updated.
  This is a Linux installation proof, not native Windows acceptance, live
  account qualification, release, or rollout. The scenario is ready for
  normal source review; the effort remains Active.

### 2026-10-16 - Foreground-session integration merged

- PR #7065 merged as `6ba614b9be86639011519d0fdecc4fdd4ce2dff1`
  after actual current-head approval and all three named managed merge checks,
  including the aggregate PR gate. No review, CI, or branch-policy bypass was
  used. The canonical Plan and Validation Plan were re-read after merge.
- The final focused bridge covers fourteen Node contracts and three Python
  cases, including actual entry capture, provider compatibility, and explicit
  rejection of incompatible quantity/observation forms. The earlier isolated
  core suite passed 443 cases with eighteen explicit platform/environment
  skips; the fixture runs separately where Node is present.
- Phase 6a is implemented, not live-qualified. The host API and raw-reset
  capability limits remain explicit; no extension reload, runtime update,
  account switch, provider account read, or service change was performed.
- Next is the remaining practical isolated-install validation gate. Raw-reset
  acquisition, live requesting-account proof, release, and authorized rollout
  stay open. Native Windows session-cue acceptance remains transferred to #6644.

### 2026-10-16 - Provider observation contract alignment

- Removed an unsupported `unknown` observation-kind enum identified by the next
  current-head review. Compared the entire provider enum allowlist with the
  existing Python reader; the remaining choices match its accepted contract.
- The provider fixture now rejects that value during acquisition. Its real
  generated provider capture is also parsed through the Python CLI, which
  accepts the supported observation and rejects a forged unsupported enum.
  Neither form grants live forecasting authority.

### 2026-10-16 - Capture serialization resource bounds

- The next current-head review identified allocation-before-check and duplicate
  success serialization. Replaced whole-object `JSON.stringify` with bounded
  incremental encoding that counts JSON escapes and UTF-8 bytes, stops early,
  rejects cycles and excess depth, and returns the already-serialized response.
- Added exact byte-boundary, escaping, surrogate, early-abort, cycle, and depth
  regressions. The Python bridge now diagnoses missing/duplicate fixture
  markers explicitly instead of raising an opaque iterator error.
- Kept fixture cleanup strict: unexpected removal is a lifecycle defect, not a
  reason to suppress every cleanup failure with force.

### 2026-10-16 - Capture producer/reader type alignment

- The next current-head review identified that exact string magnitude checks
  still admitted a form the existing Python normalizer rejects. Narrowed the
  transport to the incumbent number-only capture contract rather than
  broadening normalization or converting strings through floating point.
- The actual entry fixture now rejects a synthetic string quantity, and the
  Python bridge confirms the same form is rejected by the existing CLI.
  Numeric captures still remain caller-declared with no live forecasting.

### 2026-10-16 - Foreground capture review corrections

- Addressed current-head review findings in the implementation PR: the Node
  entry fixture now provisions its own temporary fake SDK and cannot import a
  live SDK under direct CI discovery; exact string/BigInt magnitude checks
  reject decimal quantities just above the numeric ceiling; unexpected
  argument-processing errors have a distinct sanitized diagnostic.
- The failed PR guard named the direct-discovery missing SDK dependency,
  confirming the fixture finding. No SDK installation, live reload, or review
  system remediation is needed.

### 2026-10-16 - Foreground-session integration implemented for review

- Added the optional `budget_guidance_session_quota` extension entry under the
  reviewed host contract. It joins the foreground session once, performs no
  startup reads, and uses only the public quota and optional account-status
  reads. Missing APIs return unavailable; no fallback client or internal
  credential surface exists.
- Isolated entry fixtures cover session/account changes, old SDK shapes,
  shared deadlines, late uncancellable reads, selected provider projection,
  redaction, and UTF-8 byte bounds. The entry-generated capture passes the
  existing CLI while remaining unverified and unable to enable forecasting.
- The bounded devcontainer suite passes (443 passed, 18 skips), with the
  Node-required fixture separately passing in the bounded local runner.
  The default Python image lacks Node, so no container qualification is
  claimed for that fixture. Independent review found no blocker.
- The adapter source, skill, manifest description, and related reference docs
  are updated. Live host enablement, quota/raw-reset evidence, release, and
  rollout remain separate gates; no runtime or account state was changed.

### 2026-10-16 - Foreground-session integration plan reviewed

- PR #7055 merged as `71b2d515fded40ef84601a5ec1b5a2628ec63ab0`
  after exact-head Copilot approval with no findings and the aggregate PR gate,
  source-attribution, and workflow-lockdown checks passing.
- The [host integration contract](host-integration.md) is now reviewed intent.
  Re-read the canonical Plan/Validation Plan and the focused contract after merge;
  implementation may proceed without changing its no-rollout boundary.
- No extension implementation or live host changes preceded this review.
  Next: the bounded public-SDK adapter and isolated entry-point/capture tests.
  Raw-reset acquisition, live capability proof, and rollout remain open.

### 2026-10-16 - Foreground-session host integration proposed

- Implementation is authorized through normal review, with rollout explicitly
  excluded. The [host integration contract](host-integration.md) specifies a
  plugin-owned, on-demand extension attached to the actual foreground session.
- The proposal uses only feature-detected public read APIs, bounded filtered
  capture data, and existing Python normalization. It adds no credential
  requests, private RPC fallback, subprocess, startup output, or worker control.
- Safe raw-reset acquisition and live capability proof remain open. An older
  host without quota get must report unsupported, not inherit an optimistic
  assumption from newer upstream SDK source.
- Land this plan before implementation. No live extension or runtime rollout
  is authorized by this proposal.

### 2026-10-16 - Credential-free requesting-session identity merged

- PR #7043 merged as `4cdaec318c81b9ba0ceb69cf26eb5f0340a58d61`
  after current-head Copilot approval and successful aggregate PR gate,
  source-attribution, and workflow-lockdown checks. The initial managed merge
  refused the pending aggregate gate; the author waited rather than bypassing it.
- Added opt-in public session authentication-status reads before and after the
  incumbent quota get, under one total deadline. Missing, unauthenticated,
  mismatched, unsupported, replaced, timed-out, and failed identities withhold
  all values. Managed-user logins and explicit enterprise origins are supported.
- Preserved the evidence limit: two matching status observations are not an
  atomic account/quota binding or proof of a third-party provider's billing
  identity. Cached provider freshness remains unknown, and no internal
  credential-bearing authentication object or new client is used.
- The bounded full Linux plugin suite passed 429 cases with eighteen explicit
  platform/opt-in skips. Final identity regressions passed 49 cases with verified
  cleanup. Review corrections cover missing/disappearing RPC capabilities and
  documented Enterprise Managed User underscores.
- Re-read the complete Plan and Validation Plan after merge. The library
  identity boundary is implemented, but live host adoption, safe raw legacy
  reset acquisition/reconciliation, remaining platform qualification, release,
  and authorized rollout keep the effort Active.
- Next: determine whether the current host exposes an already-held,
  credential-free session quota/reset surface. Do not create a global-default
  client, read credential unions, modify another author's PR, or relabel absent
  host capability as successful live acquisition.
- Host capability inspection found a supported foreground-session join and
  public authentication status in the examined bundled SDK, but no public
  quota-get or raw account-reset surface there. The newer upstream SDK contract
  is not proof that an older running host exposes it. Live host verification
  remains open; no private RPC, new client, credential read, or runtime rollout
  was used to manufacture that evidence.

### 2026-10-14 - Personal provider-report acquisition merged

- PR #6678 merged as `6e319fbb5a4b0c40a35cb441004b2e51df7e159e`
  after exact-head Copilot approval with zero findings and all three named
  required checks passing. Closed Phase 2's personal report acquisition slice.
- The adapter uses a caller-owned authenticated transport, verifies the
  selected login before the report read, and requires an explicit reporting
  month. Response, row, quantity, precision, and total-deadline bounds preserve
  explicit failures without credential acquisition or automatic retries.
- Report quantities remain distinct from billed currency and current budget
  entitlement. Personal billing excludes organization-managed licenses; no
  observation time or authoritative reset is invented. The inert budget
  reading withholds all numeric values even when report facts are available.
- The full bounded Linux suite passed 372 cases with eleven explicit skips.
  Final review-correction coverage passed all 65 report cases with verified
  cleanup. Corrections enforce size bounds before every status branch, preserve
  the ambiguity of rate-limited/forbidden 403 responses, and reject unsupported
  year syntax before network access.
- Re-read the Plan and Validation Plan after merge. The effort remains Active:
  requesting-account proof, legacy raw-reset reconciliation, remaining
  cross-platform validation, release, and authorized rollout are still open.
- Next: Phase 6's identity/reset boundary. The public SDK offers credential-free
  session authentication status, but its public quota projection does not expose
  raw legacy account reset metadata. Do not obtain that metadata by reading an
  internal credential-bearing authentication union; a safe host projection or
  an explicitly tracked unsupported boundary is required.

### 2026-10-14 - Optional routing composition merged; acquisition next

- PR #6673 merged as `7a89aece0c207c39b6dff23ffb5206d7a9441c53`
  after exact-head Copilot approval with zero findings and successful named
  PR-gate, source-attribution, and workflow-lockdown checks.
- Closed Phase 4. The delegation resolver optionally consumes bounded,
  owner-issued advice without importing a budget runtime or recalculating
  billing arithmetic. The owner bounds advice by field freshness, reset, and
  a 300-second snapshot age. Explicit choices and trial admission remain
  authoritative; no advice changes model qualification or blocks launches.
- Account totals and ordinal model ranks do not establish per-task
  affordability. The output explicitly leaves that fit unknown and never
  fabricates a cheaper candidate or worker-count estimate.
- Full bounded Linux suites passed 65 routing cases and 324 budget cases,
  with three and eleven explicit platform/tool skips respectively and
  verified cleanup. Corrected a discovered parity-test prerequisite: comparing
  Bash and PowerShell requires both interpreters. Native Windows acceptance
  remains separately transferred to #6644, not credited by these results.
- Re-read the Plan and Validation Plan after merge. Provider acquisition,
  independently attributable requesting-account evidence, remaining platform
  validation, release, and authorized rollout keep the effort Active.
- Next: resume Phase 2 provider acquisition and its explicit unavailable,
  unauthorized, empty-report, and freshness semantics. Keep API identity and
  usage quantity separate from included-credit entitlement and reset authority.

### 2026-10-14 - Exact-session delivery merged; routing boundary next

- PR #6646 merged as `d29ee82c3dd46a5fe9ad36235903fb0d4f4fad46`
  after current-head Copilot approval and the required PR gate,
  source-attribution, and workflow-lockdown checks passed.
- Closed Phase 3's implementation/publication boundary. Review corrections arm
  the POSIX deadline before payload path resolution/import, test all five
  directory levels with synthetic reparse attributes, and include asynchronous
  PowerShell stdin delivery within the writer's single deadline.
- The bounded Linux session-delivery lane passed 46 cases with three explicit
  platform/tool skips and verified cleanup. Earlier full-plugin and source
  guards remain recorded; no skipped PowerShell/native execution is credited
  as a pass.
- Native acceptance remains transferred to #6644. That objective also owns the
  reviewed witness-only window/focus attribution defect: unrelated desktop
  processes must not be counted as fixture descendants. The source receipt
  for the earlier external-reader launch remains source-specific.
- Re-read the complete Plan and Validation Plan after merge. The effort stays
  Active; provider acquisition/account proof, routing, release, and authorized
  rollout remain open.
- Next: Phase 4 routing composition through the current delegation owner,
  `agent-conduct-guidance`, not the deprecated `delegation-guidance` placeholder.
  Keep eligibility and explicit operator choices authoritative, consume the same
  resolved posture optionally, and do not infer per-task prices or new model
  eligibility from account totals.

### 2026-10-13 - Windows acceptance transferred to a tracked objective

- At the operator's direction, transferred the new session-cue desktop proof
  and unresolved reader-mode deadline failure to
  [#6644](https://github.com/ThomasMichon/copilot-extensions/issues/6644).
  Continue the portable session-delivery slice through normal review and CI;
  deferral does not credit a native pass or relax its acceptance assertions.
- The bounded native run reported seven passes and two failures with verified
  supervisor cleanup. Reader acquisitions reached the unchanged deadline with
  no established cause. The cue collector incorrectly read configuration as
  process evidence; it now reads only the two literal process-record files.
- Resolved virtual-environment launchers to the direct base console interpreter
  and added direct writer-parent checks, so outer Job cleanup cannot hide a
  redirector child. Forwarding-only test timing output survives failed-run
  cleanup without changing production reader limits.
- The exact-source follow-up could not reach the former interactive validation
  session. No replacement session, service repair, snapshot patch, or
  pass-chasing retry was performed. Native proof remains owned by #6644.
- Linux implementation and source guards remain verified. Current-head review,
  provider/account proof, routing, release, and authorized rollout remain open.
  The effort stays Active.

### 2026-10-13 - Bounded exact-session posture delivery

- Implemented Phase 3's launch-time cue through an output-free writer and two
  reviewed projection declarations: a minimal file pointer and a separate static
  advisory boundary. The owning payload loads its pure posture source without
  provisioning a runtime, refreshing a provider, or granting any reader.
- Reused status configuration and posture resolution, including attributable
  sources, capture times, freshness, contradictions, and explicit failures.
  Configuration reads are regular-file-only and bounded; opaque adapter errors
  and detailed arrays stay out of the computed cue.
- Bounded the entire UTF-8 cue to 4096 bytes and the suite's 1024-token heuristic.
  Oversize evidence becomes explicit unavailable data with all values withheld.
  Fresh and resumed writes atomically replace only the requesting session's
  file and refuse directory symlinks/reparse points.
- Independent design critique found no blocking flaws. It prompted an internal
  five-second POSIX process deadline in addition to the outer hook bound, plus
  explicit native-fixture provenance. The PowerShell writer already suppresses
  console creation, drains both output streams concurrently, and has its own
  bounded timeout/cleanup path.
- Added an opt-in native session-cue mode to the existing Windows desktop
  witness. It retains the external-reader lane's limits/assertions and adds two
  cue cycles plus production-wrapper timeout cleanup. Exact-source native
  acceptance for the new launch path is deferred to #6644; earlier
  external-reader evidence is not used as proof of this hook.
- Publication, provider/account proof, routing, release, and authorized rollout
  remain open. The effort stays Active.

### 2026-10-13 - External-reader contract merged

- PR #6450 merged as `35738f6e095776c824789c37929a8680688688df` after
  exact-head Copilot approval with zero open findings and both required checks
  passing. The earlier merge attempt correctly refused the still-pending PR
  gate; no readiness bypass was used.
- Closed the external-command implementation and publication boundary, with
  invocation-owned grants, bounded output/deadlines, explicit failures, and
  retained source/capture attribution. Unrepresentable Decimal JSON is
  contained at external and file-input parsing boundaries.
- Added runtime-only acquisition provenance so direct library and CLI
  evaluations reject captures later than their evaluation instant. Default CLI
  evaluation is sampled after acquisition; explicit historical evaluation
  remains authoritative and manual/static semantics are unchanged.
- POSIX cleanup now uses an isolated supervisor outside an atomically spawned
  reader group, retaining the reader root with non-reaping `waitid(WNOWAIT)`.
  Explicit control requires group teardown, root reap, a private cleanup
  acknowledgment, and successful host completion. Neither a pipe close nor
  ordinary zero exit alone proves cleanup.
- The bounded full Linux suite passed 270 cases with seven platform/opt-in
  skips; the fast lane passed 19 cases with four skips. The real installer
  fallback matrix is outside the guard lane. Native Windows launch/Job evidence
  remains credited to the exact recorded source; the subsequent parsing and
  POSIX changes did not alter that launch path or its native witness.
- The effort remains Active. Provider/account identity, native macOS lifecycle
  evidence, routing, release, and authorized rollout remain open.
- Next: Phase 3's bounded session-start posture cue and exact-session delivery.
  Reuse the same pure posture without granting hooks executable authority,
  introducing a cross-plugin aggregator, or loading detailed references.

### 2026-10-13 - External-reader native acceptance and safe group ownership

- Verified the native Windows lane on exact source `1b8da8b66`: six passed,
  zero failed/skipped, with an interactive desktop and supervisor cleanup.
  Two successful console-descendant cycles and timeout cleanup retain the
  original acquisition limits and acceptance assertions. Five grant cases cover
  trailing-name batch aliases and executable streams.
- Independently matched the executed native archive to the authoritative Git
  archive with its recorded prefix, plus the reader and witness file hashes.
  Earlier source snapshots failed their first acquisition; the cause remains
  unproven. This receipt credits the literal current-source witness only,
  not a relaxed retry or an inferred historical repair.
- Hardened POSIX cleanup against ignored `SIGCHLD` and foreign waiters: the
  isolated group owner stays alive until control-pipe EOF and terminates its
  own live group. The caller never signals a numeric PID/group after ownership
  may be lost; unexpected owner exit refuses cleanup confirmation.
- Publication review and required checks are still pending for the latest
  corrections. Provider/account identity, native macOS lifecycle evidence,
  session delivery, routing, release, and authorized rollout remain open.

### 2026-10-13 - Bounded external-reader implementation

- Implemented the Phase 2 external-command contract: configuration holds only
  adapter ID, source, and field authority; execution requires an invocation-owned
  operator grant. Acquired readings reuse the existing resolver and arithmetic.
- Kept output/deadline limits, unavailable/error states, source and capture
  validation, diagnostic redaction, and owned process cleanup explicit. Review
  regressions cover option-presence validation, host-interpreter refusal, missing
  configuration, and preservation of primary failures alongside cleanup errors.
- The full contained plugin suite reports 253 passed and four platform skips.
  Linux-native lifecycle evidence is recorded; Windows and macOS native lifecycle
  validation remain open, with unsupported capabilities refusing execution.
- Implementation is complete for this contract, not for the provider API
  adapter, publication gate, live-account identity, release, or authorized rollout.
  The effort remains Active; the merge receipt will be recorded after landing.
- Next: continue provider acquisition and requesting-account proof, then current
  session guidance and routing integration. Do not grant repository data command
  authority or treat captures as live provider refresh evidence.

### 2026-10-12 - Same-period cycle-average pacing

- PR #6417 merged as `8b21c9788bab1fa492a678239b66c9bae4da34a2` after
  current-head Copilot approval with zero open findings and successful required
  checks. The implemented pacing slice is landed; the effort remains Active
  and release, authorized rollout, and live-account proof are not claimed.
- Qualified the selected provider's user-scoped AI-credit monthly usage against
  its authoritative account consumption, reset, observation ordering, and
  freshness. Missing cycle starts and incompatible evidence withhold the rate;
  no previous allocation or calendar-derived period supplies a default.
- Reused posture arithmetic for explicitly labeled cycle-average estimates,
  without presenting one snapshot as a measured daily/weekly rate or settlement
  watermark. Recommendations remain advice-only and cannot infer a worker count
  from account totals, change workers, or block operator work.
- Preserved filesystem error causes for quota captures while retaining opaque
  JSON-parse diagnostic redaction.
- Added missing/null monthly-enum regressions so absent rate evidence preserves
  valid account balances, plus a real missing-capture-path regression that
  preserves lookup causes while retaining regular-file rejection.
- Live provider acquisition and independent selected-account proof, raw legacy
  reset reconciliation, provider/external adapters, launch delivery, routing,
  cross-platform validation, and release/rollout remain open.
- Next: resume Phase 2 through a bounded external-reader contract. Keep
  invocation authority operator-owned, deadlines and output bounded, and
  missing/unauthorized/error evidence distinct from numeric success.

### 2026-10-12 - Provider observation and reset evidence

- PR #6406 merged as `d80fb34e5cee33a75ac1c5fbebfb49689e9f891e` after
  current-head Copilot approval with zero open findings and successful required
  checks. This completes the provider-evidence normalization slice, not live
  provider acquisition, release, rollout, or the broader effort.
- Added explicit provider/quota selection over the incumbent SDK projection.
  Provider acquisition, access, capacity, observation kind, quantity authority,
  and units remain independent; unsupported or ambiguous evidence does not
  fall back to compatibility counters.
- Compared raw provider budget reset metadata against compatibility snapshots.
  Missing, estimated, past, synthetic, or conflicting dates remain diagnostic
  states rather than inferred billing-cycle boundaries.
- Qualified incumbent account observations reuse existing posture arithmetic
  for sustainable pace. Capture files stay unverified and cannot enable that
  calculation. Same-period rate evidence, forecast, routing, and launch delivery
  still remain open.
- Review exposed an unlimited-entitlement freshness bypass. The shared
  observation validation now covers finite and unlimited evidence alike; eight
  regressions fail before the fix, and the corrected plugin suite passes.
- Next: preserve capture filesystem failure diagnostics, then add attributable
  same-period cycle-average estimates and advice-only pacing. Keep measured
  daily/weekly rates, unknown cycle starts, and live-provider proof distinct.

### 2026-10-12 - Session-owned quota acquisition slice

- PR #6384 merged as `f693b4dae60638906dfd0a8c59a003b5edb7c222` after an
  exact-head Copilot approval with zero open findings and successful required
  checks. This lands the acquisition contract and skill, not a live provider
  forecast or deployment. The effort remains Active.
- Added an on-demand skill, bounded incumbent-session SDK quota helper, and
  allowlisted capture-inspection CLI. The helper refuses mismatched requesting
  sessions before RPC and never creates, refreshes, resumes, or stops a client.
- Distinguished cached session projection from provider observation freshness.
  Runtime quota values retain unit, unlimited entitlement, reset, runtime, and
  session attribution diagnostics; fresh read timestamps do not become fresh
  provider evidence.
- Deliberately left forecasting and concurrency advice unavailable for these
  cached readings. Raw account reset reconciliation, independently attributable
  provider freshness, same-period rate evidence, and integration remain open.
  This is a partial Phase 6 slice, not effort completion.
- Independent review identified that cached counters must not override an
  explicit provider quota denial. Added boolean validation and withheld all
  budget values on denial, including conflicting unlimited entitlements; the
  new regressions fail against the original normalization before passing with
  the correction.
- Next: evaluate provider-owned observation and reset evidence separately from
  compatibility snapshots, retaining explicit partial/unsupported results and
  the read-only pacing boundary.

### 2026-10-10 - Quota helper planning and publication reliability

- Added session-attributed quota-helper and advisory pacing intent with variable
  monthly entitlement and an explicit warning-not-blocking boundary.
- Removed a publication blocker caused by ignored artifacts of retired vendor
  trees. Shared discovery now preserves malformed source-bearing copies and
  excludes artifact-only remnants across synchronization and publication gates.
- Reduced automatic review-request amplification. The operator's later
  simplification supersedes the intermediate polling design: wait five minutes,
  inspect live review activity, and nudge once only if needed. There is no
  post-nudge polling or seat inference. Repository tokens perform reads; the
  licensed account credential performs only the write. Existing native-review
  trust policy is unchanged; provider reset/backoff errors remain explicit.

### 2026-09-05 - Kickoff

- Public issue #2137 claimed the new delta after confirming #2014 already owns
  evidence-calibrated model eligibility, routing policy, and outcome provenance.
- The proposed vision extension makes finite budget posture a first-class input
  while preserving `budget-refines-but-never-qualifies` and
  `unavailable-is-not-zero`.
- The architecture selects a new independently usable `budget-guidance` plugin
  and composes it with existing delegation-guidance and context-injection
  ownership instead of duplicating either.

### 2026-09-05 - First runtime and posture slice

- Added the independently installable `budget-guidance` runtime CLI with
  generated payload-local invocation, versioned installers, bootstrap
  reconciliation, and a static command catalog. Context contribution remains
  deferred.
- Added strict version 1 configuration, reading, and posture schemas; inert
  static adapters; deterministic field authority; attributable contradictions;
  and explicit unavailable, error, stale, and contradictory states.
- Added pure balance, horizon, sustainable-rate, daily-ceiling, projection, and
  warning-band calculations plus JSON and human status from one posture.
- Generalized payload-invocation owner validation to support lowercase runtime
  plugin ids outside the core `agent-*` installation-cell family.
- Focused tests and repository contract guards pass for this slice. Provider,
  external-command, context-delivery, and routing-composition work remains open.

### 2026-09-05 - Independent review corrections

- Anchored reset horizon and projection to posture evaluation time rather than
  the newest source capture time, and made an elapsed budget period stale until
  a future rollover contract supplies the next period.
- Replaced expiry-instant addition with age comparison so arbitrarily large
  validated freshness durations and near-maximum timestamps cannot overflow.
- Added posture and CLI regressions for elapsed reset periods, huge freshness,
  and near-maximum timestamps.

### 2026-09-05 - Numeric and bootstrap hardening

- Bounded budget quantities to a provider-neutral `1e18` domain so extreme
  JSON exponents are rejected before Decimal arithmetic.
- Converted timezone-normalization overflow at datetime boundaries into strict
  modeled configuration errors.
- Made both installers acquire or resolve standalone uv before requiring an
  ambient Python, request an explicit compatible interpreter from uv, and use
  system Python only as fallback.

### 2026-09-05 - Release-candidate hardening

- Bounded freshness and authority integers before conversion so extreme JSON
  exponents fail quickly as modeled configuration errors.
- Replaced float timestamp sorting with stable direct datetime ordering,
  preserving microsecond recency through year 9999.
- Added a shell-native generated command-catalog mode and Python-independent
  POSIX first-session stamp path, while retaining PowerShell catalog parity.

### 2026-09-05 - Installation contract closure

- Made POSIX stamp copy the exact owning payload into the same per-version
  snapshot model as PowerShell and removed cross-marketplace wildcard fallback.
- Made the Windows compatibility wrapper serialize first-use provisioning on
  the runtime-root lock and re-resolve after lock acquisition, preventing
  duplicate concurrent installs.

### 2026-09-05 - Python-less update reconciliation

- Made POSIX session bootstrap compare deployed and payload versions with
  bounded shell-native parsing, so an older valid runtime is reconciled even
  when no ambient Python command exists.
- Added a dev4-to-dev5 Python-less update regression and confirmed the
  PowerShell bootstrap already performs native JSON version comparison.

### 2026-09-05 - POSIX self-stage option parity

- Preserved parsed action, custom install root, and force state across POSIX
  self-staging through dedicated environment values without command evaluation.
- Added installed-payload regressions proving a custom root is retained and a
  forwarded force request rebuilds only that root; confirmed PowerShell already
  forwards its bound parameters safely.

### 2026-09-05 - PowerShell self-stage quoting

- Wrapped staged PowerShell `-File` launches in an encoded invocation with
  literal script and argument values, avoiding `Start-Process -ArgumentList`
  re-tokenization for paths containing spaces.
- Added an executable installed-payload regression with spaced profile,
  marketplace, and custom runtime paths, covering stamp, normal install, and
  force forwarding.
