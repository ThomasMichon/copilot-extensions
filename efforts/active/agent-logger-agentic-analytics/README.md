# Agent-Logger Agentic Analytics & Corpus Normalization

## Goal

Extend `agent-logger` into a complete programmatic and tiered-LLM session
evaluation platform that accounts for historical session-capture evolution
(archived/compressed ZIP and `.tar.gz` archives, rotated `events.<n>.jsonl`
journals, `.codespaces` and container-recovered logs, and safe reorganization
of already-stored session corpora), maximizes deterministic programmatic
pre-processing, and runs a tiered multi-model analysis pipeline where low-cost
fast-tier models handle bulk per-session extraction before top-tier reasoning
models perform final synthesis on agentic efficiency, model-over-model pitfalls,
refusal/over-caution issues, tool struggles, operator prompt deficiencies,
dangling loose ends, and guidance-change ROI.

- **Slug:** `agent-logger-agentic-analytics`
- **Repo:** copilot-extensions
- **Branch(es):** Reviewed effort PR first, then independent per-phase PRs targeting `dev`
- **Created:** 2026-12-20
- **Status:** Draft
- **Vision:** [agent-logger session intelligence](../../../visions/plugins/agent-logger/session-intelligence/README.md)
- **Umbrella issue:** #17008
- **Sub-issues:** #16994 (rotated segments & usage-evidence in `essential`) · #16995 (cold ZIP/tar.gz compaction with `essential`)

## Guiding Intent

Build directly on `agent-logger`'s existing archive-aware reader (`sessions.py`,
`source_roots.py`, `journal_chain.py`), streaming analytics (`#16940`), and
bounded analysis digest (`collate-session --profile analysis`, `#16939`).
Extract every deterministic signal in code first so LLM tokens are spent only on
judgment tasks (task complexity, semantic completion, loop/refusal taxonomy,
prompt coaching, and model-over-model synthesis), with cheap models doing
per-session extraction and top-tier models doing cross-session synthesis.

## Participants

| Participant | Role in this effort | Reached via |
|-------------|---------------------|-------------|
| Primary contributor | Effort design, `agent-logger` PR delivery, qualification | Isolated per-phase worktrees targeting `dev` |
| Automated reviewer | Proposal and implementation PR review | Repository PR workflow |
| Downstream adopters | Private corpus normalization, rate cards, forge outcome adapters, dashboards | One-way private elaborations (never linked from here) |

## Coordination

- **Topology:** Independent per-phase PRs against `dev`; `#16994` and `#16995`
  land independently as Phase 1 prerequisites.
- **Host (owns PRs):** Primary contributor.
- **Handoff:** This README and [`architecture.md`](architecture.md) carry the
  canonical public contract; downstream adopters keep private rate cards,
  model selections, and forge-specific joins in their own repositories.

## Context

`agent-logger` already ships streaming per-session/daily analytics (`#16940`,
schema `v2`), `--profile analysis` digests with `00-analytics.json` (`#16939`),
multi-layout source discovery (`source_roots.iter_archive_sources`), rotated
journal replay (`journal_chain.iter_history_lines`), and `.tar.gz`/`.zip`
codecs. Full design details, schema deltas, and the three-stage evaluation
architecture live in [`architecture.md`](architecture.md).

## Request

Operator direction (2026-12-20, public-safe verbatim summary):

- Answer core agentic-assisted evaluation questions across the session corpus:
  1. How efficient is each model at achieving its tasks?
  2. How likely is each model to get stuck or go in circles?
  3. Where are operator prompts deficient in achieving desired outcomes?
  4. Which tool calls do agents struggle with most (failures, retry streaks)?
  5. What loose ends do agents leave dangling?
  6. Were major guidance changes worth it (fewer tokens, lower cost, faster completion)?
- Analyze **agentic efficiency**, **model-over-model pitfalls**, and
  **refusal / over-caution issues**.
- Account for archived/compressed session ZIPs, rotated `events.<n>.jsonl`
  session journals, `.codespaces` and container-recovered logs, and other
  session-capture evolution over time — including fixing the organization of
  already-stored session data.
- Maximize programmatic pre-processing to position data for final LLM analysis,
  processing most per-session information with low-cost models before final
  synthesis by top-tier models.
- _(agent-recommended)_ Layer-2 `events.jsonl` extractors (`v3`), pluggable
  external outcome join schema, and stratified cohort + anomaly sampling.

## Scope Approvals

- **Corpus reorganization authority:** Operator explicitly authorized fixing the
  organization of already-stored session data (2026-12-20). In `agent-logger`
  source, this is implemented strictly as an **opt-in, dry-run-first,
  settled-source / writer-coordinated, checksum-verified, provenance-preserving**
  corpus normalizer (retaining active sources and never mutating during
  read-only discovery or analytics runs).

## Plan

### Phase 1 — Historical Corpus Parity & Safe Layout Normalization
- [ ] Land `#16994` (preserve rotated `events.<n>.jsonl` & `usage-evidence.json` under `session_files: essential`) and `#16995` (cold `.zip`/`.tar.gz` archival with `essential`).
- [ ] Audit & close reader/analytics parity gaps across `.zip`/`.tar.gz` archives, rotated chains, `.codespaces`/`.codespaces-live`, container-recovered logs, and legacy pre-convention layouts/event schemas ([`architecture.md#1`](architecture.md#1-historical-corpus-evolution--normalization)).
- [ ] Implement opt-in, dry-run-first `agent-logger corpus audit` / `normalize` command to repair already-stored corpus layouts without losing provenance or creating duplicate logical sessions.

### Phase 2 — Programmatic Behavioral Analytics (`analytics` Schema `v3`)
- [ ] Extract zero-LLM behavioral signals from `events.jsonl` in `analytics.py`: prompt-cache break state (`session.usage_checkpoint`), mid-session model/effort switches (`session.model_change`), interruptions (`ask_user` / `human_response.recorded`), code change volume (`session.shutdown.codeChanges` / `fileEdits`), warning/denial/refusal pre-tags, operator correction-steer cadence, and dangling schedules/subagents ([`architecture.md#2`](architecture.md#2-programmatic-behavioral-analytics-schema-v3)).
- [ ] Roll up `v3` behavioral metrics into `daily/` and `rollups/` (`models.json`, `tools.json`, `sessions-index.json`) with backward-compatible cache invalidation.

### Phase 3 — Pluggable External Outcome Join Contract
- [ ] Define versioned, forge-agnostic outcome join schema (`agent-logger.session-outcomes` v1) keyed by `session_id` / `worktree_id` / `branch` for PR merge/review/CI state, worktree finalize/claim state, and dispatch task terminal state ([`architecture.md#3`](architecture.md#3-pluggable-external-outcome-join-contract)).
- [ ] Add `--outcomes <path>` ingestion to `agent-logger analytics report` and evaluation packet builders so outcome-normalized efficiency works without embedding external forge clients in `agent-logger`.

### Phase 4 — Tiered Multi-Model Agentic Evaluation Pipeline
- [ ] Build Stage-0 programmatic cohort selector (stratified by model × pre/post cutoff × task/anomaly flags) and bounded per-session packet builder combining `--profile analysis` digests, `00-analytics.json`, `v3` behavioral signals, and joined outcomes ([`architecture.md#4`](architecture.md#4-tiered-multi-model-evaluation-pipeline)).
- [ ] Define versioned Stage-1 per-session rubric JSON schema (`agent-logger.session-rubric` v1) and configurable low-cost model batch extractor (bounded retries, schema validation, resumable cache).
- [ ] Build Stage-2 configurable top-tier synthesis runner consuming Stage-1 rubric rollups + exemplar packets to produce structured model-over-model, refusal, tool-struggle, prompt-coaching, and guidance-ROI reports.

### Phase 5 — Report Surface & Qualification
- [ ] Integrate `v3` behavioral and Stage-1/Stage-2 rubric summaries into `agent-logger analytics report` (Markdown + JSON) with before/after `--compare-cutoff` breakdowns.
- [ ] Update `plugins/agent-logger/docs/analytics.md` and `docs/archive-sources.md` with finalized contracts.

## Validation Plan

- [ ] Unit + fixture tests covering all historical corpus shapes: live dirs, `.tar.gz`, `.zip` (canonical & legacy leading-dir), rotated `events.<n>.jsonl` chains, `.codespaces`/`.codespaces-live`, container rescue layouts, and legacy pre-`usage_record` transcripts.
- [ ] Dry-run vs. apply tests for `corpus normalize` proving zero data loss, idempotency, checksum verification, preserved `worktree-state` boundaries, active-source retention, and rejection of retirement on append/rotation during staging or source change between audit and apply.
- [ ] Streaming bounded-memory tests for `analytics` schema `v3` extractors (including `subagent.failed` terminal vs. orphaned separation) and backward-compatible `v2 -> v3` cache migration.
- [ ] Schema-validation and mocked-provider end-to-end tests for Stage-0 packet selection, Stage-1 low-cost rubric extraction (with resume/dedup), and Stage-2 top-tier synthesis.
- [ ] Full `plugins/agent-logger` `pytest`, `ruff check --select F,E9`, and `python tools/check-install-contract.py` pass with zero violations.

## Proposal

Adopt the three-layer data and three-stage evaluation architecture specified in
[`architecture.md`](architecture.md), landing Phases 1–5 as independent
reviewed PRs against `dev`.

## Journal

### 2026-12-20 — Kickoff
- Created umbrella issue `#17008` and canonical public effort with linked [`architecture.md`](architecture.md); `#16994` and `#16995` filed as Phase 1 prerequisites.
