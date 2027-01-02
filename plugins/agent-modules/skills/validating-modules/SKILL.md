---
name: validating-modules
description: Check module specs and lock drift before adoption.
---

# Validate a definition

Use the [repository rules](../setting-up-modules/references/repository.md)
and [declaration schema](../defining-modules/SKILL.md#declaration-v1).
Do not start an agent, run the candidate or decide adoption for the builder.

1. Resolve a single reviewed snapshot. Check path boundaries, every
   required input, ID, version, capability, port, profile, effective
   constraints and state owner. Check the entry at artifact admission.
2. Resolve shared invariants first. Only specialize explicitly delegated
   framework defaults within their allowed choices. Local hard rules can
   block an ordinary spec, not override shared invariants. An impossible
   combination needs reconciliation. A coherent suspected bug is an
   objection, not permission to invent a new rule.
3. Walk success, refusal and interrupted histories from **projected inputs
   alone**. Can the agent tell a launch from a wake, or an old session from
   the new one? If a missing discriminator makes two required outcomes
   indistinguishable, give that pair to the specification owner. Never
   fetch a sibling's implementation to supply the answer.
4. Require each observable obligation to have an independent test strategy
   and a wrong outcome it would reject. Check state/effect order, allowed
   variation, errors, stale requests, retries and recovery. Keep controls
   outside the projection. Check [lock contents](references/lock.md) with
   trusted tools. Byte equality does not prove narrative consistency.

Return **ready for decision**, **blocked** (clause, conflicting witness
and owner) or **incomplete** (missing evidence or capability). List
invalidated contracts, consumers and evidence. Separate definition
readiness, ability to isolate a run, builder adoption and behavioral
qualification. Without the right tools, report what was checked manually
and what remains unverified. Never substitute a guessed digest.
