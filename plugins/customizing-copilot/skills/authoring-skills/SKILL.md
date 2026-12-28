---
name: authoring-skills
description: 'Write or audit a Copilot skill, instruction, rule, or hook using the smallest surface that preserves the capability and its constraints.'
---

# Author guidance for a real task

Start with a task a user would actually give the agent. What outcome
should be possible? What must it know **before** acting that it cannot
discover safely? What observation distinguishes success from a plausible
mistake? Give the model that information and room to choose the strategy.
Use exact steps for fragile operations, required sequencing and safeguards,
not to script ordinary reasoning, delegation or a preferred tool count.

## Choose the owner

| Need | Smallest useful home |
|---|---|
| CLI syntax or behavior | `copilot help skills`, `agents`, `hooks`, `mcp` or `config` for the installed build. Don't copy the manual. |
| Concept, inventory or example | The domain's README or reference. Give operators use and recovery paths; give contributors design and validation paths. |
| Irreducible repository boundary | Root `AGENTS.md` for visitors; scoped repository instructions for narrower applicability. |
| Plugin discovery or standing constraint | A short [plugin rule](references/plugin-rules.md), not a skill the agent must guess to stay safe. |
| Current, observable fact | Name a small read-only owner command and when to use it. Don't issue every query at startup. |
| Distinct action, decision or diagnosis | An on-demand skill. Extend an existing owner before adding a catalog entry. |
| Event-specific intervention or indispensable launch record | See [Hooks](#hooks). Registration and enforcement are not documentation delivery. |

For example, a list of related repositories is data, not a skill per repo.
An agent about to edit a related project needs a way to resolve ownership,
venue and constraints. A rule can advertise that lookup; the cross-project
procedure explains how a delegated target changes the decision. Keep the
capability even if the underlying platform can already open a directory.

## Skills

### Locations

Use `.github/skills/<name>/SKILL.md` for a project task or
`~/.copilot/skills/<name>/SKILL.md` for a personal one. Check
`copilot help skills` for additional paths and precedence. Use a plugin
when a capability must be distributed, enabled independently or composed
across harnesses. A consumer launching in another repository does not
automatically discover a target's loose skills or agents. Verify the
plugin is enabled in that harness or staged by the authorized bridge.
Select the [plugin format](../../references/plugin-formats.md)
before arranging files; use `installing-plugins` for activation.

### SKILL.md format

```markdown
---
name: draft-release-notes
description: Draft release notes when given a revision range. Do not publish them.
---

Confirm the range exists. Group user-visible changes and cite the relevant
commits. Flag missing history instead of inventing changes. Return a draft.
```

- Follow the suite's stricter authoring contract: explicitly name the
  skill after its folder, lowercase letters, digits and hyphens, at most
  64 characters, no reserved names (`anthropic`, `claude`). The CLI's
  folder-name default isn't a reason to omit it here.
- Use a short third-person description with a concrete request, outcome
  and distinguishing trigger terms. No XML tags. The suite's 1,024-character
  limit is a ceiling, not a target. Preserve meaningful trigger phrases
  and negative scope; don't stuff the catalog with synonyms.
- `disable-model-invocation: true` prevents automatic selection;
  `user-invocable: false` hides the slash command. Neither is an access gate.
- State the necessary inputs, decision, stopping conditions and evidence.
  A special binding earns a skill when it changes the correct action,
  not merely because a familiar term might trigger it.

### Per-skill folder convention

Keep only `SKILL.md` at the top. Use `references/` for optional detail,
`scripts/` for deterministic operations and `assets/` for templates.
Resolve them from the skill's own directory, not the caller's CWD or
hook-only variables. Use forward slashes in links. Link directly to each
needed reference with a reason to open it and link back from the reference.
Keep project-specific errata out of the common path. Split at a task
boundary well before the suite's 500-line warning.

### Referencing skills or agents from another plugin

Describe the capability rather than copying another owner's recipe.
When explicit invocation or ambiguity requires it, use `plugin:name` across
plugins and the bare name within a plugin. Preserve required frontmatter,
agent routing IDs and exact operations where correctness depends on them.

## Custom instructions

Keep `AGENTS.md` a map: local identity, non-negotiable constraints and
where to find authoritative details. A control harness may have additional
local safety and publication boundaries; a product repo may need only
contributor waypoints. Use backticked paths for deferred references in
always-loaded text to avoid unintended link expansion. Don't hide a
critical stop behind a link. Check `copilot instruction list --json` for
discovered sources and `/instructions` for session choices.

### Plugin rules

Each suite plugin advertises its expected PATH command and purpose, or
its actual skill or extension, when enabled alone. Use an existing rule
ID. Keep static policy in that plugin's rule (`alwaysApply: true` for
standing guidance); no consumer copy, fallback template or repeated hook
output. Keep operator-owned safety, attribution and publication policy
non-overridable. A missing optional source never creates permission.

## Hooks

Before changing a hook, read the [hook procedure](references/hooks.md)
and [circumstantial contract](references/circumstantial-hooks.md).
Detect an occurrence when it happens; don't turn it into a startup reminder.
Preserve timeouts, failure handling and independent authorization checks.

### sessionStart dynamic guidance

Prefer a static cue and a scoped owner query that reports source, freshness,
scope and gaps. Reject designs that require provisioning, mutation, a
credential prompt or a fleet scan just to explain availability. Use a
writer only for computed facts that must survive launch or an established
bootstrap, recovery or machine-reader contract. Name the consumer and
why a live query cannot serve it. Keep [composition and ownership](references/hook-output-composition.md)
intact until replacement is demonstrated. Do not create a second aggregator.

## Validation checklist

1. Inspect `copilot skill list` and `/env` in the intended trusted context.
   Check the winning source, not only a same-named entry. Exercise a
   positive task and a near miss in an isolated fixture.
2. Check that the agent can discover the owner, obtain a result and stop
   correctly when unavailable. Preserve required controls, approvals and
   machine readers across fresh and resumed paths. Review with
   `reviewing-customizations`.
3. Account for names and descriptions, always-on rules, invoked bodies
   and extra lookups separately. Shorter descriptions may admit more
   records. For performance claims use `evaluating-guidance-changes`;
   compare accepted outcomes and total cost, not source bytes alone.

## Plugin runbooks

On-demand setup, maintenance, recovery, and specialist runbooks in this plugin: [`authoring-harness-plugins`](../../runbooks/authoring-harness-plugins/RUNBOOK.md), [`building-harnesses`](../../runbooks/building-harnesses/RUNBOOK.md), [`componentizing-modules`](../../runbooks/componentizing-modules/RUNBOOK.md), [`diagnosing-copilot-cli-startup`](../../runbooks/diagnosing-copilot-cli-startup/RUNBOOK.md), [`hoisting-plugin-agents`](../../runbooks/hoisting-plugin-agents/RUNBOOK.md), [`orchestrating-componentization-campaigns`](../../runbooks/orchestrating-componentization-campaigns/RUNBOOK.md), [`registering-mcp-servers`](../../runbooks/registering-mcp-servers/RUNBOOK.md), [`setting-up-release-pipeline`](../../runbooks/setting-up-release-pipeline/RUNBOOK.md).
