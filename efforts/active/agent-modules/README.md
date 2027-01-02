# Specification-driven module development

## Goal

Specify `agent-modules`, a portable plugin for developing pure modules
against versioned contracts, using a configurable repository modules root.

- **Slug:** `agent-modules`
- **Repo:** copilot-extensions
- **Branch(es):** reviewed proposal to `dev`; subsequent slices separately scoped
- **Created:** 2027-01-01
- **Status:** Draft
- **Vision:** [Bounded development](../../../visions/plugins/agent-modules/README.md#bounded-development) and [independent qualification](../../../visions/plugins/agent-modules/README.md#independent-qualification)
- **Umbrella issue:** [#18093](https://github.com/ThomasMichon/copilot-extensions/issues/18093) (specification)

## Guiding Intent

Make a fresh implementation a test of the specification. Keep three
decisions independent: what an agent sees while developing, what a PR
reviewer examines, and whether a particular output satisfies its contract.

## Participants

| Participant | Role in this effort | Reached via |
|---|---|---|
| Proposal owner | Specification and review follow-through | #18093 and its PR |
| Maintainers | Review portability and ownership boundaries | Repository review process |

## Coordination

- **Topology:** One proposal PR; later implementation slices use independent PRs.
- **Host (owns PRs):** Proposal owner for this specification.
- **Delegates:** None. Agent hosting and workspace providers retain their own contracts.
- **Handoff:** Use the contract and scenario IDs below. This proposal does not commission implementation.

## Context

Use the [runtime CLI pattern](../../../docs/patterns/runtime-agent-plugin.md)
and [delivery layout](../../../docs/patterns/standalone-service-layout.md):
thin plugin guidance and an on-demand command, not a resident service.
Respect [installation versus adoption](../../../docs/patterns/install-vs-adopt-boundary.md),
[version skew](../../../docs/patterns/service-contract-evolution.md) and
[suite invariants](../../../docs/INVARIANTS.md). Installing a tool does not
activate repository policy or authorize an agent launch.

## Request

Specify the module-development plugin using lessons from a stateful
dispatch simulation. Use `agent-modules` for the plugin and command, and
`.copilot-extensions/modules/config.yaml` to locate the modules root.

## Scope Approvals

Design and acceptance examples. No implementation, marketplace entry,
installation, reviewer configuration, deployment or live workload.

## Plan

### Phase 1 - Specify the plugin
- [x] Define [repository and command contracts](contract.md), including opt-in, invalid inputs, isolated adoption and failure handling.
- [x] Specify [simulation, qualification and composition](simulation.md) independently of language and host.
- [x] Trace observable decisions through [synthetic acceptance scenarios](scenarios.md).

### Phase 2 - Proposed implementation sequence
- [ ] Prove read-only discovery, deterministic projection and rejection of invalid configurations.
- [ ] Exercise bounded adoption, fresh and incremental builds and restart with a test host.
- [ ] Qualify two independent language profiles and a multi-version application against simulated peers.

## Validation Plan

- [ ] Run [R1-R4](scenarios.md#repository), [B1-B4](scenarios.md#builder), [S1-S5](scenarios.md#simulation) and [A1-A4](scenarios.md#assembly) as independent controls when implemented.
- [ ] Compare cold and batched throughput, repeatability, isolation failures, cost per qualified change and escaped defects. Report missing coverage explicitly.

## Proposal

Start with a queue decision module and an application that commits its
intents. Prove a lost reply cannot duplicate work before adding more agent
hosts or language profiles. Keep the command usable for discovery and
contract inspection without provisioning an execution venue.

## Journal

### 2027-01-01 - Specification

Defined v1 as a proposal. The scenarios are expected outcomes, not results
from an installed command.
