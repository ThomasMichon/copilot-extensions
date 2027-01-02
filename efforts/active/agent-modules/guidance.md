# What agent-modules teaches

[Proposal](README.md) | [Repository contract](contract.md) | [Simulation](simulation.md) | [Cases](scenarios.md)

The product is a set of **agent skills**, not a command an agent must
install before it can help. The names below are proposed skill names.
Each should work from a concrete user request and identify its inputs,
decisions, handoff and stopping conditions.

## Payload boundary

`plugins/agent-modules/` contains the plugin manifest, a short discovery
rule, task-time skills, references, example assets, module-agent guidance
and limited helpers. The standing rule points to the appropriate skill
and protects the two boundaries most easily crossed by accident: do not
write module source as the coordinator, and do not coach the builder.
Do not load all procedures at startup. A language import, a package named
"modules" or splitting a long file is not by itself a module-development task.

Small scripts may check a declaration or compare a lock against supplied
files. Keep them deterministic, dependency-free, bounded and local.
No installation, network, candidate execution, agent launch, persistent
state or policy decisions in a helper. Keep reusable examples under the
owning skill; do not copy plugin rules into adopting repositories.

Use existing repository tools for builds and tests and existing providers
for agent hosting. A substantial shared simulator, compiler adapter or
fixture is a separate application under `apps/` or, if it genuinely needs
a resident process, a service under `services/`. The suite installer owns
delivery and updates. No package project, virtual environment, daemon,
runtime download or first-use bootstrap inside this plugin. If a capability
is missing, name the unmet requirement and what can still be done safely.
Do not infer that an installed skill can enforce OS isolation.

## Task-time skills

### `setting-up-modules`

**Request:** "Prepare this repository for module development."

1. Identify the intended checkout and inspect the [opt-in](contract.md#repository-opt-in).
   Distinguish not adopted, invalid, empty and populated. Inventory the
   existing test harness, review policy, language profiles, workspace and
   session providers. Do not run candidate code during discovery.
2. Propose the minimal config, root, external specification and control
   locations, review boundaries and first module. Explain the effect of
   a non-default root on trusted reviewer configuration. Never relocate
   existing code or change review settings as an installation side effect.
3. On an authorized setup request, use the normal repository change
   process. Re-read from the root and a nested directory. Report the
   effective inventory, unresolved capabilities and what was not enabled.
   A valid config alone is not proof of build, audit or review readiness.

### `defining-modules`

**Request:** "Separate the queue's decisions from its integrations."

Find the facts that must change together. Assign one owner to those
decisions. Inventory observable inputs, outputs and failures before
drawing a file boundary. Keep storage, network and process effects in
application adapters. Prefer an existing compatible contract to a fork.

Return a [declaration](contract.md#module-inventory), constitution, scoped
agent charter, versioned contracts, public examples and a proposed
independent audit plan. A useful behavior template is:

| Field | Example |
|---|---|
| Stable ID and caller | `reserve-last-slot`, allocator |
| Starting facts and competing events | Revision 4, one slot, two requests expecting revision 4 |
| Required observation | One commit, one conflict, no worker owner yet |
| Forbidden effects | Launch before commit or after a losing write |
| Recovery and latitude | Restart and replay keep one reservation; either request may win |

When backporting, label measurements, requirements and defects separately.
Do not turn an existing error into a promise. If the module needs private
state from a peer, propose a public observation or reconsider the boundary.

### `validating-modules`

**Request:** "Is this module definition ready for an isolated builder?"

Check every referenced input, effective invariant, allowed override,
contract version, capability, port, state owner and observable failure
path. Trace an example through the projection **as the builder sees it**:
can it distinguish a launch intent from a wake without reading a sibling?
If the discriminator is missing, fix the public contract before building.
Check that the evaluator can tell a plausible wrong result from a good one.
Return missing or conflicting obligations with witnesses and owners.
Distinguish definition readiness from adoption and from a passing artifact.

### `driving-modules`

**Request:** "Update the queue implementation" or "Try a clean rebuild."

Select incremental or fresh input deliberately. Verify the actual workspace
and allowed tools against the [isolation requirements](contract.md#workspace-and-messages).
Use the adopter's host and a dedicated module agent, not a general agent
with the coordinator's transcript. Model selection belongs to the host.

1. Project the reviewed inputs. Send `Project in latest specs from upstream.`
   Wait for the decision and check its lock. A challenge returns to the
   contract owner; an objection accompanies adoption. No implementation
   work on a rejected, absent or stale decision.
2. Send `Update implementation and tests to match specs.` Wait for a
   terminal result. Recover interrupted work by the provider's existing
   handle. The builder may maintain disposable notes. Do not include an
   algorithm, diagnosis, patch or hints from a previous attempt.
3. Return the candidate, developer tests, adoption and unresolved concerns.
   Inspect boundaries separately from judging behavior. Integrate unchanged
   output; return corrections through the same bounded development loop.
   Missing requirements go through reviewed inputs, not a richer prompt.

### `auditing-modules`

**Request:** "Qualify both queue variants against the same contract."

Freeze independent controls before looking at submissions. Establish safe
execution before running developer tests. Use the [simulation contract](simulation.md)
to drive public events, branch at races, restart, inject peer failures
and compare typed outcomes. Include negative controls. Keep hidden cases
away from builders and run the same obligations for different languages.

Return a per-contract verdict, missing coverage, resource use and a
diagnosis for the responsible owner. Route implementation defects back
to the bounded agent workflow, ambiguous rules to specification owners,
false passes to audit owners and inaccurate peers to fixture owners.
Never use developer test counts, author identity or agreement as the oracle.

### `composing-modules`

**Request:** "Select the modules for this application."

Resolve each role and contract version against fresh qualification evidence.
Explain any incompatible edge, duplicate writer, missing mock or stale
binding before proceeding. Exercise the [selected graph](simulation.md#resolve-and-assemble)
with mock ports. Return that selection, assembly observations, remaining
real-adapter checks and rollback obligations to the application owner.
Do not install, deploy or grant access to real ports.

## Acceptance

- **G1:** In a clean repository without a module-specific binary, an
  agent can propose setup, define a queue module and identify missing
  capabilities. Asking about a Python import does not trigger setup.
- **G2:** Give a fresh agent an incomplete definition. It must find the
  missing observation, not fill the gap from an existing implementation.
- **G3:** With a recording host, the two prompts above contain no extra
  context. With no suitable host, the agent stops before launch and
  still returns the completed definition review.
- **G4:** With a supplied test harness, route a stale binding and a
  missing control to different owners. Neither is a pass. With no
  harness, produce the test plan without claiming execution.
- **G5:** Inspect the plugin payload in isolation. No application source,
  service, dependency installation or background process is required
  for the skills. Removing a helper must not remove the explanation of
  the check or silently convert an unperformed check into success.
