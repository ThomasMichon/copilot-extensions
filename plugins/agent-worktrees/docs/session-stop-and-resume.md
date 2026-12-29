# Stop a process; preserve its session

Stopping Copilot ends a process activation, not the durable conversation.
Resume that conversation by default. Conclude a session only as part of
worktree finalization or an explicit handoff to a successor. A quiet terminal,
missing process, stale lock, stopped Bridge row or completed turn is not a
reason to conclude it.

This is the operating policy for CLI and ACP (Agent Client Protocol) sessions.
The existing lifecycle primitives can express broader transitions; their
availability does not authorize using conclusion as process cleanup.

## Select the retained conversation

- **Managed worktree:** resolve its authoritative head through Worktrees.
  Preserve that native session ID even when no process or Bridge row exists.
  One-shot `copilot -p` / `copilot --prompt` sessions get worktree context
  without automatic registration or a head claim. Explicit binding and
  handoff still work.
- **Anchor or arbitrary working directory:** use the last-known current
  conversation for that directory through its existing session owner. A
  managed-worktree head is not required for these sessions.
- **Uncertain identity or liveness:** inspect the exact owner's catalog and
  retained session evidence. Do not select by the newest timestamp alone,
  promote a test session, or interpret an unavailable lookup as absence.

Keep the current conversation, hosting mode, model assignment, pending
messages, claims and unfinished work. A mode change or a new conversation
needs its own applicable authority. Do not start a second writer while the
original process or an accepted launch may still exist.

## Stop an authorized target

1. Preserve its native identity and work. Respect in-flight effects, child
   work and any owner checkpoint or stop requirements.
2. Request graceful exit through the existing host: `/exit` for an interactive
   CLI, or the ACP host's supported graceful stop/shutdown operation.
3. Check the result. A disconnected client or a Bridge `stopped` status does
   not by itself prove the Copilot process exited; some stop paths detach a
   retained host.
4. If graceful operations fail, use an authorized force-stop on the exact
   confirmed Copilot process through its owner. Recheck process identity
   before termination. Do not kill by executable name or stop unrelated hosts,
   mux servers or shared services.
5. Verify the process outcome and retain any uncertainty. Preserve the
   transcript and catalog entry. Remove a stale process lock only through
   supported recovery after confirming its holder is gone.

Neither `conclude-session` nor a hand-edited catalog is a process-stop tool.
`deregister-session` closes an activation association; it does not stop a
process or conclude the conversation. Do not fabricate lock files to make a
stopped session appear live.

## Resume, hand off, or finalize

After confirming no conflicting process or launch remains, resume the same
native conversation through its owner. Verify the returned native ID and
actual continuation, not merely that a launcher returned successfully.
Use Bridge's [exact workspace resume](../../agent-bridge/docs/target-inventory.md#exact-workspace-resume)
when the selected runtime supports it; use
[Worktrees recovery](../skills/repairing-worktrees/SKILL.md) for registry damage.
A failed resume calls for diagnosis and supported recovery, not an automatic
`end` plus `create`.

A new conversation is a last resort when the retained one cannot be recovered,
or an explicit successor handoff is intended. Preserve the original records,
capture the continuing objective and unresolved effects, and record succession
through the lifecycle owner. A handoff does not authorize deleting Bridge
history. If no supported repair or handoff can express the transition, report
that gap rather than editing the catalog or silently replacing the session.

When the worktree objective and all publication and resource obligations are
settled, use normal finalization. A process stop alone never proves that work
is complete or that a worktree can be removed.
