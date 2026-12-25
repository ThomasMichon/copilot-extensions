# Stop and resume a retained Bridge conversation

Stopping execution preserves the durable conversation. Conclude a session
only as part of worktree finalization or explicit successor handoff. A stopped
Bridge row, disconnected client or absent process does not establish completion.
These rules apply to standalone Bridge installations as well as managed
worktrees; Worktrees is not required for an anchor or arbitrary working directory.

## Preserve, stop, verify

1. Retain the native conversation ID, hosting mode, model assignment, pending
   messages, unfinished work and unresolved effects. Inspect the existing
   owner's state before acting on an uncertain process or accepted launch.
2. With stop authority, use graceful CLI `/exit` or the ACP (Agent Client
   Protocol) host's supported graceful stop/shutdown. Bridge's state-preserving
   stop forms are in the [command reference](../skills/agent-bridge/references/cli-commands.md#session-management).
   Some hosting paths detach a retained process: verify actual process exit
   separately from Bridge status.
3. If graceful operations fail, use an authorized force-stop on the exact
   confirmed Copilot process through its owner. Recheck identity before
   termination; never kill by executable name or stop unrelated hosts,
   mux servers or shared services.
4. Preserve catalog and transcript records. Do not use Bridge `end`, session
   conclusion, catalog edits or fabricated lock files as process cleanup.
   Recover a stale lock only through its owner after its holder is confirmed gone.

## Turn-idle vs. quiescent (safe to park)

A session whose foreground turn has ended (`status == "idle"`) is **not**
automatically safe to park, auto-suspend, or idle-reap. An agent can still
hold live asynchronous obligations that are lost if the Copilot child exits:
background sub-agents (`active_background_tasks`), attached async shells
(`active_background_shells`), native scheduled prompts (`active_schedules`),
Bridge status subscriptions (`active_subscriptions`), queued inbound prompts,
parked `ask_user`/permission waiters, or an unsettled post-restart Host
reattachment (`reattach_pending` / `adopted_turn`).

`GET /api/v1/sessions/{id}` and `/status` expose `quiescent` and
`busy_reasons` alongside those concrete lists. Automated callers (such as
Dispatch supervisors) must gate parking on `quiescent == true` and call
`POST /api/v1/sessions/{id}/stop?force=false&reap_host=true&if_quiescent=true`
rather than `force=true`; Bridge re-checks quiescence atomically under the
turn lock and returns HTTP `409 Conflict` if work is still active. Across
daemon restarts and zero-downtime cutovers, Bridge marks recoverable
sessions `reattach_pending` before serving HTTP and preserves durable
`RUNNING` state until the surviving Host explicitly confirms
`turn_in_flight=False` with `turn_tracking_reliable=True`.

## Resume the same native conversation

For a managed worktree, use its authoritative head through the Worktrees owner
when available; if that authority cannot be resolved, preserve the identity and
report the gap. For an anchor or arbitrary working directory, use the
last-known current conversation for that directory through its existing owner.
Do not select a newer test session or treat an unavailable catalog as empty.

After confirming no conflicting process or launch remains, use the selected
host's supported resume path and retain the same native ID and hosting mode.
Bridge's [exact workspace resume](target-inventory.md#exact-workspace-resume)
has explicit runtime capability requirements; unavailable support is a recovery
gap, not permission to create a replacement. Verify the returned native ID and
actual continuation rather than just a successful launcher response.

Diagnose a failed resume before replacement. Use supported same-owner context
continuity when available, not routine `end` plus `create` at a fixed context
percentage. A new conversation is a last resort when the retained one cannot
be recovered, or an explicit successor transfer is intended. Preserve the old
records, objective and unresolved effects and use the owning lifecycle's
handoff procedure. Handoff alone does not authorize deleting Bridge history.
Use [troubleshooting](../skills/agent-bridge-troubleshooting/SKILL.md) for the
separately authorized destructive-replacement case.

For Worktrees registry repair, when that plugin is installed, its
[stop-and-resume guide](../../agent-worktrees/docs/session-stop-and-resume.md)
and repairing-worktrees skill add the worktree-specific procedure. They are
not prerequisites for Bridge-only conversation recovery.

## Elevated Windows sessions after resume

On Windows, the primary (non-elevated) Bridge relays an elevated session over
ACP-over-WebSocket (`acp-connect`) to the elevated sub-daemon. Inside the
elevated sub-daemon, the resumed Copilot conversation keeps its original native
UUID, while the **primary Bridge** stores the sub-daemon's shorter 12-character
relay session ID in `acp_session_id`.

### Supported keyed follow-up

After resuming an elevated singleton or elevated managed session, address the
same conversation through the default exact Bridge selector with its explicit
project scope (omit `--legacy-selector`, `--expected-native-session-id`, and
`--no-resume`):

```bash
agent-bridge --project <repo> show <bridge-session-id> --json
agent-bridge --project <repo> send <bridge-session-id> --key <key> "<prompt>"
```

This resolves the primary Bridge session and its relay `acp_session_id` and
submits through durable keyed managed-message acceptance
(`POST /api/v1/sessions/{id}/messages`), preserving both `--key` deduplication
and the same resumed elevated conversation.

### Recovering from `unkeyed_admission_target` or `expected_native_mismatch`

- **`--legacy-selector --key` returns `unkeyed_admission_target` (exit 2):**
  Legacy ACP selection does not forward `--key`. Omit `--legacy-selector` and
  target the exact Bridge session ID (or handle) with `--project <repo>`.
- **`--expected-native-session-id <copilot-uuid> --no-resume --key` returns
  `expected_native_mismatch` (exit 69, `retryable: false`):** The primary
  Bridge fails closed because it stores the elevated sub-daemon relay ID in
  `acp_session_id` and cannot independently verify the inner Copilot native
  UUID on that fence.

Both refusals happen before turn admission and release the uncommitted `--key`
reservation without changing the turn count. Recover without dropping `--key`
or changing conversations:

1. Inspect the resumed session on the primary Bridge:
   `agent-bridge --project <repo> show <bridge-session-id> --json`.
2. Resend with the **same `--key`** via the default exact Bridge selector:
   `agent-bridge --project <repo> send <bridge-session-id> --key <key> "<prompt>"`.
3. Only if strict `--no-resume` primary turn admission is required, first
   confirm the inner elevated conversation independently, then pass the
   primary session's relay ID to `--expected-native-session-id` with the same
   `--key` (`bridge.session_id` in `show --json` — distinct from
   `bridge.managed_session_id` — or `acp_session_id` in `resume --json`).
   Never drop `--key`, pass `--force`, or start a replacement conversation to
   bypass a mismatch.
