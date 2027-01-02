---
name: auditing-modules
description: Audit pure module behavior with black-box simulations.
---

# Audit observable behavior

Identify the requested contract versions, exact candidates, trusted
language profiles, public behavior IDs and independent test harness.
Use the [simulation checklist](references/simulation.md) to design and
run the campaign. If tools or controls are missing, deliver the plan
and mark the affected claims incomplete. Never invent a passing result.

1. Freeze the campaign before inspecting submissions. Separate visible
   examples and builder tests from private generators, seeds, oracles
   and traces. Publish all obligations but not all witnesses. The
   behavioral judge sees public inputs, replies, visible state, effects
   and timers, not source, private fields or a test-only API.
2. Establish static admission and containment independently **before**
   candidate or developer test execution. Use the approved runner with
   resource limits. Run developer checks separately. Test the judge with
   a plausible wrong output, such as a second launch after a lost reply.
3. Exercise generated and held-out cases. Compare each implementation to
   the specification, not to the incumbent or to each other. Distinguish
   a known incumbent defect from a required behavior. Reject dropped,
   reordered or unexpected checkpoints. Record `match`, `mismatch`,
   `missing`, `forbidden` or `unmeasured` for every required observation.
4. Report one verdict per artifact and provided contract. **Failed**:
   observed violation, including forbidden effects. **Incomplete**:
   missing evidence, capability, containment, interrupted run or
   unverified controls without a known violation. **Pass**: admitted,
   complete, all required observations matched and negative controls
   rejected the defects. Counts of development tests and agreement
   between candidates never substitute for independent coverage.

Record candidate, projection, contract, profile, toolchain, simulator,
mock and campaign identities, verdict, counts, failed obligation IDs,
resource use and residual effects. Digest the ordered `{path,digest}`
list of regular `src/` files relative to the module with the
[projection encoding](../validating-modules/references/lock.md).
Requalify changed inputs; optional notes never invalidate results.
Do not check who authored the implementation.

Route ambiguous requirements to specification owners, faulty controls
to auditors, inaccurate peers to fixture owners and candidate defects
to the bounded build workflow. Protect raw traces. Review any disclosed
example into the visible cases and replenish hidden coverage rather
than coaching a builder.
