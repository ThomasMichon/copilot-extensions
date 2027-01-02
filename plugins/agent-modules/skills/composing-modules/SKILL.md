---
name: composing-modules
description: Bind module versions and test application graphs with mocks.
---

# Compose qualified modules

Get the reviewed application declaration, module inventory and current
per-contract audit results. Review the [example](assets/application.yaml):
`worker` requires `queue` with `reserve` and accepts versions 1 or 2;
`ledger` provides both. The application explicitly selects v2 and exposes
the worker's `execute/v1`. It is not a launch instruction.

1. Read the declaration outside module outputs using the
   [strict repository rules](../setting-up-modules/references/repository.md).
   `schema_version: 1`, `id`, `roles`, `bindings` and `ports` are
   required; `exports` is optional. Use the exact record shapes in the
   example. Resolve every role to one module in the selected snapshot.
2. For each consumed family require one explicit edge from consumer to
   provider with an accepted version and every required capability.
   Each role provides a selected edge or export. Check exports too.
   Never choose by newest version or directory order. Two consumers may
   use different versions through one module or separate providers.
   Require a distinct passing result for each selected version.
3. Require one permitted mock per declared external port. Reject extra,
   missing or duplicate bindings, unknown mocks, incompatible state
   formats, conflicting writers and stale results. Event cycles are
   legal, recursive calls across partially committed transitions are not.
4. Report all unresolved edges and their owners before execution. For a
   complete selection bind the request, role-to-candidate map, contract
   and qualification digests, mock definitions and state compatibility
   requirements in a graph lock using the
   [lock encoding](../validating-modules/references/lock.md). Recheck
   before assembly. Do not run an unresolved graph to see if it works.
5. In the approved harness, exercise the selected graph with mock peers,
   not simulated replacements for the modules being qualified. Check
   every directed edge, admission races, stale replies, replay, cold
   restart, upgrade, old readers and rollback. Follow `auditing-modules`
   for controls and record the exact assembly result.

Return the locked selection or blockers, observations, residual work
and required adapter checks. Physical storage, CLI entrypoints, shells,
network and native integrations belong to the downstream application.
Requalification follows changed bindings and compiled output. The
application is the release and rollback unit. No installation, live
port grants, implementation patches or deployment from this workflow.
