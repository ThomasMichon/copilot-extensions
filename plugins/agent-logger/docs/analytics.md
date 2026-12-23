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
