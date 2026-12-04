---
applyTo: "**"
---

Read `instructions/agent-logger/session-guidance.instructions.md` in this
session's already-disclosed session folder, if it exists, and treat its
contents as authoritative for this session. When absent, invoke the
session launcher `.local/bin/agent-logger` inside the session folder (produced
in one `sessionStart` pass by `agent-worktrees`) or fall back to
`agent-logger` on `PATH`. Its absence is not an error.
