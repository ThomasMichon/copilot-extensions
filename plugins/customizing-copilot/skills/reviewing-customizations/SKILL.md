---
name: reviewing-customizations
description: >
  Audit Copilot skills, agents, instructions, hooks and MCP configuration
  with a mechanical scan and independent design critique.
  Trigger phrases include:
  - 'review my skills'
  - 'review my customizations'
  - 'rubber-duck my agents'
  - 'rubber-duck my skills'
  - 'critique my skills'
  - 'validate my harness'
  - 'audit my customizations'
  - 'check my AGENTS.md'
  - 'review my hooks'
  - 'review my sub-agents'
  - 'migrate session guidance'
  - 'remove context injection'
  - 'conform all plugins'
  - 'conform plugin guidance'
---

# Reviewing Customizations

A repeatable review pass over the things that make a harness *behave* — its
skills, sub-agents, instruction files, hooks, and MCP configs. Run it whenever
you author or change these, and as the review step (Phase 8) of the
**`building-harnesses`** runbook. Unlike a one-off code review, this is scoped to
Copilot CLI customization surfaces and checks them against the authoring skills
this plugin ships.

## What to review

Gather the harness's customization surfaces:

- **Skills** — every `SKILL.md` under `.github/skills/` (and any plugin skills
  the harness authors).
- **Sub-agents** — every `.agent.md` under `.github/agents/` and
  `.claude/agents/`, explicitly declared repository-owned agent roots, plus
  agents shipped by the plugins enabled for this repo.
- **Instructions** — root `AGENTS.md` and any nested `AGENTS.md` / custom
  instruction files.
- **Hooks** — `.github/hooks/*.json` (or `hooks.json`).
- **MCP configs** — per-agent `mcp-servers`, project `.mcp.json` /
  `.github/mcp.json`, user `~/.copilot/mcp-config.json` if it is relevant to
  the loaded session, plugin `mcpServers`, and any `agent-mcp` bridge configs.

## Method: mechanical scan, then design critique

Run the fast **mechanical scan** first to clear the machine-checkable violations,
then the **design critique** for the judgment calls the scan can't make, and a
**conformance cross-check** against the authoring skills.

### 0. Mechanical scan (repeatable)

Before any hand review, run the bundled scanner over the repo root — it catches
the checkable violations consistently so the human/sub-agent pass can focus on
design:

```bash
python3 <skill-dir>/scripts/scan-customizations.py <repo-root> [--json] [--strict]
```

Repositories that own agent definitions outside the standard directories name
each directory explicitly:

```bash
python3 <skill-dir>/scripts/scan-customizations.py <repo-root> \
  --owned-agent-root services/example/agents
```

`--owned-agent-root` is repeatable, repository-relative, non-recursive, and
limited to immediate `*.agent.md` children. Those agents receive the same
blocking ownership checks as `.github/agents`; absolute paths, traversal,
missing directories, and symlink escapes are rejected. The same roots join
`--context-budget` metadata accounting.

It reports (BLOCKING vs WARNING) on: **skill frontmatter** (`name` +
`description`), **name/folder match**, **trigger collisions** across skills,
**anti-recursion** (a Task-capable agent without an agent-specific
anti-self-delegation line), **agent manifest declaration** (a plugin shipping
`agents/*.agent.md` whose manifest does not declare a truthy top-level
`agents` field -- explicit is more robust than the runtime's implicit
`plugin_root/agents` default), **MCP readiness** (an MCP-owning agent without a
`## MCP Readiness` section), **agent-mcp fallback** (an agent-mcp-backed agent
without an equivalent materialized CLI fallback), **MCP plugin recovery** (a
plugin-packaged MCP agent without a discoverable troubleshooting skill, or
without an explicit dependency/prerequisite section in the plugin README),
**inline secrets** in config files, **raw IPs** in ssh/scp/rsync commands, and,
with `--from-settings`,
**session-start context composition**, including ambiguous stacks with more than
one possible non-empty output.
`--strict` exits non-zero on any BLOCKING finding, so it drops into a hook or CI
gate. It is a **heuristic aid, not a proof** — it deliberately under-flags rather
than cry wolf; feed its findings into the design critique, don't treat a clean
scan as a full review.

The scan also checks native command-hook `timeoutSec` declarations without
executing hooks. Explicit values must be finite positive numbers, excluding
booleans: invalid owned declarations are BLOCKING in offline review, external
findings stay WARNING with source/version attribution. Missing timeouts warn
and preserve legacy host defaults; no universal ceiling or runtime allow/deny
change is imposed. Unreadable hook documents warn that review is incomplete.
Compatibility matcher groups and their `timeout` fields are outside this native
check. Actual deadline margin, cleanup and semantic correctness still require review.

### Static plugin policy: plugin rules only

First identify the [manifest format](../../references/plugin-formats.md).
The suite's structural checks target its existing legacy layout. Inspect
namespaced components with the intended Copilot build. Do not add legacy
fields to a portable manifest to satisfy an incomplete scanner.

Static, plugin-owned policy ships as always-applied plugin rules
(`rules/<topic>.mdc` with `alwaysApply: true`), loaded natively with the
plugin. There is no static instruction projection: a plugin does not declare
templates to copy into consumer checkouts, and a consumer does not keep
checked-in selector, fallback or lock copies of plugin guidance. Prefer a
small read-only owner CLI for current facts. Indispensable launch records
use the exact-session writers described in
`docs/patterns/session-scoped-dynamic-guidance.md`.

When reviewing a consumer repository, report any checked-in file that still
copies a plugin's guidance (for example, a `.github/instructions/<plugin>/`
copy left by an older release) as a retired projection for an ordinary
repository change to remove. Under `.github/copilot/`, a repository keeps only
files the Copilot host itself reads, such as `settings.json`.

### Troubleshooting-category coverage registry

A plugin may additionally ship a `troubleshooting-index.json` at its payload
root, declaring the "what do I do when X happens" failure-mode categories it
claims to own an ambient answer for (e.g. `agent-worktrees` claiming
`claims-ledger`, `resource-obligations`):

```json
{
  "schema": "copilot-extensions.troubleshooting-index",
  "version": 1,
  "categories": [
    {
      "id": "claims-ledger",
      "summary": "Inspect or release an outbound claim on another worktree.",
      "pointer": "`claims` command / `tracing-claimant-graphs` skill",
      "markers": ["claims-ledger", "tracing-claimant-graphs"]
    }
  ]
}
```

This registry is opt-in and targets exactly the gap the
`efforts/2026/10/02 ambient-guidance-navigability` audit found: skills are
pull-only, so a category with no ambient pointer is undiscoverable to an
agent that doesn't already know the skill exists. The suite's guard test
(`plugins/customizing-copilot/tests/test_troubleshooting_index.py`, backed by
`scripts/troubleshooting_index.py`) fails closed the moment a plugin declares
a category with no matching `markers` string present in any of that plugin's
own always-applied plugin rules -- a category claimed but not actually indexed
anywhere ambient. See
[`docs/patterns/agents-md-vs-instructions-split.md`](../../../../docs/patterns/agents-md-vs-instructions-split.md)'s
fourth audit question for when a category belongs in this registry.

### Session guidance conformance

For a complete migration rather than a point-in-time scan, follow
[`references/session-guidance-conformance.md`](references/session-guidance-conformance.md).
It has two modes:

- **adopting repository** -- update payloads, disable the retired authority at
  repository precedence, remove its config, remove retired checked-in
  projections, scan the settings-derived roster, and run blind launch probes;
- **plugin suite** -- classify every marketplace plugin, prefer on-demand
  reads, preserve indispensable launch records and operational hooks,
  remove retired machinery, and enforce the complete roster mechanically.

The runbook also owns the later native-host transition gate. It never treats a
custom cross-plugin aggregator as a migration option.

Add `--context-budget` for a reproducible, counts-only inventory:

```bash
python3 <skill-dir>/scripts/scan-customizations.py <repo-root> \
  --from-settings --context-budget \
  --owned-agent-root services/example/agents
```

It counts Unicode characters, UTF-8 bytes, words, and estimated tokens using the
fixed heuristic `ceil(Unicode characters / 4)`. It separates always-loaded repo
instructions, nested/conditional `AGENTS.md`, standard personal Copilot
instructions, `COPILOT_CUSTOM_INSTRUCTIONS_DIRS` payloads, the bodies of enabled
plugins' always-applied rules (`rules/*.mdc` with `alwaysApply: true`), enabled
skill/agent frontmatter metadata upper bounds, `additionalContext`-capable
command-hook registrations, prompt-hook registrations, and other hook
registrations. Dynamic payload size remains unknown by default; prompt-hook
payloads are reported separately and are not counted as `additionalContext`.
JSON output includes a stable `context_budget` object. These counts never assert
model admission; selective reads and native/runtime admission remain unknown.

Add `--capture-dynamic` to also measure the real session-scoped
`instructions/**/*.instructions.md` files each plugin's `sessionStart` command
hook writes (see `docs/patterns/session-scoped-dynamic-guidance.md`), turning
the "unknown" additionalContext row into real byte/token counts:

```bash
python3 <skill-dir>/scripts/scan-customizations.py <repo-root> \
  --from-settings --context-budget --capture-dynamic
```

This runs only **plugin-owned** `sessionStart` command hooks (never
repository- or user-level hook files), once each, with a synthetic session
payload and a disposable sandbox `HOME`/`USERPROFILE` -- every facility
session-guidance writer resolves its session-state root via `Path.home()`,
so the override fully redirects the write; the real
`~/.copilot/session-state` tree is never touched, and the sandbox is removed
afterward. A hook that fails or times out is named in a per-plugin `errors`
list rather than silently reported as zero. Because it executes already-
installed, already-trusted plugin code (the same hooks a normal session runs
on every launch), this is a materially different -- and lower-risk --
operation than running arbitrary untrusted marketplace hooks; it is still
opt-in given it executes code at all.

The report prints paths and counts only. It never dumps instruction contents or
hook commands, and it **never executes hooks merely to measure them unless
`--capture-dynamic` is given**. The token
estimate is a comparison heuristic, not a tokenizer result; metadata is an upper
bound, and dynamic context remains unknown until runtime. The budget excludes
runtime MCP tool schemas unless an authoritative runtime measurement is
available. MCP configuration bytes are not rendered tool-schema cost and must
not be reported as though they were.

**Scan the plugin set actually LOADED for the repo — `--from-settings`.** Trigger
collisions are computed from both the structured `Trigger phrases include:` list
**and** inline prose (`Use when asked to "…"`) — a skill hides no triggers by
choosing prose. But the bigger blind spot is *which skills are even in scope*: a
harness that *consumes* plugins can mis-route when a **local** skill collides
with a **plugin** skill, and (for a repo that packages its own skills as in-repo
`.ai` plugins) the repo's *own* owned skills live outside `.github/skills`.
`--from-settings` resolves the repo's `.github/copilot/settings.json` (+ user
settings) `enabledPlugins` / `extraKnownMarketplaces` into the concrete loaded
set and brings each into scope:

```bash
# review against exactly what this repo loads (in-repo .ai plugins fully
# checked; external marketplace plugin agents advisory + source-classified):
python3 <skill-dir>/scripts/scan-customizations.py <repo-root> --from-settings
```

> **`agent-worktrees-repo` marketplace sources.** If any `extraKnownMarketplaces`
> entry declares `{"source": "agent-worktrees-repo", "repo": "<name>"}`,
> `scan-customizations.py --from-settings` resolves `agent-worktrees` from `PATH`
> automatically (pass `--agent-worktrees-path <resolved-executable-path>` only
> when overriding with an explicit executable path).

- An **in-repo `directory` marketplace** plugin (e.g. `./.ai`) is *owned* — it
  gets the full frontmatter / name-folder / trigger checks, closing the gap
  where a repo's own `.ai` skills were invisible to the scan.
- An **external marketplace** plugin is *advisory*: its skills join the
  collision map (so a `LOCAL ↔ PLUGIN` clash is visible), and its Task-capable
  agents receive anti-self-delegation / MCP-readiness / agent-mcp-fallback
  checks. Plugins that package MCP-owning agents are also checked for one
  discoverable MCP troubleshooting skill and a README dependency/prerequisite
  section. Findings are warnings tagged with plugin origin, installed version,
  source, and the upstream contribution path because the consumer cannot edit
  the installed payload.
- When an editable `plugins/*` suite skill or agent matches an installed copy
  by plugin and item name, the editable source wins. The scanner does not
  report stale installed copies as external collisions or agent advisories.
- A Task-disabled agent whose explicit `tools` list omits `agent` / Task is
  exempt from the anti-self-delegation check. A coordinator agent is not exempt:
  it may delegate other types when authorized, but it must still forbid another
  copy of itself.

The same loaded-set pass inventories each active command `sessionStart` plugin
without executing hooks. It reports plugin identities and these roles only:

- **complete declared output-capable** — a complete declaration says the hook
  may emit context;
- **proven output-free** — a complete `context: none` declaration backed by
  verified empty-output behavior, or a suite-standard exact-session
  writer/bootstrap/registration shape proves the hook emits no model context; and
- **legacy direct or unknown** — no complete declaration proves the hook
  output-free.

Stacks containing only side-effect-only exact-session writers, bootstrap hooks,
registrations, and other output-free work are valid without a composition
authority. One possible non-empty output is also valid. More than one possible
non-empty result is BLOCKING unless the runtime version floor has a separately
proven merge contract for that event and field. An unavailable external payload
is a warning by itself, but joins collision detection when another possible
output is present. Reports never include hook commands, contributor argv, or
emitted context.

The standard native bootstrap-admission wrapper is output-free only when its
selector output is captured, its remaining branches match the empty-output
contract, and the sibling legacy bootstrap independently passes the existing
content proof. This check reads both scripts without running admission or
installers; an unknown wrapper, extra output or unverified delegate stays unknown.

The version-1 `sessionContext` declaration remains useful as static proof that a
side-effect hook returns only `{}`. Existing output-capable declarations are
treated conservatively as possible non-empty output; they do not establish
execution order or composition. The current contract and the future native-host
composition seam are in `authoring-skills`'
[`references/hook-output-composition.md`](../authoring-skills/references/hook-output-composition.md).

Collision owners are tagged with their origin (`skill [marketplace/plugin]`).
(The older `--include-installed` / `--include-plugins DIR` still work — they add
a raw installed-plugin tree the same advisory way — but `--from-settings`
is preferred because it scopes to the *enabled* set, not every installed
plugin.)

**A finding that touches an external plugin is outside your repo's control.**
The scan says so, names the upstream `source` and version, and points at the fix
path. A finding does not assign source work or authorize a report, configuration
change or publication. Keep the assigned outcome and effect authority:

1. **Authorized local workaround** — within the current assignment, reclaim a
   phrase with a local authority override, disable the offending plugin, or
   narrow an owned trigger. Local repair does not authorize upstream work.
2. **Incidental product-task finding** — report the error, offer a bug report at
   the established destination, and return to the product task. Do not
   automatically file an issue, open a source PR, or wait for upstream review,
   merge, release or rollout. Continue independent work or identify the exact
   blocked step.
3. **Separately assigned source fix** — use the owning repository's contribution
   procedure and normal required tests, understood rebases and fork/PR flow.
   The optional **`<repo>-maintainer` → `contributing-to-<repo>`** skill bridge
   supplies procedures, not authority. Here that is
   **`copilot-extensions-maintainer:contributing-to-copilot-extensions`**.
   Repository docs and native adapters remain usable without enabling the
   optional plugin; do not auto-enable it to act on a finding.

Some collisions are intentional (an authority override that deliberately
reclaims a phrase); judge each in the design critique rather than "fixing" it
blindly. And **never edit an external plugin's installed payload in place**.
Canonical installer-equivalent repair and assigned source work remain distinct.

### 1. Design critique (rubber-duck)

For hooks, read the plugin-owned portable
[circumstantial hook contract](../authoring-skills/references/circumstantial-hooks.md).
Review fact acquisition, cheap event-time evaluation and contextual intervention
separately. Require the per-hook purpose, five exposure mechanisms, input-bound
freshness/completeness, acknowledgement invalidation, violation versus dependency
errors, actionable response visibility, retry safety and total deadline/cleanup
cost. Startup guidance or blanket session acknowledgement cannot replace
circumstantial detection. Default to fail open when an absent/uninstalled/broken
backing suite prevents ordinary evaluation, preserving inspection and recovery.
Any required-installation exception needs positive applicability to its documented
protected action from available trusted inputs, bounded diagnostics and reachable
recovery, independent of the missing helper. Absence or validator failure cannot
prove that exception. Preserve confirmed policy outcomes and unknown lifecycle
effects without fabricating success or replaying unknown mutations. Match behavioral claims to focused tests and supported host evidence,
not keyword presence or a clean timeout scan.

Hand the gathered files to a **reviewer** — the Copilot CLI **`/rubber-duck`**
critique command where available, a harness-provided review sub-agent, or an
equivalent independent reviewer. Ask it for **bugs and design flaws, not style**:

- ambiguous, overlapping, or colliding **trigger phrases** across skills;
- **duplicate or redundant** skills that should merge (context-budget waste);
- **unnecessary instructions**: what decision, constraint or observable
  outcome would be lost without this paragraph? Prefer the client's own
  help, a domain reference or an existing owner over another tutorial.
  A topic or synonym is not a distinct task. Keep operator instructions,
  contributor design and agent execution separate;
- **lost reach**: can an agent find and use the enabled capability without
  already knowing its name? Check the relevant repository, machine, agent,
  harness and surface boundaries. A native primitive is not a replacement
  until use, verification and recovery are equally accessible;
- **unnecessary session copies**: use plugin rules for standing constraints,
  short CLI reads for current facts, and skills for procedures. Require
  the reason a live query cannot serve each writer. Trace launch-only
  bindings, machine readers, freshness, failure and fallback before removal.
  Count catalog metadata and follow-up reads as well as upfront text;
- **contradictory rules** between `AGENTS.md`, skills, and hooks;
- hook or plugin designs without explicit context ownership and composition;
- Task-capable sub-agents missing the agent-specific **anti-recursion** guard,
  and MCP-owning agents missing readiness / equivalent fallback behavior;
- plugin-packaged MCP agents with no discoverable troubleshooting skill, or a
  plugin README that leaves runtime/plugin/authentication dependencies implicit;
- **footguns** — destructive commands without confirmation, hardcoded paths,
  raw IPs in SSH, secrets in config;
- instructions that tell the agent to *do* something no surface can express
  (e.g. expecting a hook to originate a turn).

Feed it the actual file contents (not summaries) and act on high-signal
findings.

### 2. Conformance check (authoring skills)

Cross-check each artifact against the skill that governs its format:

| Artifact | Check against | Look for |
|----------|---------------|----------|
| Skills | **`authoring-skills`** | frontmatter (`name`, `description` with triggers), folder convention, description length, discoverable triggers |
| Sub-agents | **`defining-subagents`** | `.agent.md` frontmatter, bounded direct-execution contract, Task-capability, per-agent MCP ownership, anti-recursion pattern |
| MCP servers | **`registering-mcp-servers`** | registration scope (per-agent vs project vs global), config shape, env substitution, no inline secrets |
| Plugin registration | **`installing-plugins`** | repo `settings.json` (`extraKnownMarketplaces` + `enabledPlugins`), payload-vs-runtime, no "just in case" plugins |
| Instructions | this skill + `authoring-skills` | `AGENTS.md` is a lean map with repository-owned invariants/fail-safes; static plugin-owned policy ships as always-applied plugin rules, bounded and free of dynamic state; computed facts use exact-session writers; skills hold detailed procedures |

## Output and follow-through

Produce a **prioritized findings list** (blocking vs non-blocking), each with the
file and the concrete fix. Then:

- **Fix minor issues only within assigned edit scope** — trigger tweaks,
  missing frontmatter, format nits and obvious contradictions may use atomic
  commits when editing is authorized. A review-only request stays read-only.
- **Surface the structural ones** to the operator — skills that should merge,
  a missing anti-recursion guard, an instruction that needs a new surface —
  before acting, since they change design.
- **Treat external-plugin findings as findings, not new assignments.** Do not
  edit installed payloads, automatically file issues or open source PRs.
  Supporting tooling/harness source stays frozen during another product's task.
  Report, offer a bug report and return; do not wait for an upstream fix.
  Local configuration changes need applicable authority. External source fixes
  require a separate assignment and the owning repository's contribution flow.

Re-run after authorized in-scope fixes. Preserve unresolved external findings in
the report rather than expanding the assignment to make every artifact clean.
