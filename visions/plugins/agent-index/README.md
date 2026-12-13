# agent-index — Vision

- **Subject:** The portable **semantic and lexical indexing engine** — a
  standalone service and lightweight `PATH`-first client giving a harness
  repository meaning-based retrieval over its code, docs, issues, PRs,commits,
  and session logs.
- **Scope:** leaf (per-plugin vision under [visions index](../../README.md);
  honors [plugin-services](../../plugin-services/README.md))
- **Status:** Active
- **Last revised:** 2026-12-12
- **Reality docs:** [`docs/architecture.md`](../../../docs/architecture.md) ·
  [`plugins/agent-index/`](../../../plugins/agent-index/)

## Purpose & Intent

`agent-index` provides fast, self-hosted semantic discovery ("where is this
implemented?", "has this come up before?") across an adopter's repositories,
issue trackers, and session archives without shipping private source to external
SaaS indexers and without hammering upstream forge APIs.

## Concepts & Components

- **Incremental, polite ingestion:** Polls configured Git mirrors, trackers, and
  session logs incrementally with bounded rate limits and cursor checkpoints.
- **Read-mostly `[DATA]` search & MCP/CLI parity:** Exposes `search`,
  `find-similar`, `clusters`, and `status` over both a `PATH`-first CLI
  (`--json` / `--format jsonl`) and an optional thin MCP connector.
- **Advisory research boundary:** Indexed hits may lag uncommitted checkout
  state; skills instruct agents to verify hits against live source or tracker
  state rather than treating empty results as proof of absence.

## Non-Goals / Boundaries

- **Not a source of truth for live locks or state:** Operational coordination
  belongs in `agent-worktrees` and `agent-dispatch`, never an eventual-consistency
  vector index.
- **No hook-time reindexing:** Index maintenance runs asynchronously in the
  service background or explicit `[PROC]` `reindex` calls, never during `sessionStart`.

## See Also

- [Visions index](../../README.md) · [Plugin Service Model](../../plugin-services/README.md) · [Suite architecture](../../../docs/architecture.md)
