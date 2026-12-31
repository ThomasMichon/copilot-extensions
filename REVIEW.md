# Review guidance — copilot-extensions

This file is read by GitHub Copilot code review specifically (this repo's
The review job in `.github/workflows/workflow-lockdown-guard.yml` requests it,
non-blocking, on
every PR targeting `dev` authored by an invited collaborator (a Maintainer or
Contributor; outsiders get no automatic request) — see CONTRIBUTING.md's "Contribution flow" for
why the ruleset-native `copilot_code_review` auto-review rule was removed
instead of used;
`main`'s ruleset never requests Copilot review at all, since only the
promotion pipeline's own automated snapshot PR ever targets `main`, and
re-reviewing regenerated, already-validated content there is redundant) —
see [Customizing Copilot's reviews with custom
instructions](https://docs.github.com/en/copilot/how-tos/use-copilot-agents/request-a-code-review/use-code-review#customizing-copilots-reviews-with-custom-instructions).
Unlike [`.github/copilot-instructions.md`](.github/copilot-instructions.md)
(which also shapes Chat and the coding agent), this file's guidance is
review-only.

The full guides remain [`AGENTS.md`](AGENTS.md) (development guide),
[`CONTRIBUTING.md`](CONTRIBUTING.md) (contribution boundary & contributor
process), [`docs/pipelines.md`](docs/pipelines.md) (CI/CD gating &
versioning), and [`docs/patterns/README.md`](docs/patterns/README.md) (the
numbered design principles and binding design invariants) -- those are the
standing review authority; this file is a lens for applying them
specifically when reviewing a pull request, not a replacement for them.

## Directives for the automatic code-review agent

- **Review the outcome, not a task list.** Start with the intent and
  acceptance boundary in [CONTRIBUTING.md](CONTRIBUTING.md#self-review-against-reviewmd-before-opening-a-pr).
  On the first pass trace the actual caller, changed behavior and tests,
  including the relevant failure path. Group concrete findings by cause
  across affected callers in this pass. Give the location, trigger, impact
  and smallest useful correction or proof. Don't expand a bounded change
  into unrelated redesign work.
- **Continue the conversation.** Check all prior threads against the current
  head, then focus on the delta and affected callers. Use the same thread
  for the same cause and remedy where supported. Distinguish a regression
  from a previously missed defect and report either when material. Separate
  fixed, still blocking, newly blocking and optional items. **No new findings
  does not mean no open blockers.** Apply the existing verdict rules below.
- **Installer fixes and efforts retain the replacement goal.** Apply
  [authoritative runtime replacement](visions/installer/README.md#authoritative-runtime-replacement)
  and CONTRIBUTING.md's Contract impact assessment to bug fixes, plans and
  implementation alike. Incoming readiness plus complete current selection is
  installation success; old recovery, custody/provenance, capability support,
  stale fences and predecessor cleanup cannot become manual-update vetoes.
  Check automatic-only inhibition, preserved state/sessions and mutation-time
  current-generation/central-role protection for delayed retirement. Distinguish
  a normative contract amendment from a claim of implemented adoption; do not
  demand runtime realization in a review-first intent PR.
- **Flag any PR whose base is `main` directly.** `main` is regenerated
  wholesale by this repo's own CI promotion pipeline
  (`.github/workflows/validate-and-promote.yml`, dev-branch-release-pipeline
  effort, ThomasMichon/copilot-extensions#3336) via an automated snapshot PR: base
  `main`, head branch matching `release/promote-<run id>`, authored via the
  `APERTURE_RELEASE_TOKEN` fine-grained PAT (a personal token minted under
  the maintainer's own account -- this repo has no separate bot identity --
  so the PR's author is `ThomasMichon`, not a bot login). The other three
  legitimate shapes are a workflow-file-ONLY bootstrap PR by the repo owner
  (workflow_run-triggered workflows resolve their own YAML from `main`, so a
  fix to `.github/workflows/*.yml` occasionally must land there directly),
  and `rollback_release.py`'s own
  pause/resume state-commit PR (branch name `release-pipeline/state-*`,
  same PAT, whose diff is never anything but the one pipeline-state JSON
  file) and its revert rollback PR (branch name
  `release-pipeline/rollback-*`, same PAT, a single mechanically generated
  `commit-tree` commit -- recognized by branch name plus commit count,
  since its diff is deliberately not single-file) --
  `main-gate` (base-branch-reminder.yml) enforces this by diff content (or commit count for
  the revert shape), not by admin bypass;
  see ThomasMichon/copilot-extensions#3622-erratum for the incident that
  prompted the hardening. Contributors always target `dev` — a PR whose
  base is `main` and that matches none of these four shapes is not a
  legitimate use of
  this repo's PR flow (the repo's own CI has a hard guard checking exactly
  this, but that only fails the build; this comment is the visible signal
  on the PR itself, since Copilot review is disabled on `main`'s ruleset --
  the hard block is the sole gate). Post this comment, verbatim, exactly
  once per PR (do not repeat it on subsequent review passes of the same PR):

  > This PR targets `main` directly. `main` only ever moves via this
  > repo's own CI promotion pipeline (dev-branch-release-pipeline effort,
  > `.github/workflows/validate-and-promote.yml`) from a `release/promote-*`
  > branch, a workflow-file-ONLY bootstrap PR, or
  > `rollback_release.py`'s own state-commit/revert PR. Please retarget
  > this PR's base branch to `dev` — see `docs/pipelines.md` § Release & Versioning.
- **Scope to the diff.** Review the code the PR actually changes. The repo
  carries pre-existing style debt — do **not** demand repo-wide cleanup or
  flag untouched code.
- **Plan-stage effort docs are specifications, not implementations — don't
  demand mechanism pre-validation.** A PR touching `efforts/**/README.md` or
  a phase sub-doc precedes any code change; its job is to state
  requirements and name a validation obligation, not to pre-solve every
  downstream interaction a future implementation PR will actually exercise
  against real tests. Flag a plan that is internally contradictory, that
  omits a requirement whose absence would make the design unsound on its
  face (a known invariant it would violate, a known failure mode with no
  stated mitigation), or that defers a decision without naming the
  validation obligation that will prove it was handled correctly once
  implemented. Do **not** keep requesting a textual precedence analysis, a
  specific algorithm, or a storage/retention policy be spelled out in prose
  once the plan already (a) states the requirement, (b) rules out an
  unsafe approach by name, and (c) carries a corresponding Validation Plan
  item — that level of design is validated by the implementation's own
  code and tests, not adjudicated sentence-by-sentence in a planning
  document. (Observed pattern: ThomasMichon/copilot-extensions#4974 and
  #4995 each reached 10+ review rounds on one plan-stage effort doc, each
  round finding a genuinely real but increasingly narrow mechanism-level
  gap — version-comparator precedence, snapshot retention, provenance-
  capture plumbing — each appropriate for an implementation PR's own code
  review, not a pre-code plan still being drafted.)
- **Concrete over cosmetic.** Prefer flagging concrete violations of
  `AGENTS.md`'s and `CONTRIBUTING.md`'s standards over stylistic nitpicks.
- **Proportionate safeguards, reliable cooperation.** Apply CONTRIBUTING.md's
  "Proportionate safeguards and reliable cooperation" to both the implementation
  and your recommendations. Favor lean, working inter-process cooperation
  within established OS/identity access controls, closed or private endpoints,
  and trusted sources and destinations; local reachability is not authority.
  Trust authorized agents' reasonable decisions within their delegated scope.
  Before requesting additional hardening, identify a concrete threat or failure,
  its boundary and impact, and why the proposed check is worth its complexity,
  latency, CPU, lock-contention, recovery, and interoperability cost.
  Hypothetical equally privileged hostile local peers alone do not justify
  blocking legitimate communication. Cheap revision identifiers, integrity
  hashes and ownership receipts remain useful for stale work, corruption and
  wrong-target actions; do not escalate routine authorized IPC into
  exact-hash/exact-head attestation or proof chains without a specific need
  simpler checks cannot meet. **Do not request extra per-call re-checks,
  uncached filesystem or Git re-scans, extra subprocess wrappers, or wider lock
  holds unless a concrete failure boundary requires them and cheaper caching,
  invalidation, or short critical sections cannot satisfy it.** Continue to flag
  actual authorization, consent, privacy, destructive/data-loss, stale-process,
  wrong-owner, corruption/race and test-correctness defects. This lens does not
  waive existing safeguards, binding invariants, or review/release/CI gates,
  and does not require public execution artifacts.
- **No distributed positive-proof or cross-network atomicity demands.**
  Multi-part networked boundaries (local daemons, SSH transports, remote
  Session Hosts, containers, CodeSpaces, peer bridges) cannot guarantee
  zero-window cross-boundary atomicity, and demanding distributed
  "positive-proof" protocols, remote proof-of-death censuses, or multi-step
  cross-machine fences trades working reliability for fragility and permanent
  lockouts. Anti-retry safety belongs to **caller-supplied deduplication /
  idempotency keys** plus **receiver tolerance for parallel and duplicate
  requests** (converging concurrent creates/ensures on the existing target,
  deduplicating matching keys while queueing distinct concurrent submissions,
  and keeping stop/reattach idempotent), paired with **live rediscovery from
  target registration state**
  rather than fail-closed "pending forever" locks when a peer is unreachable.
  Do **not** block a PR for theoretical cross-network race windows, absence of
  distributed proof-of-death or negative-absence chains, or non-atomic
  multi-hop teardown when dedup keys, duplicate tolerance, and rediscovery
  handle retries safely. Continue to flag missing dedup-key handling on
  retriable mutating APIs, local state corruption, broken PID-identity checks
  on local kill paths, and real authorization or secret-exposure defects.
  Distinguish a normative guidance or vision amendment from runtime adoption,
  and evaluate follow-up simplification PRs against the updated vision rather
  than re-enforcing retired positive-proof custody mechanisms.
- **`agent-bridge` and `agent-dispatch` `core_v2` state-machine invariants.**
  Whenever a PR touches `plugins/agent-bridge/src/agent_bridge/core_v2/`,
  `plugins/agent-bridge/src/agent_bridge/session_activity.py`,
  `plugins/agent-bridge/src/agent_bridge/routes/sessions.py`, or
  `plugins/agent-dispatch/src/agent_dispatch/core_v2/`, review it directly
  against [`docs/patterns/state-machine-coordination.md`](docs/patterns/state-machine-coordination.md):
  - **Turn-idle is never quiescence:** flag any code that equates
    `status == "idle"` with parkability/idle-reaping, bypasses any of the 8
    async obligation classes (`reattach_pending`, `adopted_turn`,
    `active_background_tasks`, `active_background_shells`, `active_schedules`,
    `active_subscriptions`, `pending_queue`, `pending_interaction`), uses
    `force=true` on a conditional/speculative park path, or drops HTTP `409`
    (`BridgeSessionBusyError`) restoration back to `STARTED`.
  - **Single state ownership:** flag direct `._state` mutations outside
    `core_v2/actor.py` and `core_v2/actor_lifecycle.py`, raw SQL
    `UPDATE tasks SET ... status = ...` outside `TaskStoreV2` store modules,
    or startup reattach paths that clobber a durable `RUNNING` session row to
    `IDLE` before Host confirmation (`turn_in_flight=False` and
    `turn_tracking_reliable=True`).
  - **State-gated sends & resume ordering:** flag sending directly into a
    `stopped`/`stopping` session without explicit resume rejection or racing a
    resume against an in-flight stop.
  - **Boundary isolation:** flag cross-plugin internal imports between
    `agent_bridge` and `agent_dispatch` `core_v2` or any re-introduction of
    retired custody/fencing modules (`spawn_reservation_machine`,
    `supervisor_startup_fence`, `bridge_native_settlement`,
    `acquisition_receipts`).
  - **Release-gate coverage:** when a state transition, quiescence obligation,
    or coupling rule changes, require matching updates to the promotion-gated
    invariant tests in `tools/promotion_unit_tests/`.
- **CLI surface discipline, retired paradigms, and KillSwitch GUID revertibility.**
  Apply [`docs/INVARIANTS.md`](docs/INVARIANTS.md) and
  [`docs/COMPATIBILITY.md`](docs/COMPATIBILITY.md):
  - **No unapproved flat CLI or daemon sprawl:** flag PRs that expose internal
    daemon/IPC/UI helpers as new top-level `agent-*` subcommands, mix
    interactive `[TTY]` flows into headless `[DATA]`/`[PROC]` commands without
    refusing when `COPILOT_AGENT_SESSION_ID` is set, omit `--dry-run` on new
    consequential mutating verbs, or introduce stdin-blocking shell guards.
  - **Do not re-enforce retired paradigms:** never ask a contributor to add
    `installation-cells` provenance hashing, plugin runtime self-provisioning,
    `live-sessions` registrations, `effort-agendas` cursors, CLI `--expected-*-nonce`
    flags, or mechanical 1,000-line `_core()` reverse-import module splits.
  - **Honor GUID-gated incremental revertibility:** when a runtime behavior
    change wraps new logic in `if not killswitch.tripped("<guid>"): ... else: <old>`,
    verify the `else:` branch preserves the prior behavior cleanly and the GUID
    is registered for post-bake cleanup.
- **Lead with the highest-signal miss: the changefile requirement.** For any
  changed plugin *payload* in a PR targeting `dev`, verify a pending
  changefile names it (`python tools/changefile.py add --plugin <name>
  --type <major|minor|patch|dev> --comment "..."`) — a missing changefile
  means the CI promotion pipeline has nothing to bump for that plugin when
  it next regenerates `main`, so the marketplace silently keeps serving the
  old version. This replaced the old three-file hand-bump convention:
  contributors no longer hand-edit `plugin.json` / `pyproject.toml` /
  `marketplace.json` version fields themselves — the promotion pipeline's
  `tools/accumulate_bumps.py` writes the real version numbers mechanically
  when it consumes pending changefiles. Do not ask for a hand-bumped
  triplet on an ordinary PR; that is now only correct on the pipeline's own
  generated snapshot commit.
- **Tests for runtime logic.** Flag PRs that change a runtime plugin's logic
  without adding or updating that plugin's `tests/`.
- **Review reproducible test flows, not demands for public evidence.** When
  validation coverage is missing, ask for a focused test or a reproducible
  flow: safe prerequisites, commands or steps, and expected assertions for
  the behavior being changed. Do not require submitters to post execution
  receipts, logs, screenshots, recordings, environment inventories, or other
  artifacts into PR descriptions, comments, or attachments. Their absence
  alone is not a correctness finding or an additional approval gate.
  Reviewers and maintainers own checking available CI and, where needed,
  running the flow in an authorized isolated environment; do not shift that
  responsibility into a demand for the author's private environment or data.
  Keep reproduction inputs synthetic or safely redacted, and treat voluntary
  artifacts as optional context, not a publication obligation. A test flow
  defines how to verify behavior; it does not assert that execution passed.
  Continue to flag concrete defects and missing or inadequate test coverage,
  and honor actual required checks and documented validation obligations
  without inventing a separate public-evidence requirement.
- **Test portfolio growth.** Flag new exhaustive matrices, repeated process
  startup, or specialized suites added unconditionally to required PR CI.
  Require path gating, a focused smoke contract, and a scheduled/manual
  exhaustive lane. Do not recommend pooling where real process boundaries
  are the behavior under test.
- **GitHub Actions workflow efficiency (`.github/workflows/*.yml`).** Apply
  `docs/patterns/github-actions-workflows.md` whenever a PR adds or edits a
  workflow. Treat throughput and queue-starvation regressions under GitHub's
  20-job / 5-macOS concurrency ceiling as **Medium/High (blocking)** findings:
  - **No broad catch-all PR triggers for non-required suites:** flag any new or
    widened `pull_request` workflow that omits `paths:` or matches whole-tree
    catch-all globs (`plugins/**`, `libs/**`, `services/**`,
    `worktree-manager/**`, `fleet-manager/**`, `**`) outside the core required
    `ci.yml` / `pr-signal.yml` workflows. Specialized and integration suites
    must scope `pull_request.paths` tightly to their own harness/surface files
    and rely on daily `schedule` + `workflow_dispatch` for full-roster runs
    (`CONTRIBUTING.md` "Test Portfolio Discipline").
  - **Concurrency, caching, and PR timeouts:** flag missing `concurrency:`
    cancellation on PR or `pr/**` push workflows, path-filtered `pr/**` push
    triggers (use `pull_request` so rebases do not fire on merged `dev`
    commits), `astral-sh/setup-uv` steps on PR workflows missing explicit
    `enable-cache: true` (or an explicit justified `enable-cache: false` for
    cold-cache tests), and PR jobs with literal `timeout-minutes > 60`.
  - **VM consolidation & hops:** flag multi-plugin job fan-out without
    changed-files gating, separate VMs for fast self-test/selection steps that
    belong on an existing same-OS job, >4 macOS jobs, unnecessary serial
    `needs:` hops within the same trust/environment boundary, and over-broad
    `workflow_run` or frequent (<6h) schedules. Do not recommend weakening a
    security or privilege boundary to save a hop.
- **Performance impact.** For launch, hook, callback, repeated-scan or
  process-producing changes, apply CONTRIBUTING.md's Performance impact
  contract and `docs/patterns/performance-measurement.md`. Check actual blocking
  work and evidence reuse, not just resident counts or watchdog limits.
  Instrumentation must not introduce synchronous export or per-event children,
  except for the performance pattern's explicitly bounded standalone
  command-error persistence boundary. Verify every condition of that exception;
  it never permits recurring reporters or an extra helper on success.
  Missing native measurements are not a passing budget; do not require private
  execution artifacts or add effectful matrices to required unit-only CI.
- **Performance- and reliability-critical hooks, daemons, and extensions
  (`hooks.json`, background loops, and `extension.mjs`).** Whenever a PR adds
  or modifies a `hooks.json` entry, a hook script, a polling/reconciliation loop,
  a state lock, or an `extensions/**/extension.mjs` module, apply
  `docs/patterns/hook-architecture.md`,
  `docs/patterns/cold-spawn-latency-budget.md`, and
  `docs/patterns/performance-measurement.md` as a high-priority review pathway
  and actively reject slowness added in the name of "safety":
  - **`sessionStart` consolidation & storm prevention:** flag new
    `bootstrap-check`, version-check, or installer-launching hooks; flag
    per-session `register-*` drop-in hooks where cached on-demand active-plugin
    discovery applies; flag `sessionStart` writers whose output is static (route
    to a plugin rule, `rules/<topic>.mdc` with `alwaysApply: true`); and
    challenge any new per-plugin `sessionStart` entry
    rather than integrating into `agent-worktrees`' single consolidated pass.
  - **`preToolUse`, `postToolUse`, and `sessionEnd` hot paths:** require a
    tight `matcher` kept in sync with handled tool names; flag synchronous
    Python, `uv`, network, or `git` history spawns on tool invocations (except
    an allowlisted `binstub-runtime` policy call bounded per
    `docs/patterns/hook-architecture.md#allowed-exceptions`); flag `sessionEnd`
    work that risks exceeding the host's 1.5 s shutdown budget; require bounded
    timeouts, minimal I/O, and fast degraded responses (`{}` or no-op) when a
    backing daemon or published file is missing or busy.
  - **Aggressive / coarse shared-data lock holds:** flag any shared-state,
    record, or SQLite critical-section lock held across subprocess spawns,
    `git` commands, network I/O, or directory walks. Shared-data locks guard
    short state transitions only (snapshot under lock, compute lock-free,
    commit atomically or with CAS) so background reconciliation cannot starve
    hot-path hooks into `state-lock-busy` blindness or timeouts. Preserve
    dedicated singleton, cutover, and installation ownership leases (per
    `docs/patterns/graceful-daemon-cutover.md`) that serialize lifecycle
    transitions without blocking hot-path readers.
  - **Defensive uncached refreshes & backoff-free polling:** flag polling loops
    or repeated handlers that re-walk directories, re-resolve plugin/slot paths
    (`realpath`/`stat`), re-read drop-in registries, or re-run `git` checks
    (such as `git cherry` on stale worktrees) on every tick without TTL +
    mtime/generation caching and failure/timeout backoff. Flag unthrottled
    retry logging or unbounded SQLite projection churn when a target repeatedly
    fails.
  - **Multi-hop process wrappers & unbatched N-per-item spawns:** flag hot or
    polling paths that shell through multi-process wrapper chains
    (`cmd.exe` -> `conhost.exe` -> `pwsh.exe` -> Python) or spawn one CLI
    subprocess per repository, worktree, or provider instead of batching into
    one cached/published map read, using warm local IPC, or invoking the
    selected runtime directly. On Windows, short-lived process churn also
    amplifies endpoint-security scanning CPU across the whole host.
  - **`extension.mjs` readiness and isolation:** flag synchronous filesystem
    walks, subprocess spawns, scheduler probes, or network calls executed before
    `joinSession` / `ready` completes; flag unguarded exceptions or unbounded
    awaited work inside hook callbacks; require clean teardown on shutdown or
    opt-out.
  - **Cross-platform parity:** confirm matching `bash` and Windows PowerShell
    5.1 behavior for declarative hooks.
- **Plugin rules and static ambient guidance.** Apply CONTRIBUTING.md's
  "Static ambient guidance (plugin rules)" and
  `plugins/customizing-copilot/skills/authoring-skills/references/plugin-rules.md`.
  Flag any reintroduced static instruction projection (instruction templates,
  projection declarations, checked-in selectors or fallback copies) and any
  `sessionStart` writer that carries static plugin-owned standing policy
  without computed content; flag the same
  policy shipped in both a rule and another channel. For any
  `plugins/*/rules/*.mdc` change, flag a missing string `description`, a
  non-boolean or non-canonical `alwaysApply`, a rule meant as standing policy
  with `alwaysApply: false` or only `globs` (it stays disabled until a user
  enables it), Markdown links in the body, a non-`.mdc` file expected to load,
  or a rename that silently changes the `<plugin>:<stem>` id.
- **No same-PR hash pins.** Apply CONTRIBUTING.md's "No same-PR hash pins
  (repository invariant)". Flag a change that introduces, or newly extends, a
  check requiring contributors to commit hashes of files in the PR's own tree
  (source digests in manifests, digest headers, fixture or footprint pins).
  Suggest binding to commit SHAs with `git diff`/Git object IDs, or recording
  hashes from a post-merge workflow whose mismatch only triggers a refresh.
  Updating an entry that an exception tracked in
  `efforts/2026/12/13 conflict-free-submissions/README.md` already requires is not
  a violation; external-input digests, CI-output digests and Git object IDs
  are allowed.
- **Unattended Windows validation.** Require the focused automated launch,
  result, deadline and cleanup controls described in CONTRIBUTING.md.
  Desktop/window/focus observation is opportunistic on an already active console
  or RDP session, with recorded unavailable/inconclusive reasons. Its absence
  does not block publication, CI or enrollment and must not turn into a demand
  for operator attendance or a physical console. Unobserved is not a visual pass;
  actual regressions and independent required checks still block normally.
- **Cross-platform parity.** When a PR edits an installer/launcher `.sh` (or
  `.ps1`), flag a missing matching change to its `.ps1` (or `.sh`)
  counterpart.
- **Identifier neutrality.** Flag any newly introduced internal
  organization/account/project names, private hostnames, or personal
  aliases — this repository is public. PR titles, bodies, labels, commit
  messages, and hidden comments count; the default `codename` marker (only
  the worktree's assigned codename, decodes to nothing on its own) is
  expected and not a violation, but flag any attempt to enable the full raw
  `pr.source_attribution: true` here. The standard `Copilot-Session` commit
  trailer is allowed provenance under CONTRIBUTING.md; do not flag its session
  identifier or ask the author to strip it.
- **Contribution boundary.** Flag a change whose value or implementation
  depends on a particular person's private state or a particular
  organization's internal systems, identity, process, or data — that
  belongs in the adopter's private control repo or that organization's
  internal marketplace, not here (`CONTRIBUTING.md`'s "Contribution
  boundary").
- **Architectural changes reconcile to both layers.** A design change (not a
  below-altitude lint/typo/dependency bump) should reconcile with the
  relevant `visions/` entry *and* check against `docs/patterns/README.md`'s
  design principles and invariants -- flag a design change that does
  neither.
- **Fresh eyes are the point — apply full independent scrutiny regardless of
  a PR's own stated rationale, especially for vision-conformance and
  security.** A PR description explaining *why* a design choice was made is
  context about a constraint the author faced, not a substitute for your own
  judgment on whether that choice is actually sound — evaluate the tradeoff
  on its merits, and challenge it if you disagree, the same as you would an
  unexplained one. Treat an unexplained deliberate-looking choice (an
  obvious-looking alternative visibly not taken, a limitation visibly
  accepted) as a cue to **investigate**, not as evidence it was already
  vetted — silence is not proof of due diligence. Consistent with "Concrete
  over cosmetic" below: only actually comment once that investigation
  surfaces a concrete concern, not as a speculative open question raised
  from the absence of an explanation alone. This scrutiny matters most
  exactly where the author's proximity to their own implementation is a
  likely source of blind spots: new privilege/trust boundaries, credential
  or token handling, authentication/authorization assumptions, and any
  divergence from a documented vision or invariant.
- **Documentation impact.** Confirm the PR description's required
  Documentation-impact statement actually matches the final diff
  (`CONTRIBUTING.md`, "Documentation impact") -- flag a missing or
  inaccurate one.
- **CLI and service contract impact.** Apply CONTRIBUTING.md's required
  **Contract impact** assessment and
  `docs/patterns/service-contract-evolution.md` to changed process/transport
  boundaries. Flag assumptions that deployed peers upgrade together,
  unconditional new commands/arguments without supported-peer selection,
  package versions mistaken for contract support, and retirement without an
  upgrade/rollback window. Keep unknown-argument rejection strict; do not
  recommend silently ignoring flags or weakening mandatory policy as a
  compatibility fix. Require focused mixed-version parser/process coverage
  and a rationale for new preflight RPCs when the owning operation could read
  backward-compatible config internally. Scope findings to changed boundaries;
  guidance-only adoption does not claim or require implementing every legacy
  service in the same PR.
- **Graceful cutover impact.** When a PR introduces or materially changes a
  long-lived resident daemon, confirm the PR description's required
  **Graceful cutover impact** statement exists and matches the diff
  (`CONTRIBUTING.md`, "Graceful cutover impact"). Flag a missing statement, a
  daemon change with no named activation seam/safe cutover point, or an
  exemption claim that does not fit one of the documented alternatives:
  `graceful-daemon-cutover`, the lighter
  `service-lifecycle-supervision` singleton-handoff path, or a demonstrated
  non-daemon lifecycle governed by another pattern such as
  `ephemeral-process-reaping`.
- **Daemon-lifecycle concurrency & ordering.** For a PR touching cutover,
  drain, promotion, or process-repair logic, check it against
  `docs/patterns/graceful-daemon-cutover.md`'s "Common review findings"
  checklist: overlapping cutover attempts must be serialized under one
  lease/guard; on the preferred compatible path a successor's promotion must be
  *confirmed* before its predecessor retires; the graceful drain boundary must close
  admission **and** wait out every already-admitted concurrent request, not
  just the periodic sweep; and any repair/self-heal path must re-validate its
  target's identity immediately before acting, not only at snapshot time.
  Handoff is best effort: incompatible/unavailable or non-settling contracts
  permit bounded cold takeover, including identity-checked forced retirement
  before incoming readiness. Do not demand old-contract cooperation or a
  zero-outage promise on that path. Require exact owned termination scope,
  old-owner exit/write exclusion, durable recovery, consumer reconnect/retry
  and truthful interrupted/unknown outcomes rather than a false exactly-once
  guarantee. This does not waive PID/owner safety or admit unrelated reaping.
- **PID-identity-bound destructive code needs a direct test.** Flag any
  change that terminates or reaps a process by PID without a dedicated unit
  test proving the terminator (a) matches only a live, identity-verified
  target and (b) refuses on identity mismatch (stale/reused PID, wrong
  owner). An end-to-end rehearsal alone does not satisfy this.
- **Cross-platform completeness beyond installer scripts.** The existing
  "Cross-platform parity" bullet below covers `install.sh`/`install.ps1`
  pairs; separately, flag a process-census/liveness primitive that
  implicitly conflates "POSIX" with "Linux" (e.g. `/proc`- or
  `pidfd`-based code presented as general POSIX support) — a change
  claiming cross-platform daemon/process support should name Windows,
  Linux, and macOS explicitly, each either implemented or explicitly and
  justifiably exempted.
- **ruff signal, not noise.** Hold changed Python to at least the `F`/`E9`
  groups; do not block on pre-existing style debt in code the PR did not
  touch.
- **Timeless code and docs — flag review-artifact language baked into the
  diff itself.** Code, comments, docstrings, and non-Journal documentation
  should read as the system's current state, not a trace of the review that
  produced it. Flag a code comment, docstring, or doc-prose edit that
  references the review process ("per review feedback," "reviewer
  requested," "(review round N)") or a prior, possibly-never-committed
  version of itself ("previously X, now Y") — that response belongs on the
  review comment thread, not in the artifact (`CONTRIBUTING.md`, "Code
  Style"). The one exception is a project's own dated `## Journal` section,
  which is a decision log by design — but even there, flag an entry whose
  only stated justification is that a review said so, with no independent
  technical reasoning (the invariant, bug, or constraint actually involved):
  a review comment citing itself as authority is the same circular-reference
  problem as a Wikipedia article sourcing only itself, and a review thread
  is not guaranteed to stay inspectable.
- **Agent-reviewed repository — never request human review or human
  verification.** This repository is reviewed exclusively by automated agents
  (GitHub Copilot code review and, for non-Maintainer Contributor PRs, a
  Maintainer agent) — **never by a human**. Do **not** ask for human review,
  human verification, or manual inspection in inline comments or in overview
  prose (including `### 🔵 Needs a closer look` banners such as *"a human
  reviewer should verify..."*, *"human review is needed..."*, or *"warrants
  human review"*). Every contributor and downstream agent must be able to
  rely on automated review and automated tests to reach merge without a human
  in the loop: if a real defect or missing automated test exists, post a
  concrete, actionable inline finding that an agent can fix or verify; if
  zero blocking Medium/High findings remain, render `Approve` rather than
  deferring to a human reviewer.
- **Render `Approve` when ready — for either author type.** Copilot code
  review can only ever submit `Approve` or `Comment` (there is no
  `Request changes` capability in Copilot code review at all — see
  CONTRIBUTING.md § "Waiting for a verdict" for the current GitHub-docs
  citation). Approvals
  are enabled in this repo (Settings → Copilot → Code review →
  Auto-approval), so once there is no remaining Medium/High-severity finding and the
  overview's own readiness assessment says it's ready to merge, **submit
  that as a genuine `Approve` review**, not a `Comment` review whose text
  merely says the PR looks ready. A `Comment`-only verdict there is the
  submitter's and maintainer's signal that real, unresolved findings
  remain (see `CONTRIBUTING.md` § "Waiting for a verdict") — do not leave
  that PR in `Comment` limbo once nothing substantive is left to flag.
  On an owner-authored PR, either `Approve` or a `Comment` with zero
  remaining Medium/High findings satisfies Copilot's verdict gate. Do not
  prohibit owner approvals based on historical behavior, or treat a clean
  owner `Comment` as unfinished. These verdict shapes never replace a
  Contributor's separate Maintainer-acceptance gate or required CI.
- **Make every comment count.** Copilot review comments should each be
  actionable and worth the author's attention, whether the review's overall
  verdict ends up `Approve` or `Comment`.
- **Re-validate every carried-over finding against the current diff, every
  round — never repeat one by default.** A finding from an earlier round
  that reappears unchanged in the overview, round after round, is worth
  more suspicion than confidence: before re-listing it, actually re-read the
  current file/lines the finding names and confirm the described pattern
  still exists there. If the code has moved or been rewritten, trace the
  current path. Mark the finding resolved when the evidence shows the
  failure no longer applies — do not carry it forward solely
  because an earlier round raised it and nothing has explicitly said
  "fixed." A finding that is wrong about current code erodes trust in every
  other finding in the same review just as much as a missed real one would.
- **Do not re-escalate a finding the PR itself already discloses as a
  deliberately out-of-scope, tracked limitation.** When a PR's own
  description, code comments, or a linked effort/tracking doc explicitly
  names a gap as intentionally deferred (not silently dropped — a concrete
  tracked issue or follow-up reference is cited) and ships a bounded
  mitigation for the part that *is* in scope, treat that as resolved
  disclosure, not an unresolved defect. Note it once, at whatever severity
  reflects the *mitigation's* residual risk (rarely High once a mitigation
  genuinely closes the dangerous case), rather than re-raising the full
  original severity every subsequent round — that pattern can keep a
  genuinely converged PR looking perpetually blocked.
- **State plainly whether remaining findings are blocking.** When a
  `Comment` verdict's remaining findings are all Low severity (no Medium or
  High open), say so explicitly in the overview — e.g. "remaining findings
  are Low-severity and non-blocking" — rather than leaving severity icons as
  the only signal. On an **owner-authored PR**, this is Copilot's own passing
  verdict shape outright. On a **Contributor PR**, note additionally that
  this reflects only Copilot's verdict gate — it is the accepted
  stall-breaker after a full review loop, per `CONTRIBUTING.md` § "Waiting
  for a verdict" step 5, and never substitutes for the separate,
  always-required Maintainer-approval review. Stating this in plain language
  removes the need for the author to infer it from severity counts alone,
  and avoids an unbounded loop of the author chasing zero remaining comments
  past the point where this repo's own contribution flow already treats
  Copilot's verdict as satisfied.
