# Programmatic Session & Daily Fleet Analytics

`agent-logger analytics` extracts content-free token, spend, guidance-footprint,
tool-reliability, and subagent metrics from Copilot CLI sessions (live
directories and compressed archives) and compiles daily per-machine and
fleet-wide JSON datasets.

## Design principles

- **Streaming, bounded memory:** Transcripts (`events.jsonl` and rotated
  `events.<n>.jsonl` predecessors) are streamed one line at a time with capped
  dedup/sample buffers; any hit cap is reported truthfully in `limits`.
- **No double-billing of cached tokens:** When `copilotUsage.tokenDetails` is
  present, non-cached `input` tokens are separated from `cache_read` and
  `cache_write` tokens rather than pricing inclusive `inputTokens` twice.
  `session.usage_record` and `assistant.usage` are accumulated separately and
  the preferred source is selected after scanning.
- **Injectable USD rate cards, honest unknowns:** Model pricing is never
  hardcoded. Supply a JSON or YAML USD `--rate-card` file to compute monetary
  cost and `$/API-min` / `$/active-min`. Unpriced models stay `null`
  (`cost_source: "unpriced"`), never `0`. Non-USD cards are rejected until
  multi-currency output is supported.
- **Re-price without re-scanning:** Compiled datasets preserve compiled pricing
  in `rollups/sessions-index.json` and exact token counts per model and day, so
  `agent-logger analytics report` retains compiled costs or re-prices on the fly
  when `--rate-card` is passed.
- **Content-free & sanitized:** No raw prompts, assistant responses, free-text
  summaries, or secrets are exported by default. Guidance paths are normalized
  to portable relative keys (or bare basenames when unanchored) and error
  signatures are redacted.
- **Incremental & multi-machine safe:** Unchanged cache-hit compilations write
  zero files; single-machine updates merge into shared `sessions-index.json`
  and `fleet.json` without erasing other machines.
- **Historical provenance & corpus coverage:** Every session analytics document
  records `provenance` (`storage_kind`, `archive_codec`, `source_layout`,
  `venue_kind`, `journal_segments`, `missing_journal_predecessor`,
  `journal_chain_complete`, `schema_era`), rolled up into `coverage` in
  `agent-logger analytics report` so longitudinal views distinguish live vs.
  archived (`.tar.gz`/`.zip`), CodeSpaces/containers, rotated/broken journal
  chains, and historical accounting eras.
- **Behavioral signals (schema `v3`):** Each session analytics document adds a
  strictly content-free `behavior` section (aggregated into `behavior` in
  `agent-logger analytics report`) covering seven zero-LLM signal groups:
  `cache_stability` (per-model breaks, break reasons, estimated wasted
  cache-write tokens), `model_switches` (directed transitions, effort switches,
  switch-away rate), `human_interruptions` (`ask_user` total and in autopilot,
  operator denials), `code_output` (modified file count, lines added/removed,
  zero-code-change high-spend flag), `friction` (warnings, errors, content
  filters, sandbox/permission denials, non-zero shell exit rate, lightweight
  refusal/false-blocker pre-tag counts), `operator_cadence` (human prompts,
  follow-ups, mid-turn steers, short-interval correction bursts, automated
  source counts), and `dangling_obligations` (uncancelled schedules, failed vs.
  orphaned subagents, unstopped async shells, unfinished autopilot).

## CLI commands

### Single session

```bash
agent-logger analytics session <uuid-or-path> [--rate-card rates.json] [--tz America/Los_Angeles]
```

### Compile daily machine & fleet datasets

```bash
# Multi-machine synced corpus (e.g. OneDrive or NAS sessions directory)
agent-logger analytics daily \
  --corpus /path/to/sessions \
  --out /path/to/analytics \
  [--since 2026-12-01] [--until 2026-12-31] \
  [--machine host-a] [--rate-card rates.json] [--tz UTC]

# Single local Copilot state root
agent-logger analytics daily \
  --state-root ~/.copilot/session-state \
  --machine my-host \
  --out ~/.agent-logger/analytics
```

Output layout (every write is atomic via temp-file + `os.replace`):

```text
<out>/
  daily/
    YYYY-MM-DD/
      <machine>.json
      fleet.json
  rollups/
    models.json
    guidance.json
    tools.json
    charters.json
    sessions-index.json
  .cache/
    session-fingerprints.json
```

### Render report & before-vs-after guidance impact

```bash
agent-logger analytics report \
  --analytics-dir /path/to/analytics \
  [--since 2026-12-10] [--until 2026-12-20] \
  [--machine host-a] [--repo my-repo] \
  [--compare-cutoff 2026-12-19T07:10:00Z] \
  [--rate-card rates.json] \
  [--format markdown|json] [--top 10]
```

## Rate-card file format

```json
{
  "schema": "agent-logger.rate-card",
  "version": 1,
  "currency": "USD",
  "models": {
    "example-model": {
      "input_per_1m": 3.0,
      "cache_read_per_1m": 0.3,
      "cache_write_per_1m": 3.75,
      "output_per_1m": 15.0,
      "reasoning_included_in_output": true
    }
  },
  "aliases": {
    "example-model-preview": "example-model"
  }
}
```

## Optional `session-sync` hook

Enable incremental post-push daily analytics compilation in
`~/.agent-logger/config.yaml`:

```yaml
sync:
  analytics:
    enabled: true
    # out: /optional/explicit/analytics/dir   # default: sibling analytics/ next to sync root
    # rate_card: /optional/path/to/rates.json
    # timezone: UTC
```

## By-convention scheduled JSON runner & post-compile trigger

To run single-writer fleet analytics purely from installation-local
`config.yaml` (without custom PowerShell wrappers), configure the `analytics:`
block and invoke `agent-logger analytics run`:

```yaml
analytics_scheduled_task: enabled  # preserve (default) | enabled | absent
analytics:
  enabled: true
  writer_host: my-analytics-host
  corpus_root: /path/to/synced/sessions
  out_dir: /path/to/analytics
  reports_dir: /path/to/analytics/reports
  rate_card: /path/to/rate-card.json
  compare_cutoff: 2026-12-19T07:10:00Z
  min_turns: 5
  timezone: UTC
  schedule:
    interval_hours: 6
    execution_time_limit_minutes: 180  # PT3H -- covers full cold recompiles
    start_minute: 20
  on_complete:
    # mode: none | command | scheduled_task
    mode: command
    command:
      - uv
      - run
      - --no-project
      - python
      - /path/to/render_reports.py
      - --analytics-dir
      - "{out_dir}"
      - --out
      - "{reports_dir}"
    timeout_seconds: 600
```

`agent-logger analytics run` emits only JSON data (`daily/`, `rollups/`, and
atomic `<reports_dir>/latest.json`) under a single-writer lock
(`fleet-analytics.lock`), then fires the optional headless `on_complete`
trigger (`command` argv list with safe `{out_dir}`/`{reports_dir}`/`{latest_json}`/`{rate_card}`/`{compare_cutoff}`/`{min_turns}`/`{corpus_root}`/`{timezone}`
tokens, or `scheduled_task` via `schtasks.exe /Run`). On Windows,
`agent-logger analytics schedule --reconcile` (and `source-start` when
`analytics_scheduled_task` is `enabled` or `absent`) reconciles a headless
`pythonw.exe` launcher (`<home>/bin/fleet-analytics-task.py`) using a
kill-on-close Job object, avoiding PowerShell `ConsoleHost`/`conhost.exe`
console-title failures.

## External Outcome Join (`--outcomes`)

`agent-logger analytics report` and `agent-logger analytics eval` accept an
optional `--outcomes <path>` file conforming to `agent-logger.session-outcomes`
v1 (JSON wrapper with `records` or JSONL). Unmatched sessions stay explicitly
`outcome_status: "unlinked"` — never defaulted to success or failure.

## Tiered Multi-Model Evaluation Pipeline (`agent-logger analytics eval`)

Evaluate cohorts across three stages so deterministic code does the heavy
lifting, low-cost models run per-session rubric extraction, and top-tier models
synthesize only compact aggregates and bounded exemplars:

```bash
# Stage 0a: Stratified + anomaly cohort selection
agent-logger analytics eval select \
  --analytics-dir /path/to/analytics \
  --out /path/to/eval/cohort.json \
  --target-size 30 --anomaly-share 0.4 \
  [--compare-cutoff 2026-12-19T07:10:00Z] \
  [--outcomes /path/to/session-outcomes.json] \
  [--rate-card /path/to/rate-card.json]

# Stage 0b: Bounded, redacted evaluation packet assembly
agent-logger analytics eval packets \
  --cohort /path/to/eval/cohort.json \
  --analytics-dir /path/to/analytics \
  --corpus /path/to/sessions \
  --out-dir /path/to/eval \
  [--outcomes /path/to/session-outcomes.json]

# Stage 1: Cached low-cost per-session rubric extraction (agent-logger.session-rubric v1)
agent-logger analytics eval stage1 \
  --packets-dir /path/to/eval \
  --out-dir /path/to/eval \
  --model <low-cost-model> \
  [--runner-cmd "my-runner --model {model} --prompt-file {prompt_file}"] \
  [--max-workers 4] [--dry-run]

# Stage 2: Complexity-controlled aggregation + top-tier synthesis (agent-logger.eval-synthesis v1)
agent-logger analytics eval stage2 \
  --cohort /path/to/eval/cohort.json \
  --stage1-results /path/to/eval/stage1/results.json \
  --packets-dir /path/to/eval \
  --out-dir /path/to/eval \
  [--model <top-tier-model>] [--dry-run]
```

Pass `--eval-summary /path/to/eval/stage2/summary.json` to
`agent-logger analytics report` to include tiered evaluation highlights in the
Markdown and JSON report.

