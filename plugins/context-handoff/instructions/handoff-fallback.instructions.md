---
applyTo: "**"
---

# Context Handoff -- durable fallback guidance

Loads without `context-handoff`; needs only a shell.

## Preparing a brief

For native context-only rollover, follow the host's checkpoint cadence, revision
and terminal ordering via the skill's current-owner recovery flow -- no custom
pickup or competing verification loop. Preserve the parent gate, original
approval evidence/limits, holds, unresolved work, live obligations and one next
action. The sequence below is only for real new-owner/process transfer or
diagnosed unavailable-native recovery; policy caps or partial-clear errors never
justify alternate sessions.

Never end a turn with work outstanding, no handoff. Trigger on
context-pressure (no confirmation), or once agreed on turn-end. Quiesce
FIRST, before sync (running tasks still write into the tree): capture
progress, stop owned shells (`stop_powershell`/`stop_bash`) or wait out
owned agents (no stop exists; if unsafe under pressure, note left-running,
why); always stop owned schedules, no exception (re-arm is separate,
successor-side, post-cutover). THEN sync: `node "$CH" sync-worktree`
(*CLI fallback*; never `git rebase`/`agent-worktrees git sync`, which
bypass the guard); non-`synced` isn't fatal, note why. Self-audit: re-scan
turns for open self-flags and confirm each resolved (empty = checked, not
assumed). Compose **Original Request/Continuing
Objective/Progress/Successor Work Roster/Outstanding Background Flows &
External State/Authorization Evidence & Limits/Completion Gates/Re-Handoff
Instructions** (or if effort-backed, **Active Effort/Next Slice/Immediate
Session Delta**) -- route an open hit into Next Slice, else active effort
if outside this leg. Carry original approval references/wording,
scope/exclusions, limits and later holds/revocation; recover missing
evidence before affected effects; the baton grants no permission. Never
drop an open flow/state -- name it. Prefer `generate_handoff_prompt` ->
compose -> `save_handoff_prompt` -> `trigger_handoff`; else the CLI below.

## Consuming a brief + recording head

Start from a short goal, limits/holds, live obligations, one next action and a
source outline; read effort, journal, checkpoint, history and PR pointers only
as needed, never a full reload. Keep the completion gate.

Prefer `/consume-handoff`; a claimed-handoff names the claimant --
state that id, never "nothing to do." Disconnect isn't an answer:
retry once, then CLI. Verify: spot-check history before "nothing
outstanding". Names worktree if available -- pull `agent-worktrees
worktree-status-bundle --worktree <id> --json` <!-- marketplace-isolation: allow diagnostic-tooling -->
for lineage; `agent-worktrees` records head (if missed:
`agent-worktrees bind-session --worktree-dir "$PWD"`).

## CLI fallback
```bash
CH_ROOT="${COPILOT_PLUGIN_ROOT:-$HOME/.copilot/installed-plugins/copilot-extensions/context-handoff}"
CH="$CH_ROOT/extensions/context-handoff/handoff-cli.mjs"
node "$CH" sync-worktree --json --cwd "$PWD"
node "$CH" save --title "<t>" --prompt-file "<f.md>" --session-id "$COPILOT_AGENT_SESSION_ID" --cwd "$PWD"
```
`check-heads`/`trigger`/`consume`/`list-sessions`/`get-previous-session`/`abort`
share that shape; `node "$CH" help` lists every verb. PowerShell: same paths
under `$HOME\.copilot\...`, `node $CH <verb> ...`

## If the plugin failed to load

1. Read the session folder's
   `instructions/context-handoff/session-guidance.instructions.md`; else
   the newest `files/handoff-*.md` across sessions.
2. Seed: `agent-worktrees head-session --worktree "<id>" --json` /
   `agent-worktrees handoffs-check --worktree-id "<id>" --json`.
3. Consume via the CLI above, then `agent-worktrees bind-session`.
4. Never hand-kill a pane: rerun `handoffs-check` with `--execute`; if
   stuck, a human or `agent-worktrees doctor --fix`.
No store, no `node`? Write `handoff-<slug>.md` under state `files/`
(create first); state path; tell user `/clear`, "Read <path>, resume."
No auto-pickup/claim-tracking/supersession.
