# Agent Modules

- **Subject:** Specification-driven module development
- **Scope:** leaf (child of agent-fabric)
- **Status:** Active
- **Last revised:** 2027-01-01
- **Reality docs:** [Agent Modules](../../../plugins/agent-modules/README.md)

## Purpose & Intent

A repository should be able to replace an implementation without losing
the knowledge of what it must do. A small, inexpensive agent should be
able to build it from the published requirements, examples and constraints.
If success depends on a knowledgeable coordinator whispering the solution,
the specification has not done its job.

## Concepts & Components

- A **module** owns a decision and the rules that must hold together.
  A **module agent** owns its implementation, development tests and optional
  working notes. The agent is replaceable; the responsibility is stable.
- **Contract owners** publish versioned behavior and permitted variation.
  **Auditors** independently exercise public behavior against those promises.
- An **application** selects compatible implementations and supplies the
  real storage, communication and platform capabilities they need.

## Features

### Guidance before infrastructure

Agents can learn to adopt the convention, specify a module, drive a
bounded builder and evaluate the result from task-specific guidance
and examples. They can use existing tools without installing a new
runtime. Substantial shared fixtures have a separate lifecycle under
the suite installer, not a hidden installation path inside the plugin.

### Bounded development

An agent can adopt a coherent projection, challenge contradictions, improve
an existing implementation or start without earlier work. It need not see
the whole application, sibling internals or private acceptance cases.

### Time-independent simulation

The same decisions run in production and simulation. Tests can explore
hours of work in seconds, branch at a race, replay a failure and resume
after a crash without contacting a live system.

### Independent qualification

Examples teach. Unseen scenarios, generated histories and negative
controls test generalization. Agreement between implementations is useful
evidence, never the definition of correctness.

### Versioned composition

Applications can select different versions of a contract, whether served by
one module or several. Modules can use different languages without sharing
implementation code or depending on the development plugin at runtime.

## Behaviors

### Improve the inputs, not the prompt

Outer agents refine requirements, guidance and tests instead of editing
module implementations or privately coaching the next step. A builder can
surface a flawed requirement without silently changing it.

### Judge outcomes independently of authorship

Module source and disposable notes are outside routine PR code review for
every author. Review concentrates on the specification, guidance, tests,
simulators and integration boundaries. Black-box results determine fitness;
neither review scope nor fitness depends on proving who wrote the code.

### Preserve the last consistent result

An incomplete attempt cannot replace a coherent adoption. A missing
observation is not a passing test. A stale result cannot qualify a new
artifact, and an ambiguous delivery cannot authorize a second effect.

## Non-Goals / Boundaries

Not an agent host, package manager, deployment service or merge authority.
No requirement for a specific model, language, forge or transport. An
isolated working directory alone is not a security boundary.

## See Also

- [Agent fabric](../../agent-fabric/README.md)
- [Plugin service model](../../plugin-services/README.md)
- [Harness guidance](../../harness-guidance/README.md)
- [Application footprints](../../installer/application-footprints/README.md)
- [Suite invariants](../../../docs/INVARIANTS.md)
- [Contract and acceptance plan](https://github.com/ThomasMichon/copilot-extensions/tree/dev/efforts/active/agent-modules)
