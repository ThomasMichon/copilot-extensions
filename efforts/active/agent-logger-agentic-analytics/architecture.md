# Architecture — Agent-Logger Agentic Analytics & Corpus Normalization

Back to effort overview: [`README.md`](README.md) · Umbrella issue: `#17008`

This document specifies the data streams, historical corpus normalization
contract, `analytics` schema `v3` behavioral extractors, pluggable external
outcome join format, and three-stage tiered multi-model evaluation pipeline.

---

## 1. Historical Corpus Evolution & Normalization

Long-lived session corpora accumulate multiple storage layouts and transcript
schema generations over time. Every reader and analytics pass must treat all
observed formats consistently without fabricating missing measurements or
double-counting logical sessions across storage transitions.

### Supported Input Shapes

| Shape | Examples | Existing Support | Phase 1 Parity Target |
|---|---|---|---|
| Live directories | `<host>/session-state/<id>/events.jsonl` | Supported | Retain |
| Rotated journal chains | `events.jsonl` + `events.<n>.jsonl` (`session.journal_link`) | `journal_chain.py` + `analytics.py` | Ensure `session_files: essential` syncs all segments (`#16994`) and archives preserve chains |
| Cold `.tar.gz` / `.zip` | `<source>/archived/<id>.tar.gz`, `<id>.zip` + sidecars | `sessions.CODECS` | Enable compaction under `essential` (`#16995`); handle legacy leading `<id>/` ZIP member prefixes & missing sidecars |
| CodeSpaces & live mirrors | `<short-repo>.codespaces/<name>/`, `.codespaces/<name>/`, `.codespaces-live/<name>/` | `source_roots.iter_archive_sources` | Verify `analytics daily` & `collate-session` parity, source-class tagging (`local` / `codespace` / `container`), and duplicate-ID provenance across live vs. rescued copies |
| Container-recovered logs | `<host>.containers/<name>/`, legacy rescue dumps | `source_roots.iter_archive_sources` + `sync/rescue.py` | Detect un-indexed legacy container/rescue trees during `corpus audit` |
| Historical event schemas | Pre-`session.usage_record`, pre-`tokenDetails`, missing `task_complete`, `usage-evidence.json` fallback | Partial in `analytics.py` | Explicit `schema_era` / `accounting_source` tagging so longitudinal charts separate measured vs. fallback vs. unknown coverage |

### Safe Corpus Organizer (`agent-logger corpus audit` / `normalize`)

- **Dry-run by default (`--dry-run`):** `corpus audit` emits a structured plan
  listing legacy/misplaced layouts, missing uncompressed selector sidecars
  (`workspace.yaml`, `origin.json`), overlapping live + archive duplicates,
  broken rotated chains, and un-indexed `.codespaces`/container rescue folders.
- **Explicit `--apply` with settled-source verification:** Normalizes into the
  canonical [`docs/archive-sources.md`](../../../plugins/agent-logger/docs/archive-sources.md)
  layout using atomic staging + SHA-256 / CRC content verification. Because
  checksum verification alone cannot make a live source safe to retire (an
  append or journal rotation during staging, or a change between audit and
  apply, can leave history absent from the staged copy), retirement requires a
  confirmed settled/quiesced source or explicit coordination with its writer.
  Active or mutating sources are always retained rather than retired, and any
  observed source change between audit, staging, and verification aborts
  retirement for that session.
- **Non-destructive invariants:** Never overwrites conflicting same-ID evidence
  (quarantines/reports conflicts explicitly), never modifies typed
  `worktree-state` collections, and writes an append-only normalization journal
  recording every move/repack for auditability.

---

## 2. Programmatic Behavioral Analytics (Schema `v3`)

All signals below already exist in Copilot CLI `events.jsonl` transcripts and
are extracted in the single streaming pass of `analytics.py` with bounded memory
and zero LLM spend.

| Signal Group | Source Event(s) & Fields | Derived Metrics (Content-Free) |
|---|---|---|
| **Prompt cache stability** | `session.usage_checkpoint` (`modelCacheState`, `promptCacheBreakState`) | Cache-break count per model, break reason histogram, estimated wasted cache-write tokens |
| **Mid-session model / effort switches** | `session.model_change` (`previousModel`, `newModel`, `previousReasoningEffort`, `reasoningEffort`, `source`) | Switch count, directed transition matrix (`model_a -> model_b`), switch-away rate per model |
| **Human interruptions & over-caution** | `tool.execution_start`/`complete` (`ask_user`), `human_response.recorded` (`actor`, `response`, `toolCallId`) | `ask_user` count (total & while in `autopilot`), operator rejection/denial count, interruption rate per turn |
| **Productive code output** | `session.shutdown` (`codeChanges`), `tool.execution_complete` (`fileEdits`), `session.task_complete` (`success`) | Files modified, lines added/removed, zero-code-change high-spend flag, `task_complete` count |
| **Refusal, warning & execution friction** | `session.warning` (`warningType`), `session.error`, `tool.execution_complete` (`sandboxEnforcement`, `shellExecution`, `error`), `assistant.message` | Warning/error counts by type, sandbox/permission denials, non-zero shell exit rate, lightweight refusal/false-blocker pre-tag counts (boolean/count only — no raw text exported) |
| **Operator rescue / steer cadence** | `user.message` (`source`, `delivery`, timestamps) | Initial prompt vs. follow-up operator steer count, short-interval back-to-back correction bursts |
| **Dangling local obligations** | `session.schedule_created` vs `session.schedule_cancelled`, `subagent.started` vs terminal (`subagent.completed` or `subagent.failed`), unclosed async shells | Uncancelled schedule count, `failed_subagent_count` (terminal failures tracked distinctly), `orphaned_subagent_count` (started without either terminal event), unclosed turn/autopilot indicators |

---

## 3. Pluggable External Outcome Join Contract

Transcripts alone cannot prove external task completion (e.g., whether a PR
merged or a worktree finalized cleanly). `agent-logger` defines a forge-neutral
JSONL/JSON input schema (`agent-logger.session-outcomes`, `version: 1`) produced
by adopter-owned adapters:

```json
{
  "schema": "agent-logger.session-outcomes",
  "version": 1,
  "records": [
    {
      "session_id": "<uuid>",
      "worktree_id": "<optional-public-handle>",
      "branch": "<optional-branch>",
      "pull_requests": [
        {
          "ref": "owner/repo#123",
          "state": "merged",
          "review_rounds": 2,
          "ci_failures": 1,
          "time_to_merge_s": 1840
        }
      ],
      "worktree": {
        "finalized": true,
        "unsettled_claims": 0,
        "abandoned": false
      },
      "dispatch_task": {
        "terminal_state": "completed",
        "claim_retries": 0,
        "steer_count": 1
      }
    }
  ]
}
```

Unmatched sessions stay explicitly `outcome_status: "unlinked"` — never
defaulted to success or failure.

---

## 4. Tiered Multi-Model Evaluation Pipeline

Running a top-tier reasoning model over thousands of raw sessions is expensive
and noisy. Evaluation uses a three-stage funnel:

### Stage 0 — Programmatic Pre-Processing & Stratified Selection (Zero LLM)
1. Compile `analytics` `v3` across the target corpus + join optional
   `session-outcomes` v1 records.
2. Select two complementary cohorts:
   - **Stratified baseline cohort:** Balanced across `(model × time_bucket [e.g., pre/post cutoff] × source_class)` so comparisons control for mix-shift.
   - **Anomaly cohort:** Top sessions flagged by `likely_stuck`, high retry streaks, mid-session `model_change`, high `ask_user`/denial rates, refusal pre-tags, high operator-steer bursts, or unmerged/abandoned outcomes.
3. Build one bounded, redacted **evaluation packet** per selected session using
   `collate-session --profile analysis` + `00-analytics.json` + `v3` behavioral
   summary + joined external outcome summary.

### Stage 1 — Low-Cost Fast-Tier Per-Session Extraction (`agent-logger.session-rubric` v1)
A configurable low-cost model evaluates each bounded packet independently (in
parallel, cached by `(session_id, packet_sha256, rubric_version, judge_model)`)
and emits strict schema-validated JSON:

- `task_class` (`bugfix`, `feature`, `refactor`, `investigation`, `ops_infra`, `docs_planning`, `review`, `other`) & `complexity` (`1..5`)
- `outcome` (`achieved`, `partial`, `abandoned`, `blocked_valid`, `blocked_false`, `unclear`)
- `efficiency_verdict` (`efficient`, `acceptable`, `wasteful`) + primary waste driver
- `stuck_loop` (`none`, `tool_loop`, `reasoning_circle`, `context_thrash`, `premature_giveup`) + cited turn numbers
- `refusal_or_overcaution` (`none`, `safety_filter`, `invented_policy_blocker`, `unnecessary_ask_user`, `passive_pause`) + cited turn numbers
- `model_pitfalls` (tagged list with short evidence notes & turn citations)
- `tool_struggle_root_causes` (tool name + root-cause tag: `quoting`, `path_error`, `arg_contract`, `flaky_env`, `missing_discovery`, `permission`)
- `operator_prompt_gaps` (tagged list: `missing_acceptance_criteria`, `missing_context`, `unstated_constraint`, `scope_ambiguity`, `late_correction` + concise rewrite suggestion)
- `dangling_loose_ends` (list of unverified/skipped commitments, tests, follow-ups, or uncleaned state)

### Stage 2 — Top-Tier Cross-Session Synthesis
A configurable top-tier reasoning model consumes **only**:
- Aggregated Stage-0 programmatic tables (stratified by model & pre/post cutoff),
- Aggregated Stage-1 rubric JSON distributions & cited tags, and
- A small bounded set of representative exemplar packets per top failure mode.

It produces the final structured & Markdown synthesis answering:
1. Complexity-controlled **per-model task efficiency** (`USD`, tokens, active minutes per achieved task).
2. **Model-over-model behavioral pitfalls** (head-to-head strengths & regressions).
3. **Refusal & over-caution audit** (valid stops vs. false refusals / unnecessary confirmations).
4. **Top tool-call failure clusters** and actionable tool/skill fixes.
5. **Operator prompt coaching** (recurring prompt gaps with concrete before/after templates).
6. **Dangling loose-end taxonomy** and **before/after guidance-change ROI**.
