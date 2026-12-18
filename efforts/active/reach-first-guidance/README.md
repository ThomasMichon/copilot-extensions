# Extend Copilot's reach with less upfront guidance

## Goal

> copilot-extensions exists to *extend the reach of Copilot*: multi-repo, multi-machine, multi-agent, multi-harness, multi-surface. Until Agent Host Protocol literally offers full replacements for every concept, built easily into Copilot, this suite is still needed to offer these capabilities to the agent.
>
> Let's also see how much of instruction projection and dynamic session guidance we even need: a small CLI to emit dynamic information and a static rule are superior to our copy-to-session-folder flow.

- **Slug:** `reach-first-guidance`
- **Repo:** copilot-extensions
- **Branch(es):** reviewed changes to `dev`
- **Created:** 2026-12-17
- **Status:** Active
- **Vision:** [Fabric](../../../visions/agent-fabric/README.md), [guidance](../../../visions/harness-guidance/README.md), [documentation](../../../visions/documentation/README.md)
- **Umbrella issue:** #16745

## Guiding Intent

Reduce prescribed strategy and compulsory reading, not capabilities, operator
control or the evidence needed to trust an outcome.

## Participants

| Participant | Role in this effort | Reached via |
|---|---|---|
| Contributor | Audit, guidance and delivery | #16745 |

## Coordination

One contributor owns the source and PRs. Independent review through the
normal repository gates. Keep scope and outstanding checks with the issue.

## Context

Build on compact rule discovery. Compare [Freehand](https://github.com/microsoft/FreeHand)
and its [research](https://arxiv.org/abs/2612.02442v2) with the
[Copilot CLI plugin reference](https://docs.github.com/en/copilot/reference/copilot-cli-reference/cli-plugin-reference).
These answer different questions: what to prescribe and what actually loads.

## Request

1. Re-audit `customizing-copilot` and suite visions against guidance slimming.
   Use Freehand as direction and teach current Copilot packaging separately
   from Claude compatibility.
2. Preserve the five dimensions of reach in the Goal. Native protocol
   availability alone is not grounds to withdraw a capability.
3. Audit static projection and session writers; prefer a small on-demand
   CLI and static rule to session-folder copies.

## Plan

### Audit and direction

- [ ] Reconcile the mission, guidance ownership and reader paths.
- [ ] Classify active writers, retained consumers, and replacement paths.
  Distinguish removing prose from removing operational side effects.

### Authoring and review

- [ ] Audit the customization procedures and correct conflicting recommendations.

## Validation Plan

- [ ] Trace each reach dimension to an agent entrypoint and a replacement test.
- [ ] Compare live CLI coverage with the facts a session copy provides and
  name residual needs, failure behavior and migration evidence.
- [ ] Check portable and Copilot-specific examples, navigation, skill discovery
  and rule budgets. Preserve existing package formats and user choices.
- [ ] Complete normal review and checks. No unsafe writer removal, deployment,
  external benchmark or claim of model performance.

## Proposal

Keep actionable capability cues, replace duplicated manuals with owner
references, and make native replacement depend on user-visible equivalence.

## Journal

- 2026-12-17: [Source audit and decision matrix](docs/audit.md) traces
  reach, all customization skills and the startup paths. Prefer existing
  scoped CLI reads over another aggregator. Do not infer live equivalence
  from a source inventory.
- 2026-12-17: Found conflicting projected-policy advice, topic-only skill
  suggestions and compatibility-first templates. Scoped to guidance, not
  changes to the loader, scanner, runtime or Agent Host Protocol.
