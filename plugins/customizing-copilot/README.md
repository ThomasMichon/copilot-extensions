# customizing-copilot

A **payload-only** Copilot CLI plugin that teaches an agent how to customize and
extend the GitHub Copilot CLI. There is no runtime, service, venv, or binstub:
**enable the plugin and restart the session** so its skills are available
on demand.

The skills are standalone authoring guidance. They work in any repo that enables
the plugin; they do **not** require that repo to be registered as an agent
harness. Some skills teach harness/plugin patterns, but the install itself is
just plugin enablement.

## Start with the decision

| Reader | First stop |
|---|---|
| Using Copilot | `copilot help` for this build, `/env` for loaded components, [plugin activation](skills/installing-plugins/SKILL.md) for scope and verification. |
| Packaging a capability | [Choose the manifest format](references/plugin-formats.md) before choosing directories. |
| Writing guidance | [Choose what to expose](skills/authoring-skills/SKILL.md). Describe reach and real constraints; let the agent choose the approach. |
| Reviewing a change | [Check discovery and behavior](skills/reviewing-customizations/SKILL.md). A shorter prompt that loses access or safety is a regression. |

## What it does (and how to use it)

Ask for the customization task in natural language (or explicitly mention a
skill name) and Copilot loads the matching skill:

| Skill | Use it when... | Covers |
|-------|----------------|--------|
| [authoring-skills](skills/authoring-skills/SKILL.md) | creating or auditing `SKILL.md`, hooks, or custom instructions | Skill locations and frontmatter, folder conventions, validation checklist, hooks, custom-instruction surfaces, and portable plugin runtime context |
| [defining-subagents](skills/defining-subagents/SKILL.md) | creating, defining, or reviewing a custom agent / `.agent.md` | Agent frontmatter, bounded direct-execution contracts, Task-capable anti-self-delegation, per-agent MCP ownership, shared-tool exceptions, equivalent materialized CLI fallback, and MCP-readiness guards |
| [registering-mcp-servers](runbooks/registering-mcp-servers/RUNBOOK.md) | adding or debugging MCP servers | Per-agent / project / global registration, config formats, env-var substitution, relocatable plugin servers, CLI commands, and server authoring |
| [installing-plugins](skills/installing-plugins/SKILL.md) | enabling plugins or adding a marketplace | Installed inventory vs. user/repository activation, dry-run-first activation inspection/removal, repo-scoped `.github/copilot/settings.json`, global installs, `.ai` directory marketplaces, payload-vs-runtime, and launch-time reconciliation |
| [building-harnesses](runbooks/building-harnesses/RUNBOOK.md) | building or auditing an agent control harness | Entry point to the [Control-Harness Runbook](../../docs/harness-runbook.md): plugin set, repo adoption, `AGENTS.md`, delegation, validation, efforts, and visions |
| [setting-up-release-pipeline](runbooks/setting-up-release-pipeline/RUNBOOK.md) | building or auditing a marketplace/harness repo's own dev/main promotion pipeline | Entry point to the [dev/main promotion pipeline pattern](../../docs/patterns/dev-main-promotion-pipeline.md): branch roles, ruleset config, the changefile/version-bump/vendoring system, and a generic `CONTRIBUTING.md` template |
| [reviewing-customizations](skills/reviewing-customizations/SKILL.md) | reviewing a repo's customization surfaces | Mechanical scan + design critique over skills, project/`.ai` agents, origin/version-aware advisory checks for enabled external plugin agents, instructions, hooks, and MCP configs |
| [capturing-client-requests](skills/capturing-client-requests/SKILL.md) | inspecting the raw prompt and tools the client actually sends | Current-model, one-shot loopback capture plus default local instruction/metadata/tool interpretation and byte accounting; no shared inference logging or forwarding |
| [authoring-harness-plugins](runbooks/authoring-harness-plugins/RUNBOOK.md) | packaging a repo's operator guidance for other control repos | The payload-only `<repo>-harness` pattern: contribute/diagnose skills, README bar, marketplace wiring, and adoption |
| [diagnosing-copilot-cli-startup](runbooks/diagnosing-copilot-cli-startup/RUNBOOK.md) | an interactive CLI is stuck on `Loading` or `Resuming` | Mux capture, process/session correlation, persisted events and logs, startup-boundary classification, bridge differential diagnosis, and operator-authorized reproduction |
| [hoisting-plugin-agents](runbooks/hoisting-plugin-agents/RUNBOOK.md) | a delegated/background sub-agent or nested `copilot` process can't reach a marketplace-enabled plugin agent | Hoisting enabled directory-marketplace plugin agents into a repo-local `.github/agents/` fallback; generating, verifying, and retiring the hoisted copies |
| [componentizing-modules](runbooks/componentizing-modules/RUNBOOK.md) | a source or test file is oversized or growing toward its cap | Finding decomposition seams (CLI/route registration tables, policy vs. evaluator, vendored-copy canonicals), safely extracting, `--refresh-baseline`, splitting test modules by behavioral contract with `@pytest.mark.contract`, and prioritizing via `tools/rank-module-size.py` |
| [orchestrating-componentization-campaigns](runbooks/orchestrating-componentization-campaigns/RUNBOOK.md) | coordinating a multi-file componentization campaign across background agents | Per-file worktree + background-agent dispatch, incremental multi-PR slicing within one file, unblocking a stalled agent, diagnosing/detouring around shared repo-wide CI blockers, and long-running-agent monitoring (direct polling vs. scheduled check-ins) |
| [evaluating-guidance-changes](skills/evaluating-guidance-changes/SKILL.md) | proving a change to instructions, `AGENTS.md`, a skill, or an agent definition doesn't make the agent worse | Controlled A/B method: fixed sandboxed scenarios with observable gating checks (incl. stop-correctly controls), baseline vs. candidate under identical settings, outcome-based comparison with repetitions and variance, cost limits, unattended-run safety, and recorded provenance |

Use Copilot's own documentation for host behavior. Suite conventions may
be stricter; compatibility with another client is not a requirement to
adopt its layout or semantics.

## Choosing a surface: declarative first

Copilot CLI exposes two kinds of customization:

- **Declarative surfaces** (what these skills cover) -- skills, custom
  instructions, **hooks** (`.github/hooks/*.json`), sub-agents, MCP servers, and
  plugins. All are config/Markdown loaded by the runtime; nothing to compile, no
  process to babysit.
- **The imperative Extensions API** -- a JavaScript `extension.mjs` that calls
  `joinSession(...)` to register tools/commands, subscribe to `session.on(...)`
  events, and drive the session via `session.send(...)`.

**Prefer the declarative surfaces** when they express the goal. The Extensions
API remains available, including callback hooks subject to native trust and
managed policy. Current hosts resolve `@microsoft/copilot-sdk/extension` and
register callbacks under `hooks.handlers`; preceding hosts resolve
`@github/copilot-sdk/extension` and use flat `hooks`. A namespace-only change
does not migrate the registration shape. Read the selected host's bundled SDK
declarations rather than inferring callback removal from an older warning.
The **declarative hook system also covers many callback use cases** --
including injecting `additionalContext` into the model from `postToolUse` /
`notification` / `sessionStart` (see the `authoring-skills` hooks section). A
hook can read a small **state file** (maintained by a lightweight background
process if needed) and emit `{"additionalContext": "..."}`, which is the
declarative alternative to extension `onPostToolUse` injection. Reach
for an extension only when no declarative surface can express the goal (e.g. a
genuinely interactive slash command with live UI), and keep the imperative part
minimal.

**The one gap declarative surfaces can't close: originating a turn.** Hooks are
**reactive** -- they ride activity the session is already producing, and can
*decorate*, *gate*, or *continue* it, but they cannot *start* a turn. The
closest is `agentStop` with `decision: "block"`, which forces a follow-up turn
using `reason` as the prompt (verified) -- but only at the moment the agent
finishes a turn, so it's a continuation loop, **not a scheduler**: once the
agent goes idle it never fires again. There is **no hook that fires on a clock
or from an external/async event to wake an idle session** (the `notification`
hook is fire-and-forget, carries no turn-forcing output, and does not even fire
in non-interactive mode). Asynchronous "push a new turn into a live/idle
session" -- callbacks, peer-to-peer messaging, scheduled wake-ups -- still
requires **`session.send()`** (an extension) or the runtime's own
agent-initiated scheduled prompts. That gap is the strongest reason the
Extensions API is not yet fully replaceable.

## What this plugin provides — and what it doesn't

Provides:

- An opt-in [SDK context spike and owned hosts](docs/skill-selection-spike.md) using
  synthetic fixtures in an owned isolated runtime, with native descriptor/model
  preflight, request-size comparisons and lifecycle evidence, plus import-inert
  specialist, declared-source reading and catalog-bound decision contracts.
  An opt-in callable factory binds those contracts to the requesting session's
  catalog, bounded context and live source policy; its host supplies the
  qualified owned runner and explicit profile.
  Separate selector/evaluator hosts require explicit invocation and profiles;
  they do not
  register a selector, qualify a model or change main-agent preferences.
- An opt-in [raw client-request capture](skills/capturing-client-requests/references/usage.md)
  script and offline interpreter for debugging a selected harness with a
  temporary local fake provider. Current model settings and a 300-second
  timeout preserve large-harness behavior; raw data and interpretation stay
  local. The tool does not log an existing/shared service or invent provenance.
- Authoring and diagnostic skills, the bundled `reviewing-customizations`
  scanner and the cross-platform
  `installing-plugins/scripts/plugin-activation.py` state helper.
  Inspection distinguishes base and repository-local plugin declarations
  from installed inventory; it does not attest live foreground activation.
- Source-aware agent validation: editable project, `.ai`, and suite agents are
  enforced locally; enabled external plugin agents produce actionable advisory
  findings without editing installed payloads, while editable suite source
  supersedes duplicate installed copies.
- MCP plugin recovery validation: plugin-packaged MCP agents must ship a
  discoverable troubleshooting skill and document dependencies/prerequisites in
  the plugin README; external plugin gaps remain advisory.
- A shared runtime-context reference for relocatable hook, MCP, extension, and
  LSP entry points.
- Guidance for both loose repo customizations and plugin-packaged
  customizations, including the in-repo `.ai` local marketplace pattern.
- References to authoritative GitHub Copilot CLI docs and this repo's
  prescriptive pattern docs where the skill depends on them.

Does **not** provide:

- A runtime installer, daemon, binstub, MCP server, or session extension.
- Automatic edits to your repo. The skills tell the agent what to change; the
  agent still edits the target files in the current task.
- Harness registration by itself. `building-harnesses` teaches that workflow,
  but enabling this plugin does not adopt a repo or install runtime plugins.

## Install / enable

No runtime — the skills load from the marketplace payload when enabled.

```bash
copilot plugin marketplace add ThomasMichon/copilot-extensions
copilot plugin install customizing-copilot@copilot-extensions
```

Or enable it per-repo in that repo's `.github/copilot/settings.json`:

```json
{ "enabledPlugins": { "customizing-copilot@copilot-extensions": true } }
```

For a repo-scoped enablement that has not already registered the marketplace,
also declare it in `extraKnownMarketplaces`:

```json
{
  "extraKnownMarketplaces": {
    "copilot-extensions": {
      "source": { "source": "github", "repo": "ThomasMichon/copilot-extensions" }
    }
  },
  "enabledPlugins": {
    "customizing-copilot@copilot-extensions": true
  }
}
```

Restart the active Copilot session after changing plugin enablement; plugin
payloads are scanned at session start.

## License

[MIT](../../LICENSE)
