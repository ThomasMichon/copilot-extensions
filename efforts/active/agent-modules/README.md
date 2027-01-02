# Specification-driven module development

## Goal

Implement `agent-modules` as a guidance-first plugin. Teach agents to set
up a repository, define and validate pure modules, drive isolated builds
and assess the results. Keep substantial fixtures outside the plugin.

- **Slug:** `agent-modules`
- **Repo:** copilot-extensions
- **Branch(es):** independent reviewed changes to `dev`, normal promotion to `main`
- **Created:** 2027-01-01
- **Status:** Active
- **Vision:** [Bounded development](../../../visions/plugins/agent-modules/README.md#bounded-development) and [independent qualification](../../../visions/plugins/agent-modules/README.md#independent-qualification)
- **Umbrella issue:** [#18093](https://github.com/ThomasMichon/copilot-extensions/issues/18093) (specification)
- **Sub-issues:** [#18097](https://github.com/ThomasMichon/copilot-extensions/issues/18097) (guidance payload)

## Guiding Intent

Make a fresh implementation a test of the specification. Keep three
decisions independent: what an agent sees while developing, what a PR
reviewer examines, and whether a particular output satisfies its contract.

## Participants

| Participant | Role in this effort | Reached via |
|---|---|---|
| Proposal owner | Specification and review follow-through | #18093 and its PR |
| Plugin author | Guidance, examples, registration and qualification | #18097 and its PR |
| Maintainers | Review portability and ownership boundaries | Repository review process |

## Coordination

- **Topology:** Specification #18094 followed by a separate guidance PR.
- **Host (owns PRs):** Plugin author for the guidance payload.
- **Delegates:** None. Agent hosting and workspace providers retain their own contracts.
- **Handoff:** Use the contract and scenario IDs below. Keep adopter setup separate from publication.

## Context

Follow [harness guidance](../../../visions/harness-guidance/README.md)
and the [delivery layout](../../../docs/patterns/standalone-service-layout.md).
`plugins/agent-modules/` contains plugin metadata, rules, skills,
references, templates, agent guidance and at most small helper scripts.
There is no required `agent-modules` executable or daemon. Any substantial
reusable fixture belongs under `apps/` or `services/`, delivered by the
suite installer under the [application footprint model](../../../visions/installer/application-footprints/README.md).
Respect [installation versus adoption](../../../docs/patterns/install-vs-adopt-boundary.md),
[version skew](../../../docs/patterns/service-contract-evolution.md) and
[suite invariants](../../../docs/INVARIANTS.md). Installing a tool does not
activate repository policy or authorize an agent launch.

## Request

Specify the module-development plugin using lessons from a stateful
dispatch simulation. Use `agent-modules` for the plugin and
`.copilot-extensions/modules/config.yaml` to locate the modules root.
Prioritize actionable guidance over tools. Limit helpers and leave
application and service installation to the suite.

## Scope Approvals

The design request covered the proposal. The implementation request adds
the six guidance workflows, marketplace registration, promotion and a
pilot exercise. No new runtime, service or automatic reviewer configuration.

## Plan

### Phase 1 - Specify the plugin
- [x] Define the [guidance surfaces and worked procedures](guidance.md) for setup, definition, validation, driving and composition.
- [x] Define the [repository contract](contract.md), including opt-in, invalid inputs, isolated adoption and failure handling.
- [x] Specify [simulation, qualification and composition](simulation.md) independently of language and host.
- [x] Trace observable decisions through [synthetic acceptance scenarios](scenarios.md).

### Phase 2 - Guidance payload
- [x] Implement the [skills and templates](../../../plugins/agent-modules/README.md) without a new application or service; [check discovery and routing](journal/2027/01.01-payload.md).

### Phase 3 - Further qualification
- [ ] Prove read-only discovery, deterministic projection and rejection of invalid configurations with existing tools.
- [ ] Exercise bounded adoption, fresh and incremental builds and restart with a test host.
- [ ] Qualify two independent language profiles and a multi-version application against simulated peers.

## Validation Plan

- [ ] Test [guidance routing and footprint](guidance.md#acceptance) in a fresh repository, including missing tooling and near misses.
- [ ] Run [R1-R4](scenarios.md#repository), [B1-B4](scenarios.md#builder), [S1-S5](scenarios.md#simulation) and [A1-A4](scenarios.md#assembly) as independent controls when implemented.
- [ ] Compare cold and batched throughput, repeatability, isolation failures, cost per qualified change and escaped defects. Report missing coverage explicitly.

## Proposal

Start with a queue decision module and an application that commits its
intents. Prove a lost reply cannot duplicate work before adding more agent
hosts or language profiles. An agent should be able to plan the module
and examine its contract without provisioning an execution venue.

## Journal

- [2027-01-01 - Guidance payload and initial checks](journal/2027/01.01-payload.md)
- [2027-01-01 - Guidance-first specification](journal/2027/01.01-specification.md)
