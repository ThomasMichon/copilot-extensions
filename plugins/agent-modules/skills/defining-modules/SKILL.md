---
name: defining-modules
description: Define pure module boundaries, contracts and charters.
---

# Define a module

Read the requested behavior, owning intent and
[repository convention](../setting-up-modules/references/repository.md).
For a non-adopted project, propose the definition without silently
enrolling it. Work from observable behavior, not a copy of the solution.

1. Identify the caller, decision and facts that must commit together.
   Give them one owner. Separate physical persistence and effect execution
   from business decisions. A peer should exchange public events, not
   know another module's internal state machine.
2. Inventory the incumbent if backporting. Label **measured behavior**,
   **required behavior**, **defect** and **unknown** separately. Translate
   each requirement into a stable [behavior record](assets/behavior.md).
   Specify errors and precedence as carefully as successes.
3. Reuse a compatible contract or define a new version for changed
   meaning. Document fields, defaults, capability requirements, lawful
   variation, state compatibility, retries and migration. Provide small
   public examples; design independent negative controls separately.
4. Prepare a reviewed [module.yaml](assets/module.yaml),
   [constitution and agent charter](assets/charter.md) and public input
   files. Select the adopter's trusted profile, never a command string.
   Make every required observation available in the projection. No
   hidden requirements, implementation recipes or sibling imports.
5. Apply `validating-modules` before requesting adoption. Return the
   declaration, contract family and supported versions, state owner,
   external ports, examples, proposed controls and unresolved questions.
   Do not create the builder's decision, source, tests or optional notes.

## Declaration v1

All fields in the example are required. IDs match `[a-z][a-z0-9-]*`;
`id` equals the directory name. Use the same grammar for family,
capability and port names. Profile and contract IDs are `family/vN`,
with positive decimal `N` and no leading zeros. `entry` is relative to
`src/`; it can be absent before the first build, not at admission.
Require unique entries, nonempty `provides`, one record per provided
contract and consumed family, and nonempty positive integer version
sets. For example, a consumer can declare
`consumes: [{family: queue, versions: [1, 2], capabilities: [reserve]}]`.
Ports are requested effects, not grants.

`inputs` is an ordered list of distinct regular files relative to the
checkout outside the modules root. Include shared rules, framework,
public obligations for all provided and consumed versions and examples.
Never expand directories or follow links mentioned in prose. Config,
local `module.yaml`, `constitution.md` and `AGENTS.md` are implicit inputs.
