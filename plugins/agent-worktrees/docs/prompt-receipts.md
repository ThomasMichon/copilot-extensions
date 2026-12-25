# Recovery prompt receipts

`context-handoff`'s ephemeral turn-1 seed-arrival observer (`seed-arrival.mjs`)
fires a best-effort, non-blocking notification recording only that a session's
first root user message carried a canonical recovery locator (`task:<id>` or
`file:<id>`). This hint lets a waiting predecessor finish sooner; it does not
consume a handoff, transfer a claim, establish head ownership, or authorize
process retirement.

The internal `activity-log context_handoff_prompt_received --receipt-json`
operation requires a known session, worktree, and locator (`--field locator=...`).
It resolves the active project through the normal CLI configuration and uses
the existing `handoff_trace` per-project/worktree store and kernel-backed append
lock. Replay detection and durable append happen under one lock acquisition
across processes, returning a compact `received`/`replayed` JSON object.

`activity --worktree-id <id> --receipt-locator <locator>` returns the same
bounded shape for a read. Missing data is `received: false`; an unreadable store,
unknown project, or invalid locator fails instead of claiming absence. No
history is returned. Records are stream-matched with a bounded 64 KiB
per-record buffer, and matching queries synchronize the open history file before
acknowledging receipt. Older matching rolling-log receipts remain readable and
migrate into the durable trace on a recording retry. Ordinary worktree-removal
cleanup owns the trace and its lock; there is no separate resident receipt
protocol or `client-metadata.json` ledger.
