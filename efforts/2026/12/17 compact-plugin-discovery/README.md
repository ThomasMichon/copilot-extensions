# Compact plugin discovery

## Goal

> We'll need at least a single rules/ file from each plugin with the briefest indicator of what CLI commands are expected to be on PATH, and roughly for what purpose. We need to make sure that agents know about related repos, machines, bridges, and the other capabilities granted by the suite.

- **Slug:** `compact-plugin-discovery`
- **Repo:** copilot-extensions
- **Branch(es):** reviewed changes targeting `dev`
- **Created:** 2026-12-17
- **Status:** Done
- **Vision:** [Harness guidance](../../../../visions/harness-guidance/README.md#concise-context-kernel)
- **Umbrella issue:** [#16730](https://github.com/ThomasMichon/copilot-extensions/issues/16730)

## Guiding Intent

An enabled plugin should answer "what can I use here?" without requiring a
catalog read. A command name is a discovery hint, not proof of installation,
availability, identity or permission. Keep dynamic facts and controls with
their owners.

## Participants

| Participant | Role in this effort | Reached via |
|---|---|---|
| Contributor | Implementation and review follow-through | Issue and linked PRs |

## Coordination

One contributor, serial PRs. No consumer changes or installer rollout.

## Context

The baseline had 25 entries and 42 rules (69,897 source bytes including
frontmatter); four entries had no rules. Many command pointers described
file loading instead of purpose. The baseline is source size, not billed
tokens. Keep independent adoption and stable rule IDs.

## Request

Trim always-on guidance by default. Point to real PATH commands or to the
actual skill or extension for a plugin without a public CLI.

## Plan

### Compact discovery
- [x] Give every marketplace entry a native always-on discovery rule.
- [x] Compress procedures, retaining scope, safety, ownership, fallback and review gates.
- [x] Document the convention and add regression coverage without a new startup hook.

## Validation Plan

- [x] Verify each plugin independently against its shipped command or capability surface, including related repos, machines, Bridge and Dispatch.
- [x] Compare rule bytes against baseline, validate rule syntax and discovery, and check exact-session pointers and existing behavior contracts.
- [x] Check install contract and changefiles; verify review, required CI and merge.

## Proposal

Reuse existing rules where possible. Keep task detail on demand, not in a
second global catalog. No changes to command dispatch, privileges, persistent
settings or deployment. Revert the implementation through review if needed.

## Journal

- [2026-12-17: Review and completion](journal/2026/12.17%20completion.md)
- [2026-12-17: Discovery delivery](journal/2026/12.17%20discovery.md)
- [2026-12-17: Baseline and boundaries](journal/2026/12.17%20baseline.md)
