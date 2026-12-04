---
applyTo: "**"
---

Read `instructions/agent-bridge/session-guidance.instructions.md` in this
session's already-disclosed session folder, if it exists, and treat its
contents as authoritative for this session. When absent, invoke the
session launcher `.local/bin/agent-bridge` inside the session folder (produced
in one `sessionStart` pass by `agent-worktrees`) or fall back to
`agent-bridge` on `PATH`. Its absence is not an error.
