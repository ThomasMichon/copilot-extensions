# Hooks

Return to [authoring skills](../SKILL.md#hooks). Check `copilot help hooks`
for the installed event contract. This guide covers the suite's legacy
Copilot packaging. For Agent Plugins use the
[namespaced layout](../../../references/plugin-formats.md).

Shell commands that run at agent lifecycle points. The `preToolUse` hook can
**block** tool execution -- the primary mechanism for guardrails and policy
enforcement. Config lives in policy, user-level `~/.copilot/hooks/*.json` (or
`%USERPROFILE%\.copilot\hooks\*.json` on Windows), repository/project
`.github/hooks/*.json`, inline `hooks` blocks in Copilot settings, and
plugin-declared `hooks.json`. Cloud agent reads only `.github/hooks/*.json` from
the cloned repository.

Before authoring or changing a hook, read
[the circumstantial hook contract](circumstantial-hooks.md): purpose,
fact exposure/freshness, event-time trigger, contextual delivery, acknowledgement,
error/retry semantics and whole-path deadline/cleanup budgets. Injection hooks
are circumstance-based skills, not startup-only reminders. Existing required
guards and host-specific output composition remain independent obligations.

### Config format

```json
{
  "version": 1,
  "hooks": {
    "preToolUse": [
      {
        "type": "command",
        "bash": "./scripts/check.sh",
        "powershell": "./scripts/check.ps1",
        "cwd": ".",
        "env": { "LOG_LEVEL": "INFO" },
        "timeoutSec": 15
      }
    ]
  }
}
```

### Events

Configure events in **camelCase** (native, fields camelCase) or **PascalCase**
(VS Code / Claude-compatible, fields snake_case). Command hooks are the default;
**`http`** hooks POST the payload to a URL, and **`prompt`** hooks (`sessionStart`
only, and **new interactive sessions only** -- not resume, not `-p`) auto-submit
text or a slash command.

| Event | Fires when | Output |
|-------|-----------|--------|
| `sessionStart` | New or resumed session begins | Can inject **`additionalContext`** |
| `sessionEnd` | Session completes or terminates | Ignored |
| `userPromptSubmitted` | User submits a prompt | Command/HTTP output ignored; SDK programmatic hooks can rewrite |
| `userPromptTransformed` | Prompt is transformed into model-facing content | Can rewrite `modifiedTransformedPrompt` |
| `preToolUse` | Before any tool invocation | **Allow/deny/modify** -- `{"permissionDecision":"deny","permissionDecisionReason":"..."}` or `modifiedArgs` |
| `postToolUse` | After a tool completes successfully | **Inject `additionalContext`** (appended to the result, same turn) or `modifiedResult` |
| `postToolUseFailure` | After a tool fails | Recovery guidance via **`additionalContext`** |
| `notification` | Async CLI notification (`shell_completed`, `agent_completed`, `agent_idle`, `permission_prompt`, ...) | Can inject **`additionalContext`**; fire-and-forget, never blocks |
| `permissionRequest` | Before the permission service runs | `{"behavior":"allow"|"deny"}` (CLI only; great for `-p`/CI) |
| `preCompact` | Before context compaction (manual/auto) | Ignored |
| `agentStop` | Main agent finishes a turn | **Block** -- `{"decision":"block","reason":"..."}` forces another turn |
| `subagentStart` | A sub-agent is spawned | `additionalContext` prepended to its prompt |
| `subagentStop` | Sub-agent completes | **Block** (force another turn) |
| `errorOccurred` | Error during agent execution | Ignored |

> **`additionalContext` is the declarative way to talk to the model.** Several
> events (`postToolUse`, `notification`, `sessionStart`, `postToolUseFailure`)
> let a hook write `{"additionalContext": "..."}` to stdout and the string is
> surfaced to the model where the host supports it. Check the selected
> SDK's callback contract separately. A command hook can read a small
> **state file** (e.g. a sidecar maintained by a background process) and inject
> a nudge when some condition holds -- no `extension.mjs` required. Multiple
> `postToolUse` hooks' `additionalContext` values are joined with a double
> newline and capped at 10 KB. `sessionStart` has no documented 10 KB cap; the
> command-hook output envelope is bounded at 10 MiB, but startup context should
> still use an intentional, much smaller budget. Output composition is
> event/field-specific: all matching hooks running does not imply that duplicate
> output fields survive. See
> [`references/hook-output-composition.md`](hook-output-composition.md)
> for the ordering contract and the open `sessionStart`/`subagentStart`
> `additionalContext` work.

> **Hooks are reactive -- they can't originate or schedule a turn.** Every hook
> fires in response to activity the session is already producing. The only hook
> that injects a *follow-up prompt* is `agentStop` with
> `{"decision":"block","reason":"..."}` (the `reason` becomes a new user turn,
> verified) -- but it fires only at a turn boundary, so it's a continuation
> loop, **not a scheduler**, and never fires once the agent is idle. No hook
> fires on a clock or from an external/async event; `notification` is
> fire-and-forget, has no turn-forcing output, and does not fire in
> non-interactive mode. Waking an idle session asynchronously (callbacks, peer
> messaging, scheduled prompts) still needs `session.send()` (an extension) or
> the runtime's own scheduled prompts -- not a hook.

### Plugin-contributed hooks

A legacy plugin ships hooks in a **`hooks.json`** (or `hooks/hooks.json`) at the root of
its install dir, same `{ "version": 1, "hooks": { ... } }` format as a repo's
`.github/hooks/*.json`. The runtime collects matching hooks by supported source
tier -- **policy -> user -> repository/project -> plugins** -- and every
matching entry runs. Entries within one event array retain authored order.
Relative order among plugins is not alphabetical and is not an author-facing
priority contract. `enabledPlugins` is an enablement/precedence map, not a hook
queue; its JSON key order must never arrange a winner. Full ordering and output
composition guidance is in
[`references/hook-output-composition.md`](hook-output-composition.md).
Two further consequences shape how a plugin author writes hooks:

- **A plugin hook fires for every session the plugin loads into** -- there is no
  per-repo `matcher` on `sessionStart`. A repo-scoped plugin's hooks fire only in
  its repo, but a **globally**-installed plugin's `sessionStart` hook fires in
  *every* repo. So the hook **script must self-gate**: read the payload's `cwd`
  (and `source`) from stdin and decide whether -- and what -- to emit. This
  cwd-gating is what lets one plugin **target its emission at the calling repo**
  (the whole premise of using a hook to replace a per-project instructions dir).
- **Resolve the plugin's own files from the plugin root, not the session
  repository.** Copilot CLI supplies `COPILOT_PLUGIN_ROOT`, `PLUGIN_ROOT`, and
  `CLAUDE_PLUGIN_ROOT` to plugin command hooks, and an absent/empty hook `cwd`
  defaults to that plugin payload root. Prefer `COPILOT_PLUGIN_ROOT`, keep the
  aliases for compatibility, and build the script's absolute path from that
  root. This works for installed marketplace payloads and in-repo
  directory-source plugins without hardcoding
  `~/.copilot/installed-plugins/...`.
  The hook's **process CWD is therefore not the session target**: read `cwd` and
  `sessionId` from the JSON payload on stdin, and use `COPILOT_PROJECT_DIR` when
  the repository root is needed. Guard the resolved script with `Test-Path` /
  `[ -f ]` and classify a missing root or script under the hook's explicit
  error contract. If an absent, uninstalled or broken backing suite prevents
  evaluation, default to fail open and preserve inspection/recovery. A required
  installation exception must positively match its documented protected action
  from trusted inputs without the missing helper; absence alone is not proof.
  Preserve confirmed policy outcomes without inventing successful evaluation.
  Stderr alone does not establish agent-readable remediation. Use the existing
  runtime owner's supported selection and recovery behavior for sidecars.
  Reuse canonical input-bound facts; move optional costly discovery through an
  existing owner outside the hot path, never an ad hoc background process.
- **ACP is trust-gated.** Repo-scoped plugin hooks need a persisted-trusted cwd;
  user-scoped hooks do not. Repository `.github/hooks` do not load over ACP; use the runtime-context reference below and keep the static fail-safe.

The complete path/CWD/session-ID contract for hooks, stdio MCP servers,
JavaScript extensions, and plugin LSP servers is
[`references/plugin-runtime-context.md`](../../../references/plugin-runtime-context.md).
Use that matrix whenever a plugin script needs both its payload location and the
repository Copilot is targeting.

### sessionStart dynamic guidance

This section covers ambient session context, not a replacement for circumstantial
event-time detection and intervention. Precompute only facts stable under their
input/invalidation contract; current authority and each occurrence are evaluated
when the event happens.

First try a short static rule pointing to an owner CLI read at the moment
of need. Only persist a computed fact if a launch-specific dependency
requires it. Never use a session writer for static instructions or put
live session facts into a checked-in repository instruction.

#### Start-hook composition rule

Do not make a plugin last by name, `enabledPlugins` key position, marketplace
order, or observed inventory. Plugin authors cannot safely rely on running last,
and harness owners must not use ambient plugin order as arbitration. The current
supported runtime floor does not reliably preserve every plugin-owned
`sessionStart` `additionalContext` value, so do not assemble critical ambient
guidance through several direct output hooks.

Use a static plugin-rule pointer (`rules/<topic>.mdc`, `alwaysApply: true`) plus
an output-free `sessionStart` writer for dynamic guidance. Do not copy the
pointer or any other static guidance into consumer repositories. The writer
validates `sessionId`, writes beneath
that exact session's `instructions/<plugin>/` directory, and emits only `{}`.
Declare the hook as `sideEffects: restart-safe-idempotent`, `context: none` so
the customization scanner can prove that a stack of independent writers and
other side effects has no competing model output.

A single direct non-empty `sessionStart` output remains composition-safe. More
than one possible non-empty output fails the scanner unless the supported host
version floor has proven native merge semantics for that event and field. When
that proof exists, direct plugin-owned output becomes the preferred fully
dynamic path; remove the static compatibility pointer only through an explicit
migration. Do not introduce a custom cross-plugin authority, rendezvous,
resolver, wrapper, cache, or spill engine in the meantime. The current and
future contracts are documented in
[`references/hook-output-composition.md`](hook-output-composition.md).

For an output-free plugin hook, publish a complete `session-context.json`
declaration from `plugin.json`:

```json
{
  "schema": "copilot-extensions.session-context-contributors",
  "version": 1,
  "complete": true,
  "contributors": [],
  "sessionStart": {
    "sideEffects": "restart-safe-idempotent",
    "context": "none"
  }
}
```

The historical schema name is retained for compatibility, but an empty
`contributors` list plus `context: none` is now the useful contract: it proves
the hook cannot participate in an output collision. Keep real bootstrap,
registration, and exact-session file writes direct, bounded, idempotent, and
restart-safe.

Hook payload/writer shape:

```json
{"sessionId":"<runtime-provided value>","cwd":"/path/to/repository","source":"<runtime-provided value>"}
```

```text
read one JSON payload from stdin using the platform standard library
validate sessionId against the runtime session-identifier shape; if invalid, emit {} and stop
extract cwd and source without assuming a source vocabulary
resolve cwd and applicable repository markers/config to canonical paths
if cwd/config proves applicability and source is not explicitly excluded:
    render "[owner: example-plugin@1.2.3]\n<concise kernel>"
else:
    render nothing
atomically write the rendered content (or an explicit "unavailable" status) beneath
    that exact session's instructions/<plugin>/session-guidance.instructions.md
emit {} unconditionally
```

Reference output (always, regardless of what the writer rendered to the file):

```json
{}
```

Discipline (context is a **shared, intentionally budgeted** resource):

- **Inline only what every turn needs**; for the rest, inject a short pointer -- a
  one-line summary plus a **backtick faux-link** to a file the agent reads on
  demand (`` `~/.my-tool/notes.md` ``) -- rather than pasting the whole document.
- **Separate launch evidence from explanation.** Keep only necessary computed
  bindings in the exact-session file. Put a short discovery cue in the
  plugin rule, field definitions in reference and procedures in the skill.
  A successful file write does not establish model admission.
- **Mark ownership.** Begin every injected kernel with a stable owner marker:
  the plugin name, preferably plus its version. Budget reports and diagnostics
  need to attribute the emitted bytes.
- **Self-gate hard on applicability.** Render nothing (an explicit "unavailable"
  status, not a partial nudge) when resolved cwd/config does not prove the
  policy applies. Prefer a capability or repository marker; use configured
  target-root lists only as a fallback. Never use substring matching or
  repository-name inference.
- **Allow source by default.** Source is an opaque runtime value. Exclude only
  explicitly documented incompatible sources; do not invent an allowlist. An
  exact-session writer file applies on resume, so preserve resume behavior.
- **Treat configuration as data with bounded delegation.** Apply documented
  repository-over-operator-over-default precedence only for an explicit
  plugin-declared allowlist of repo-delegable keys. Reject unknown keys and
  unauthorized repository overrides. Safety, publication, attribution, and
  sanitization policy remains operator/plugin-owned and non-overridable. Never
  source, import, or execute configuration.
- **Fail open.** Missing optional config or writer errors leave the writer
  emitting `{}` and may log to stderr; they do not block startup. Retain a
  minimal static fail-safe for critical rules on launch paths that do not load
  plugin hooks.
- **No static projection.** Do not copy plugin policy into a consuming
  checkout. Preserve owned launcher and recovery contracts when retiring
  redundant guidance; verify readers before removing their input.

This section is the portable normative summary for installed skills. The suite
design rationale remains in the copilot-extensions repository's
`docs/patterns/session-scoped-dynamic-guidance.md`.

### Script I/O

- **Input:** read all of stdin as JSON (`jq` in bash, `ConvertFrom-Json` in
  PowerShell). Tool hooks also receive `toolName` / `toolArgs`; post-tool hooks
  include `toolResult`.
- **Output:** a single JSON object on stdout. Decision/injection events read it
  -- `preToolUse` (`permissionDecision`/`modifiedArgs`), `postToolUse` /
  `postToolUseFailure` / `notification` / `sessionStart` / `subagentStart`
  (`additionalContext`),
  `permissionRequest` (`behavior`), `agentStop` (`decision`). Emit **exactly
  one** final JSON object (progress lines `{"type":"progress",...}` are stripped
  first; two decision objects concatenate into invalid JSON and are ignored).
  Other events ignore stdout.
- **Stderr:** diagnostic logging, not guaranteed agent-readable remediation.
  Use a verified event/host response field for actionable failures. **Exit code:**
  0 = process success, not proof of guidance delivery or policy satisfaction.
- **Performance:** declare an explicit positive finite native `timeoutSec` and
  budget inner work below the host deadline with response and owned-descendant
  cleanup reserve. Bound total first-attempt/retry cost; do not use a watchdog
  as the latency target or spawn detached work to evade it. Follow the portable
  [hook contract](circumstantial-hooks.md).
