// Registered slash commands for context-handoff.

import { basename } from "node:path";
import { formatIntentOutline } from "./intent-outline.mjs";
import { ACTOR_OPERATOR, parseOverrideArgs } from "./live-control.mjs";

export function createExtensionCommands(ctx) {
  const { state, core } = ctx;

  return [
    {
      name: "handoff-continue",
      description:
        "Generate a handoff for THIS session, store it, and trigger the " +
        "pending-handoff signal flow (only wired up automatically when " +
        "mode: auto is configured -- see the context-handoff skill's Mode " +
        "gate). This is the explicit human yes-path: it does NOT spawn or " +
        "retire sessions, but it does arm the baton for any human or " +
        "control system watching the worktree, dispatch task, or " +
        "session-state marker when automatic mode is enabled.",
      handler: async (invocation) => {
        ctx.ensureState(invocation);
        await ctx.pressure.awaitConfig();
        await ctx.getSession().send({
          source: "system",
          prompt:
            "Perform a handoff now (the operator invoked /handoff-continue, " +
            "which is explicit authorization). Steps: (1) quiesce owned " +
            "background work FIRST, before syncing -- capture whatever " +
            "partial results an owned background agent/async shell " +
            "produced, then stop or wait it out (`stop_powershell`/" +
            "`stop_bash`), and always stop every owned `manage_schedule` " +
            "entry (re-arming, if the successor needs it, is a separate, " +
            "named, post-cutover action -- never a reason to leave one " +
            "running now; see the skill's 'Quiesce owned background work " +
            "before triggering' section); (2) THEN sync the worktree onto " +
            "the latest default branch -- quiescing first matters because " +
            "a still-running task could keep writing into this worktree " +
            "while this sync inspects, commits, or rebases it -- inspect " +
            "the tree before " +
            "committing anything (never blanket-commit via `git add -A`/" +
            "`git commit -a`; stage and commit only paths you recognize as " +
            "your own reviewed, intentional changes this session; if " +
            "anything looks unfamiliar, untracked, or possibly sensitive, or " +
            "you are unsure it is safe to commit, skip the sync entirely and " +
            "note in the brief that the worktree may be behind the default " +
            "branch), then run the payload-local `handoff-cli.mjs " +
            "sync-worktree` command (NOT a bare `agent-worktrees git " +
            "sync`) -- see the context-handoff skill's 'Sync before " +
            "triggering' section for the exact invocation; it shares the " +
            "same lock and rebase guard as the force-tier path; note any " +
            "conflict in the brief rather than blocking on it); (3) call " +
            "generate_handoff_prompt to collect session facts; (4) compose " +
            "continuation markdown per the context-handoff skill -- use its " +
            "compact effort-backed shape when a valid open active effort exists, " +
            "otherwise the full standalone shape; (5) call trigger_handoff with " +
            "that markdown as `prompt_text` and a short specific `title`. " +
            "trigger_handoff always stores/refreshes the baton and ends with " +
            "the final short handoff prompt/seed; it only signals pending " +
            "handoff state across the available systems and waits briefly for " +
            "a pickup when `.context-handoff/config.yaml`'s `mode` is `auto` " +
            "(the default, `manual-only`, skips that live-cutover signaling " +
            "entirely). Do NOT claim the baton auto-loads on restart; if no " +
            "control system picks it up (or automatic mode is disabled), " +
            "follow the manual instructions it printed.",
          displayPrompt: "Trigger handoff pickup (/handoff-continue)",
        });
      },
    },
    {
      name: "consume-handoff",
      description:
        "Dig up this worktree's pending handoff and inject its continuation " +
        "prompt into THIS session (foreground). Consumes the agent-dispatch " +
        "handoff task if present, else the newest matching worktree handoff file.",
      handler: async (invocation) => {
        ctx.ensureState(invocation);
        await ctx.pressure.awaitConfig();
        const session = ctx.getSession();
        const cwd = state.cwd || process.cwd();
        const sid = state.sessionId || invocation?.sessionId || "unknown";

        if (core.agentDispatchAvailable()) {
          const bindSid = sid && sid !== "unknown" ? sid : null;
          const wtDir = core.agentWorktreesGet("worktree-dir", cwd, bindSid);
          const worktree = wtDir ? basename(wtDir) : null;
          if (worktree) {
            const task = core.findHandoffTask(cwd, worktree);
            if (task) {
              const consumed = core.consumeDispatchHandoffTask(cwd, task.id, sid, true);
              const body = consumed?.payload || "";
              if (!consumed?.ok || !body) {
                await session.log(
                  `Found handoff task ${task.id.slice(0, 8)} but could not claim ` +
                    "and load it. Nothing was injected.",
                  { level: "warning" },
                );
                return;
              }
              try {
                await session.send({
                  source: "system",
                  prompt: core.buildResumePrompt(
                    body,
                    "agent-dispatch task",
                    {
                      deferredTaskId: task.id,
                      predecessorSession: consumed.predecessorSession,
                      worktree: consumed.worktree,
                    },
                  ) + "\n\n" + formatIntentOutline(await ctx.getIntentObservation().facts()),
                  displayPrompt: `Resuming handoff ${task.id.slice(0, 8)} from agent-dispatch`,
                });
                core.markDeliveryPromptInjected(consumed.checkpointState);
              } catch {
                await session.log(
                  `Claimed handoff task ${task.id.slice(0, 8)}, but prompt injection failed. ` +
                    "The task remains owned and the durable delivery checkpoint can retry it in this same successor.",
                  { level: "warning" },
                );
              }
              return;
            }
          }
        }

        const checkpoint = core.findTaskDeliveryCheckpoint(cwd, sid);
        if (checkpoint?.handoffToken) {
          const resumed = core.consumeDispatchHandoffTask(
            cwd,
            checkpoint.handoffToken,
            sid,
            true,
          );
          if (resumed?.ok) {
            await session.send({
              source: "system",
              prompt: core.buildResumePrompt(
                resumed.payload,
                "task-backed delivery checkpoint",
                {
                  deferredTaskId: checkpoint.handoffToken,
                  predecessorSession: resumed.predecessorSession,
                  worktree: resumed.worktree,
                },
              ) + "\n\n" + formatIntentOutline(await ctx.getIntentObservation().facts()),
              displayPrompt: `Resuming checkpoint ${checkpoint.handoffToken.slice(0, 8)}`,
            });
            core.markDeliveryPromptInjected(resumed.checkpointState);
            return;
          }
        }

        const file = core.findHandoffFile(cwd, sid);
        if (file) {
          const consumed = core.consumeFileHandoff(cwd, sid, file.record.id, file.path);
          if (!consumed?.ok) {
            await session.log(
              consumed?.message || "Found a handoff file but could not consume it.",
              { level: "warning" },
            );
            return;
          }
          await session.send({
            source: "system",
            prompt: core.buildResumePrompt(consumed.payload, `file ${file.path}`, {
              predecessorSession: consumed.predecessorSession,
              worktree: consumed.worktree,
            }) + "\n\n" + formatIntentOutline(await ctx.getIntentObservation().facts()),
            displayPrompt: `Resuming handoff ${consumed.id || basename(file.path)}`,
          });
          return;
        }

        await session.log(
          "No pending handoff found for this worktree (no agent-dispatch task " +
            "and no matching worktree handoff file). If you have a handoff prompt, paste it directly.",
          { level: "warning" },
        );
      },
    },
    {
      name: "resume-handoff",
      description:
        "Compatibility alias for /consume-handoff. Asks this session to invoke " +
        "the canonical stored-handoff consumer.",
      handler: async (invocation) => {
        ctx.ensureState(invocation);
        await ctx.pressure.awaitConfig();
        await ctx.getSession().send({
          source: "system",
          prompt:
            "Invoke /consume-handoff now to load this worktree's pending " +
            "handoff and continue from its stored brief.",
          displayPrompt: "Resume stored handoff",
        });
      },
    },
    {
      name: "handoff-pressure",
      description:
        "Live control of automatic context-pressure handling for THIS session " +
        "only (never written to config): /handoff-pressure [status | pause | " +
        "resume | clear | set soft=60 hard=150k force=78%]. Edits to " +
        ".context-handoff/config.yaml also reload automatically mid-session.",
      handler: async (invocation) => {
        ctx.ensureState(invocation);
        let request;
        try {
          request = parseOverrideArgs(invocation?.args);
        } catch (error) {
          ctx.log(`[Context Handoff] /handoff-pressure: ${error.message}`, { level: "warning" });
          return;
        }
        const result = await ctx.pressure.applyPressureOverride(request, ACTOR_OPERATOR);
        ctx.log(
          result.ok ? result.text : `[Context Handoff] /handoff-pressure: ${result.text}`,
          result.ok ? undefined : { level: "warning" },
        );
      },
    },
  ];
}
