# agent-cli-core

Dependency-free CLI plane, consequentiality tier, NDJSON streaming, and SQLite-WAL outer-job ledger primitives for `copilot-extensions`:

- **Planes (`Plane`):** `DATA` (side-effect-free queries), `PROC` (headless state mutations), and `TTY` (interactive terminal UIs guarded inside active agent sessions unless `--force-tty`).
- **Consequentiality Tiers (`Tier`):** `READ`, `SAFE`, `MUTATE`, and `DESTRUCTIVE` (requiring `--confirm` unless `--dry-run`).
- **Streams (`streams.py`):** `--format json|jsonl|table`, `--stdin` NDJSON batch streaming, and `[CLI-RELEARN]` fuzzy-match envelopes.
- **Jobs (`jobs.py`):** SQLite-WAL `JobLedger` (`~/.copilot-extensions/state/jobs.sqlite3`) propagating `CE_JOB_ID` and `CE_PARENT_CLAIM_REF` so child tools register emergent artifacts (`worktree`, `pr`, `task`, `session`) automatically.
