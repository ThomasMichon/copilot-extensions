// Registered extension tools for context-handoff.
//
// Receives core handoff helpers via `ctx.core` (imported from handoff-core.mjs
// by extension.mjs) so loader-level test interception and clean dependency
// injection work identically.

import {
  formatAuthorizationEvidence,
  validateAuthorizationEvidence,
} from "./handoff-markdown.mjs";
import { formatIntentOutline } from "./intent-outline.mjs";
import { ACTOR_AGENT, parseThresholdValue } from "./live-control.mjs";
import { nativePressurePrompt } from "./native-context.mjs";
import { formatContextUsage } from "./thresholds.mjs";

export const FORCE_TIER_SYNC_ARM_TIMEOUT_MS = 15000;
export const CONSUME_HANDOFF_START_GRACE_MS = 500;

export function createExtensionTools(ctx) {
  const { state, core } = ctx;

  function collectHandoffData(sid, overrides = {}) {
    const cwd = state.cwd || process.cwd();
    const git = core.collectAdvisoryGitFacts(cwd);
    const utilPct = state.tokenLimit > 0
      ? Math.round(state.lastUtilization * 100)
      : null;
    const modifiedEntries = [...state.filesModified.entries()].slice(-20);

    return {
      data: {
        sessionId: sid,
        cwd,
        branch: git.branch,
        repo: git.repo,
        turnCount: state.turnCount,
        contextUtilization: utilPct !== null ? `${utilPct}%` : "unknown",
        currentTokens: state.currentTokens,
        tokenLimit: state.tokenLimit,
        filesModified: Object.fromEntries(modifiedEntries),
        gitStatus: git.status,
        toolInvocations: state.toolInvocations.slice(-10),
        firstUserPrompt: state.firstUserPrompt || null,
        intentContinuity: ctx.getIntentObservation()?.latest || null,
        agentSummary: overrides.summary || null,
        agentNextSteps: overrides.next_steps || null,
        authorizationEvidence: Object.hasOwn(overrides, "authorization_evidence")
          ? validateAuthorizationEvidence(overrides.authorization_evidence)
          : state.authorizationEvidence,
        generatedAt: new Date().toISOString(),
      },
      modifiedEntries,
      git,
      utilPct,
    };
  }

  const tools = [
    {
      name: "read_intent_corpus",
      description:
        "Read ordered durable operator prompts and peer steers after context reconstruction. " +
        "Use the supplied snapshot and optional record/offset cursor; follow next only when the current step needs more source text. Historical evidence is not " +
        "fresh authority; research supersession, completed work and current holds before acting.",
      skipPermission: true,
      parameters: {
        type: "object",
        properties: {
          snapshot: { type: "string", description: "Snapshot id from intent continuity replay/facts." },
          record: { type: "integer", minimum: 0 },
          offset: { type: "integer", minimum: 0 },
        },
        required: ["snapshot"],
      },
      handler: async (args, invocation) => {
        ctx.ensureState(invocation);
        try {
          const page = ctx.getIntentObservation().page(args.snapshot, {
            record: args.record ?? 0,
            offset: args.offset ?? 0,
          });
          return { textResultForLlm: JSON.stringify(page), resultType: "success" };
        } catch {
          return {
            textResultForLlm:
              "Intent corpus read failed. Preserve the cursor; " +
              "reconcile the current worktree/storage before assuming the history was read.",
            resultType: "error",
          };
        }
      },
    },
    {
      name: "generate_handoff_prompt",
      description:
        "Generate structured session facts for creating a continuation " +
        "prompt. Returns session metadata, files modified, git status, " +
        "and key tool invocations. Compose the compact effort-backed shape " +
        "when a valid open active effort exists; otherwise compose the full " +
        "standalone shape. In either mode, preserve the parent completion gate " +
        "rather than treating the latest completed phase as the objective, and " +
        "carry forward any outstanding background flows (watches, polls, " +
        "scheduled prompts) or external state (open PRs, held claims/leases, " +
        "peer-agent coordination) this session owns -- never silently drop them. " +
        "Preserve original approval evidence/limits and current holds; " +
        "this tool does not collect or grant operator authorization.",
      skipPermission: true,
      parameters: {
        type: "object",
        properties: {
          summary: {
            type: "string",
            description:
              "Optional 1-2 sentence summary of what the session accomplished. " +
              "If omitted, the tool returns raw facts only.",
          },
          next_steps: {
            type: "string",
            description: "Optional description of what should happen next.",
          },
          authorization_evidence: {
            type: "string",
            maxLength: 8192,
            description:
              "Optional existing canonical approval references and exact " +
              "applicable scope/limits/holds, at most 8192 UTF-8 bytes. " +
              "Persist originals in the current-owner checkpoint/effort first. " +
              "The in-module cache is lost on reconnect/refork and is not " +
              "an approval or live grant store; empty " +
              "text explicitly marks evidence unavailable.",
          },
        },
      },
      handler: async (args, invocation) => {
        ctx.ensureState(invocation);
        await ctx.pressure.awaitConfig();
        let nativeObservation;
        let observedRevision;
        for (let attempt = 0; attempt < 3; attempt++) {
          observedRevision = state.windowRevision;
          nativeObservation = await ctx.pressure.observeNativeContext(true);
          if (observedRevision === state.windowRevision) break;
        }
        if (observedRevision !== state.windowRevision) {
          ctx.warnOnce(
            "generate-native-revision-drift",
            "[Context Handoff] Native observation changed repeatedly; retry generation before choosing continuity.",
          );
          return {
            textResultForLlm:
              "Continuity observation changed during generation. Retry generate_handoff_prompt; no handoff state was latched.",
            resultType: "error",
          };
        }
        const sid = state.sessionId || invocation?.sessionId || "unknown";
        const { data: handoffData, modifiedEntries } = collectHandoffData(sid, args);
        handoffData.intentContinuity = await ctx.getIntentObservation().facts();
        state.authorizationEvidence = handoffData.authorizationEvidence;

        if (!nativeObservation.native) state.handoffGenerated = true;

        return {
          textResultForLlm: [
            nativeObservation.native
              ? nativePressurePrompt(
                formatContextUsage(state.currentTokens, state.tokenLimit),
                "requested",
                nativeObservation,
              ) +
                "\nThe custom transfer instructions below apply only to an explicit " +
                "new-owner/process handoff, not native context-only rollover."
              : "",
            "## Handoff Data",
            "",
            `**Session:** ${handoffData.sessionId}`,
            `**CWD:** ${handoffData.cwd}`,
            `**Branch:** ${
              handoffData.branch === null
                ? "(unavailable)"
                : handoffData.branch || "(detached)"
            }`,
            `**Turn count:** ${handoffData.turnCount}`,
            `**Context utilization:** ${handoffData.contextUtilization}`,
            "",
            "### Canonical Goal and Intent Corpus",
            formatIntentOutline(handoffData.intentContinuity),
            "",
            handoffData.firstUserPrompt
              ? "### Original Request\nUse the genuine prompts and capture status in the corpus above. " +
                "Recover uncaptured input from bounded native source history; no shortened request substitutes for it.\n"
              : "",
            "### Files Modified",
            ...modifiedEntries.map(
              ([filePath, info]) => `- \`${filePath}\` (${info.tool}, turn ${info.turnIndex})`,
            ),
            "",
            "### Git Status",
            "```",
            handoffData.gitStatus === null
              ? "(unavailable)"
              : handoffData.gitStatus || "(clean)",
            "```",
            "",
            args.summary ? `### Agent Summary\n${args.summary}\n` : "",
            args.next_steps ? `### Agent Next Steps\n${args.next_steps}\n` : "",
            formatAuthorizationEvidence(handoffData.authorizationEvidence),
            "",
            "---",
            "Now follow the context-handoff skill:",
            "1. Compose handoff markdown from this data plus your live context.",
            "   Use the compact effort-backed shape when a valid open active",
            "   effort exists; otherwise use the full standalone shape. Keep",
            "   separate completion gates for this handoff leg and the parent",
            "   objective/worktree.",
            "   A completed phase is progress, not a reason to omit later work.",
            "   If this repo also has an effort capability, use that binding to",
            "   let one session own only a natural slice of the larger objective;",
            "   stride forward confidently, stop at a clean boundary, and hand off",
            "   the next slice rather than forcing one session to bite off the",
            "   entire effort.",
            "   If the parent objective truly has no actionable work left, do not",
            "   create a handoff merely to report that fact; finish instead.",
            "   Include an 'Outstanding Background Flows & External State'",
            "   section: never silently drop active watches/polls/scheduled",
            "   prompts, open PRs, held claims/leases/dispatch tasks, or",
            "   peer-agent coordination this session owns -- carry each forward",
            "   as resumable or as an explicit open item; write \"none\" only",
            "   when genuinely none exist.",
            "   Include 'Authorization Evidence & Limits' in either shape:",
            "   original approval references/wording, applicable operations,",
            "   destinations/resources/owners/effects and accepted blast radius,",
            "   exclusions, limits, retry/revision policy and current changes.",
            "   Stamp upfront/one-time decisions in the current-owner checkpoint",
            "   or canonical effort first; recover missing evidence boundedly.",
            "   Cached text is not current authority or a new permission grant.",
            "2. Distinguish the trigger BEFORE saving:",
            "   - If context pressure is the reason for the handoff and work",
            "     remains: quiesce owned background work FIRST, before",
            "     syncing -- capture whatever partial results any background",
            "     agent/async shell this session still owns has produced,",
            "     then stop an owned shell directly",
            "     (`stop_powershell`/`stop_bash`) or wait for an owned agent",
            "     to actually finish (no stop primitive exists for it --",
            "     observe its completion, a sent closing message is not",
            "     enough); if waiting/stopping cleanly isn't safe in the time",
            "     available, note in the brief that it was left running and",
            "     why (same escape hatch as an unresolved sync conflict).",
            "     This escape hatch is for agents/shells ONLY -- ALWAYS stop",
            "     any `manage_schedule` entry this session created, with no",
            "     exception for one the brief plans to ask the successor to",
            "     re-arm (see the skill's 'Quiesce owned background work",
            "     before triggering' section) -- a stopped schedule can be",
            "     named for re-arming afterward; a schedule left running",
            "     because it will supposedly be re-armed can race the",
            "     successor instead. Quiesce BEFORE sync because a",
            "     still-running task can keep writing into this worktree",
            "     while the sync below inspects, commits, or rebases it.",
            "     THEN sync the worktree onto the latest default branch --",
            "     first inspect the tree -- never",
            "     blanket-commit (`git add -A`/`git commit -a`); stage and",
            "     commit only paths you recognize as your own reviewed,",
            "     intentional changes this session. If anything looks",
            "     unfamiliar, untracked, or possibly sensitive, or you are",
            "     unsure it is safe to commit, skip the sync entirely and",
            "     note in the brief that the worktree may be behind the",
            "     default branch. Otherwise commit local WIP, then run the",
            "     payload-local `handoff-cli.mjs sync-worktree` command (NOT",
            "     a bare `agent-worktrees git sync`) -- see the",
            "     context-handoff skill's 'Sync before triggering' section",
            "     for the exact invocation; it shares the same lock and",
            "     rebase guard as the force-tier path. Note any conflict in",
            "     the brief rather than blocking on it. THEN call",
            "     generate_handoff_prompt ONE MORE TIME (this is the only",
            "     rerun -- do not call it a third time) so the Git Status",
            "     you compose from reflects the post-quiesce/post-sync state",
            "     (even if both looked like a no-op: a WIP commit or a",
            "     failed sync attempt both change what the successor needs",
            "     to know, whether or not the branch itself moved). If you",
            "     already quiesced and synced since this handoff started and",
            "     are reading this from that second call's own response,",
            "     stop re-running it -- proceed straight to composing. Then",
            "     call save_handoff_prompt, then call",
            "     trigger_handoff immediately. Do NOT ask for confirmation",
            "     first; continuity is the point.",
            "   - If you are otherwise done with the requested work and would end",
            "     the turn by listing follow-up ideas/questions: call",
            "     save_handoff_prompt now (a not-yet-approved handoff has no",
            "     sync to reflect yet), replace that list with one short offer",
            "     to continue via handoff. Only after the user says yes:",
            "     quiesce owned background work FIRST (same as above -- only",
            "     now that the user has agreed is it correct to stop things",
            "     the successor would otherwise inherit live), THEN sync",
            "     the worktree (quiescing before sync avoids syncing a",
            "     worktree a still-running task could still write into),",
            "     THEN call generate_handoff_prompt and",
            "     save_handoff_prompt ONE MORE TIME each (this is the only",
            "     rerun -- do not call either a third time) -- even if the",
            "     sync and quiescing",
            "     both looked like a",
            "     no-op -- so the stored baton reflects the post-sync,",
            "     post-quiesce state;",
            "     trigger_handoff otherwise reuses the pre-sync brief and",
            "     silently omits a WIP commit, a failed sync, a conflict, or a",
            "     stopped background task's results. Then call",
            "     trigger_handoff. Never sync, quiesce, or commit",
            "     before the user has agreed, unless autopilot or prior",
            "     authorization already covers that turn-end follow-up path.",
            "save_handoff_prompt stores the handoff — as an agent-dispatch task",
            "when a coordinator is reachable, else a one-time worktree-state",
            "file — and returns the short handoff prompt plus its exact",
            "HANDOFF_SEED/HANDOFF_TOKEN identifiers.",
            "Do NOT paste the handoff contents or claim the handoff auto-loads",
            "on restart (it does not). The one exception to \"do not commit\" is",
            "the deliberate WIP-commit-then-sync step above -- never commit for",
            "any other reason as part of handling a handoff.",
          ].join("\n"),
          resultType: "success",
        };
      },
    },
    {
      name: "save_handoff_prompt",
      description:
        "Store the composed handoff markdown and return the short prompt/seed " +
        "that a human or control system can use to resume it later. This is the " +
        "routine, non-committal step: safe to call whenever you reach a natural " +
        "stopping point. Use it both for context-pressure handoffs that will " +
        "trigger immediately and for turn-end follow-up handoffs where you want " +
        "to preserve the baton before offering the user a low-friction yes/no " +
        "choice. When an agent-dispatch coordinator is reachable, " +
        "the handoff is stored as a *proposed, handoff-labeled task* pinned to " +
        "this worktree (payload = the markdown, no session file) and resumed via " +
        "/resume-handoff; otherwise it falls back to a one-time file in this " +
        "worktree's agent-worktrees state directory outside the repo checkout. " +
        "Call this after composing the handoff from generate_handoff_prompt " +
        "data. Pass the markdown as `prompt_text` (the `prompt` alias is also " +
        "accepted); an optional short `title` labels the task. Returns the short " +
        "handoff prompt plus exact `HANDOFF_SEED:` / `HANDOFF_TOKEN:` lines for " +
        "later manual or tool-driven pickup. The handoff is NEVER loaded " +
        "automatically by a future session.",
      skipPermission: true,
      parameters: {
        type: "object",
        properties: {
          prompt_text: {
            type: "string",
            description: "The composed effort-backed or standalone handoff markdown.",
          },
          title: {
            type: "string",
            description:
              "Optional short, specific title for the handoff task (e.g. " +
              "'Fix agent-dispatch producer recovery'). Used only in the " +
              "agent-dispatch task path.",
          },
          prompt: {
            type: "string",
            description: "Alias for prompt_text (accepted for convenience).",
          },
        },
      },
      handler: async (args, invocation) => {
        ctx.ensureState(invocation);
        await ctx.pressure.awaitConfig();
        const sid = state.sessionId || invocation?.sessionId;
        if (!sid || sid === "unknown") {
          return "Cannot save handoff prompt: sessionId is unavailable.";
        }

        const text = (args?.prompt_text ?? args?.prompt ?? "").toString().trim();
        if (!text) {
          return (
            "Cannot save handoff: pass the composed handoff markdown as `prompt_text` " +
            "(the `prompt` alias is also accepted). Nothing was written."
          );
        }

        const cwd = state.cwd || process.cwd();
        const title = core.normalizeHandoffTitle(args?.title);
        const stored = core.storeHandoff({ promptText: text, sid, cwd, title });
        if (!stored?.storage) {
          return (
            "Cannot save handoff: no safe task or file store was available. " +
            `${stored?.error || "Nothing was written."}`
          );
        }
        const handoffSeed = core.buildSeedForStored(stored);
        state.pendingHandoff = {
          seed: handoffSeed,
          token: stored.id,
          storage: stored.storage,
          worktree: stored.metadata?.worktree || null,
        };
        return (
          `Handoff stored (${stored.storage}: ${stored.id}). This preserves the ` +
          "baton without arming the pickup flow.\n\n" +
          "For native-selected context-only continuity, use the native checkpoint flow " +
          "instead of the custom transfer instructions below; a saved custom baton " +
          "does not require a new owner or authorize pickup.\n\n" +
          "If this handoff exists because context pressure is rising and work " +
          "still remains: you should already have quiesced owned background " +
          "work (stopped or waited out owned background agents/async shells " +
          "after capturing their partial results, and stopped every owned " +
          "`manage_schedule` entry -- see the skill's 'Quiesce owned " +
          "background work before triggering' section) BEFORE syncing the " +
          "worktree onto the latest default branch (see the context-handoff " +
          "skill's 'Sync before triggering' section) and calling " +
          "generate_handoff_prompt -- quiescing first avoids syncing a " +
          "worktree a still-running task could still write into -- call " +
          "`trigger_handoff` directly now.\n\n" +
          "If this is a turn-end follow-up handoff, ask the user whether to " +
          "continue via handoff -- but only if they have not already said yes " +
          "since this baton was first saved; if you are calling this a SECOND " +
          "time because the user already agreed, skip straight to 'If they " +
          "already agreed' below instead of asking again. Only after they say " +
          "yes (the first time): quiesce owned " +
          "background work FIRST (same section as above -- only now that " +
          "the user has agreed is it correct to stop things the successor " +
          "would otherwise inherit live), THEN sync the worktree " +
          "(inspect the tree first -- never blanket-commit; skip the sync " +
          "entirely if anything looks unfamiliar or unsafe to commit), then " +
          "re-run generate_handoff_prompt and call save_handoff_prompt ONE " +
          "MORE TIME (this is the one required second save -- do not ask " +
          "again or repeat this cycle a third time) " +
          "-- even if the sync and quiescing both looked like a no-op -- so " +
          "the stored baton reflects the post-quiesce, post-sync state. " +
          "If they already agreed: this is that required second save -- stop " +
          "here and call trigger_handoff now; do not ask again, " +
          "re-quiesce, re-sync, or re-save. Never " +
          "quiesce, sync, or commit before the user has agreed, unless " +
          "autopilot or prior authorization already covers that turn-end " +
          "follow-up path.\n\n" +
          "If you later need manual continuation, open the successor session and " +
          "run `/consume-handoff`; if that command is unavailable, use the " +
          "payload-local context-handoff CLI with the recovery locator embedded " +
          "in the seed below.\n\n" +
          `HANDOFF_SEED: ${handoffSeed}\n` +
          `HANDOFF_TOKEN: ${stored.id}`
        );
      },
    },
    {
      name: "consume_handoff",
      description:
        "Consume a stored context handoff exactly once. For agent-dispatch " +
        "handoffs, pass task_id; for file-backed handoffs, pass handoff_id " +
        "(or path). The tool loads the handoff, marks file-backed handoffs " +
        "consumed so they do not replay, updates the predecessor session-state " +
        "marker when present, and returns the stored continuation without " +
        "performing any process management.",
      skipPermission: true,
      parameters: {
        type: "object",
        properties: {
          task_id: {
            type: "string",
            description: "agent-dispatch task id for a task-backed handoff.",
          },
          handoff_id: {
            type: "string",
            description: "File-backed handoff id, e.g. handoff-<session-id>.",
          },
          path: {
            type: "string",
            description: "Explicit file-backed handoff JSON path.",
          },
          defer_complete: {
            type: "boolean",
            description:
              "For task-backed handoffs, consume with --defer-complete so the " +
              "successor completes the task only when the handoff goal is reached.",
          },
        },
      },
      handler: async (args, invocation) => {
        ctx.ensureState(invocation);
        await ctx.pressure.awaitConfig();
        const cwd = state.cwd || process.cwd();
        const sid = state.sessionId || invocation?.sessionId || null;
        const taskId = (args?.task_id ?? "").toString().trim();
        const handoffId = (args?.handoff_id ?? "").toString().trim();
        const filePath = (args?.path ?? "").toString().trim();
        const deferComplete = Boolean(args?.defer_complete);

        const settleResult = await core.waitForWorktreeSyncToSettle(cwd, {
          timeoutMs: FORCE_TIER_SYNC_ARM_TIMEOUT_MS,
          startGraceMs: CONSUME_HANDOFF_START_GRACE_MS,
        });
        if (settleResult.waited && !settleResult.settled) {
          ctx.log(
            "[Context Handoff] consume_handoff: the predecessor's worktree " +
            "sync still appears to be in progress after the wait window; " +
            "proceeding anyway -- verify the worktree yourself if anything " +
            "looks unexpectedly stale or mid-rebase.",
            { level: "warning" },
          );
        } else if (settleResult.needsInspection) {
          ctx.log(
            "[Context Handoff] consume_handoff: the predecessor's worktree " +
            "sync lock recorded a holder that is no longer running, AND an " +
            "in-progress rebase was found -- the predecessor may have " +
            "crashed mid-sync. Inspect the worktree before trusting it; a " +
            "conflicted rebase may need `git rebase --abort` before continuing.",
            { level: "warning" },
          );
        }

        let result;
        if (taskId) {
          result = core.consumeDispatchHandoffTask(cwd, taskId, sid, deferComplete);
        } else if (handoffId || filePath) {
          result = core.consumeFileHandoff(cwd, sid, handoffId, filePath || null);
        } else {
          return (
            "Cannot consume handoff: pass task_id for an agent-dispatch handoff " +
            "or handoff_id/path for a file-backed handoff."
          );
        }

        return {
          textResultForLlm: core.formatConsumeResult(result, { deferComplete }) +
            (result?.ok ? "\n\n" + formatIntentOutline(await ctx.getIntentObservation().facts()) : ""),
          resultType: result?.ok ? "success" : "error",
        };
      },
    },
    {
      name: "trigger_handoff",
      description:
        "Signal that THIS session is ready for a handoff pickup, without " +
        "performing any process management. Before calling this, quiesce " +
        "owned background work (stop/wait out owned agents and shells after " +
        "capturing their results -- unless neither is safe to do in the time " +
        "available for an urgent context-pressure handoff, in which case note " +
        "what was left running and why instead of delaying; this exception " +
        "never applies to schedules -- always stop owned `manage_schedule` " +
        "entries) and sync the worktree -- in that order -- per the " +
        "context-handoff skill's quiescing and sync sections. Call this only " +
        "after the user said " +
        "yes to continuing via handoff, or when autopilot / prior explicit " +
        "authorization already permits it -- EXCEPT for context-pressure-driven " +
        "handoffs with work still left to do, which should trigger immediately " +
        "without asking. The tool may either reuse the current " +
        "session's most recently saved handoff or store fresh markdown passed as " +
        "`prompt_text` / `prompt`. It always: (1) drops the full handoff " +
        "markdown in this session's session-state folder; (2) durably stores " +
        "it (agent-dispatch task or worktree-state file); (3) notes it in the " +
        "worktree's own record (creates a pending-handoff entry so a " +
        "manually-consuming successor can still be promoted to head later -- " +
        "this step runs under ANY mode except `off`). ONLY when " +
        "`.context-handoff/config.yaml`'s `mode` is `auto` does that same note " +
        "additionally arm live-cutover (the default, `manual-only`, records " +
        "the entry but never arms it): (4) the pending-handoff entry becomes " +
        "one agent-worktrees' resident monitor may discover and claim on its " +
        "own, and worktree-visible PENDING-HANDOFF state refreshes when " +
        "agent-worktrees is available; (5) best-effort ping agent-bridge if " +
        "present; (6) wait up to 30 seconds for the CUTOVER to start (a " +
        "status-monitor `handoff_cutover_spawn` acknowledgement) -- not for " +
        "the successor to fully finish cold-starting and consume the " +
        "handoff, which legitimately takes longer and is not worth blocking " +
        "on. Regardless of mode, it always: (7) checks once whether a " +
        "cutover is already under way, already fully picked up, or neither " +
        "(under `manual-only` this is a single check, not a polling wait -- " +
        "steps 4-6 are the only ones actually skipped); and (8) prints " +
        "manual fallback guidance -- distinctly worded when automatic " +
        "cutover is simply disabled by mode versus when it was attempted " +
        "and nothing happened -- and (9) ALWAYS ends with the final short " +
        "handoff prompt/seed, with an explicit instruction that YOU MUST " +
        "relay that seed to the user VERBATIM (never paraphrase, summarize, " +
        "or invent your own wording for it). It NEVER checks panes or PIDs, " +
        "spawns or retires sessions, or performs any cutover itself.",
      skipPermission: true,
      parameters: {
        type: "object",
        properties: {
          prompt_text: {
            type: "string",
            description:
              "Optional composed handoff markdown. When supplied, trigger_handoff " +
              "stores/supersedes the baton first and then signals pickup in the " +
              "same tool call.",
          },
          handoff_token: {
            type: "string",
            description:
              "Optional stored handoff token to reuse instead of the session's " +
              "most recently saved baton.",
          },
          title: {
            type: "string",
            description:
              "Optional short title when `prompt_text` is supplied and a new " +
              "stored baton is being created in this tool call.",
          },
          prompt: {
            type: "string",
            description: "Alias for prompt_text (accepted for convenience).",
          },
        },
      },
      handler: async (args, invocation) => {
        ctx.ensureState(invocation);
        const config = await ctx.pressure.awaitConfig();
        const text = (args?.prompt_text ?? args?.prompt ?? "").toString().trim();
        const cwd = state.cwd || process.cwd();
        const sid = state.sessionId || invocation?.sessionId;
        if (!sid || sid === "unknown") {
          return "Cannot trigger handoff: sessionId is unavailable.";
        }
        if (!text && !args?.handoff_token && !state.pendingHandoff?.token) {
          return (
            "Cannot trigger handoff: pass composed handoff markdown as " +
            "`prompt_text` (or `prompt`), or save a baton first with " +
            "`save_handoff_prompt` and then re-run `trigger_handoff`."
          );
        }
        const title = core.normalizeHandoffTitle(args?.title);
        const result = await core.triggerHandoff({
          promptText: text || null,
          sid,
          cwd,
          title,
          handoffToken:
            (args?.handoff_token ?? state.pendingHandoff?.token ?? "").toString().trim() || null,
          mode: config.mode,
        });
        if (result?.stored?.id && result.seed) {
          state.pendingHandoff = {
            seed: result.seed,
            token: result.stored.id,
            storage: result.stored.storage,
            worktree: result.stored.metadata?.worktree || null,
          };
        }
        if (!result?.ok) {
          return (
            "Cannot trigger handoff: " +
            `${result?.error || "the pickup signal flow failed before it could start."}` +
            (result?.seed
              ? `\n\n${result.manualInstructions || "The handoff remains stored."}\n\n` +
                `Final short handoff prompt/seed:\n\n${result.seed}`
              : "")
          );
        }
        const pickup = result.pickup || { via: [] };
        const pickedUp = pickup.pickedUp;
        const pickupLine = pickedUp
          ? `Pickup acknowledged within ${(pickup.waitedMs / 1000).toFixed(1)}s via ${pickup.via.join(", ")}.`
          : pickup.spawnInFlight
            ? `No full pickup yet, but a successor spawn was acknowledged within ${(pickup.waitedMs / 1000).toFixed(1)}s -- an automatic cutover is already under way (real Copilot cold-start just takes longer than that).`
            : `No pickup signal arrived within ${(pickup.waitedMs / 1000).toFixed(1)}s.`;
        const bridgeLine = result.bridge?.attempted
          ? (
              result.bridge.accepted
                ? "agent-bridge accepted a best-effort handoff request ping."
                : `agent-bridge ping did not confirm pickup${result.bridge.error ? ` (${result.bridge.error})` : ""}.`
            )
          : "agent-bridge was not pinged.";
        if (result.automaticCutoverDisabled) {
          return (
            `Handoff stored (automatic cutover disabled) for ${result.stored.storage} ` +
            `baton ${result.stored.id}. The handoff was recorded in the ` +
            "worktree's own ledger (so a manually-consuming successor can " +
            "still be promoted to head), but live-cutover was never armed " +
            "-- neither the `handoff_requested` activity event agent-worktrees' " +
            "resident monitor watches for, nor an agent-bridge ping, were " +
            "sent -- because `.context-handoff/config.yaml`'s `mode` is not " +
            "`auto`. No successor pane will be spawned automatically.\n\n" +
            `${result.manualInstructions
              || "A manually-launched successor already appears to have " +
                "picked this up. Keep the same seed available in case a " +
                "human or tool still needs to resume it manually.\n"}\n\n` +
            "Final short handoff prompt/seed -- you MUST relay it to the " +
            "user VERBATIM, with no paraphrasing, summarizing, or invented " +
            "wording:\n\n" +
            "```text\n" +
            `${result.seed}\n` +
            "```"
          );
        }
        return (
          `Handoff request signaled for ${result.stored.storage} baton ` +
          `${result.stored.id}. ${pickupLine}\n\n` +
          `${bridgeLine}\n\n` +
          (
            result.manualInstructions
              ? `${result.manualInstructions}\n\n`
              : "A control system appears to have picked the request up. Keep the same seed available in case a human or tool needs to resume it manually.\n\n"
          ) +
          (
            pickedUp
              ? ""
              : "Live cutover has been requested. If you don't see a new " +
                "successor session/pane appear within about a minute, " +
                "stop waiting and use the exact handoff seed prompt below " +
                "yourself.\n\n"
          ) +
          "Final short handoff prompt/seed -- you MUST relay it to the " +
          "user VERBATIM, with no paraphrasing, summarizing, or invented " +
          "wording:\n\n" +
          "```text\n" +
          `${result.seed}\n` +
          "```"
        );
      },
    },
    {
      name: "handoff_pressure",
      description:
        "Inspect or quiet THIS session's automatic context-pressure handling " +
        "(soft/hard handoff nudges and the force-tier auto-handoff). Use it ONLY " +
        "when the operator explicitly asks you to pause or relax handoff nudges -- " +
        "never on your own initiative to avoid or postpone a handoff. Allowed " +
        "actions: 'status', 'pause', or 'set' with HIGHER thresholds (soft/hard/" +
        "force as a percent like '65' / '65%', or tokens like '160k' / '160000t'). " +
        "Lowering thresholds, resuming, and clearing are operator-only via the " +
        "/handoff-pressure command. Changes last for this session only and are " +
        "never written to config. Manual handoff tools are unaffected. 'status' " +
        "also reports this session's events.jsonl size as a read-only diagnostic, " +
        "without size-based rollover guidance.",
      skipPermission: true,
      parameters: {
        type: "object",
        properties: {
          action: {
            type: "string",
            enum: ["status", "pause", "set"],
            description: "status (read-only), pause, or set (raise thresholds only).",
          },
          soft: { type: "string", description: "New soft threshold for 'set' (percent or tokens)." },
          hard: { type: "string", description: "New hard threshold for 'set' (percent or tokens)." },
          force: { type: "string", description: "New force threshold for 'set' (percent or tokens)." },
        },
        required: ["action"],
      },
      handler: async (args, invocation) => {
        ctx.ensureState(invocation);
        const thresholds = {};
        try {
          for (const tier of ["soft", "hard", "force"]) {
            if (args?.[tier] != null && String(args[tier]).trim() !== "") {
              Object.assign(thresholds, parseThresholdValue(tier, args[tier]));
            }
          }
        } catch (error) {
          return `Rejected: ${error.message}`;
        }
        const action = String(args?.action ?? "status").toLowerCase();
        const result = await ctx.pressure.applyPressureOverride(
          { action, thresholds },
          ACTOR_AGENT,
        );
        if (!result.ok) return `Rejected: ${result.text}`;
        if (action !== "status") {
          ctx.log(
            `[Context Handoff] The agent changed this session's pressure handling (${action}). ` +
            "Use /handoff-pressure status to review or /handoff-pressure clear to undo.",
            { level: "warning" },
          );
        }
        return result.text;
      },
    },
  ];

  return { tools, collectHandoffData };
}
