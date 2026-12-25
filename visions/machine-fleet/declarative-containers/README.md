# Declarative Fleet Containers - Vision

- **Subject:** Knowledge-repo-declared container roles, license-clean OCI runtimes, and uniform Gateway/Vault federation across interactive and headless operator machines.
- **Scope:** leaf (child of [machine-fleet](../README.md))
- **Status:** Active
- **Last revised:** 2026-12-17
- **Reality docs:** [fleet-manager](../../../fleet-manager/README.md),
  [declarative fleet containers pattern](../../../docs/patterns/declarative-fleet-containers.md)

## Purpose & Intent

An operator should be able to declare their entire fleet layout — which
machines run which suite service roles and which arbitrary persistent
containers should exist — in one versioned, Kubernetes-style manifest inside
their private knowledge repository. Adding a supported service or updating an
image lock should converge the target machines automatically through
`fleet-manager` and the selected deployment manager (Komodo/Periphery) once
the change clears review and standing admission policy, without manual host
builds or per-host scripts.

Containers across this fleet use a license-clean OCI runtime (rootless Podman
and Compose over a Docker-compatible socket) rather than proprietary Docker
Engine or Docker Desktop, spanning both Linux cloud development hosts and
WSL-backed Windows development boxes under one consistent contract.

## Concepts & Components

- **Knowledge-repo fleet manifest:** a single reviewed desired-state document
  expressing fleet topology, machine capabilities, service role assignments,
  persistent containers, and host-side user-space federation policy.
- **Controller reconciler:** `fleet-manager` on the controller host compiles
  the reviewed manifest against the verified suite release, stages Gateway
  policy safely, and converges declared container stacks through Komodo Core
  and Periphery agents across admitted machines.
- **User-interactive vs. non-interactive machines:**
  - *User-interactive machines* (developer desktops and laptops) hold operator
    authentication, run the delegated Entra application token pump into private
    headless hosts over SSH, and host `agent-vault` credential relays.
  - *Non-interactive machines and containers* (headless Linux hosts, worker
    nodes, and every service container) hold no long-lived user credentials;
    they obtain short-lived scoped tokens on demand through the `agent-vault`
    Gateway client.
- **Uniform container-to-Gateway reachability:** co-located containers reach
  the Gateway over a private internal container network; containers on remote
  headless hosts and WSL machines reach the Gateway through a host-owned
  authenticated Gateway conduit fed by pumped delegated tokens or machine
  proofs. Every container image speaks the same Gateway and `agent-vault`
  client contract with zero topology-specific code.
- **Consistent app/service naming:** each capability shares one domain name
  across its user-space client application and its containerized fleet service,
  while Copilot plugins remain prose and thin script carriers.

## Features

### kubernetes-style-fleet-manifest

The knowledge repository declares named machines, service role placements
(such as Gateway, pull-requests, dispatch, index, and chat), arbitrary
persistent containers, and user-space federation policy in one declarative
schema. `fleet-manager` validates capacity, protocol compatibility, and
standing admission policy before any host mutation occurs.

### license-clean-oci-mixed-fleet

Every container-hosting machine runs rootless Podman with Compose support
exposed through a Docker-compatible socket for Komodo Periphery. Linux hosts
supervise rootless Podman and Periphery natively; Windows machines expose
their WSL environment as a distinct logical machine backed by a Windows-side
cold-boot supervisor so persistent container placement survives reboots
without an interactive logon.

### interactive-and-headless-auth-split

User-interactive machines supply operator authentication and run redundant
`agent-vault` credential relays plus outbound delegated token pumps into the
private host subnet. Non-interactive machines and every container carry an
`agent-vault` Gateway client to fetch short-lived, scope-bound credentials on
demand without copying long-lived secrets onto headless hosts or into
container definitions.

### uniform-container-gateway-reach

Containers never expose unauthenticated LAN ports and never hardcode how
their host reaches the Gateway. On the controller host, containers attach to
an isolated internal container network; on remote hosts and WSL machines, a
host-owned authenticated Gateway conduit forwards verified TLS traffic to the
central Gateway using the host's pumped token or enrolled machine proof.

### ergonomic-container-trust-posture

Until dedicated untrusted worker-pool sandboxes are introduced, fleet service
containers exist for tidiness, dependency and state isolation, and declarative
ergonomics rather than hostile multi-tenant containment. The security boundary
is that every machine belongs to the single operator and is gated by
operator-owned authentication. Even under this posture, plaintext secrets
never enter Git, deployment-manager databases, static container environment
variables, or diagnostic logs.

### uniform-user-space-federation

User-space host applications (`agent-vault`, `agent-pull-requests`,
`agent-dispatch`, `agent-index`, `agent-chat`) share one consistent Gateway
federation configuration envelope projected by the host update and machine-state
pipeline, including declarative selection of optional installation profiles
(such as the Vault federated-relay profile) during ordinary updates.

## Behaviors

### reviewed-intent-and-safe-rollout

Reconciliation consumes only an exact reviewed knowledge-repository revision
paired with a verified suite release carrying immutable image digests.
Candidate Gateway routes stage before serving cutover, predecessors drain and
fence cleanly, failed transitions preserve per-service last-known-good state,
and removing a declaration never destroys persistent data volumes.

### bootstrap-ring-independence

Host OS/WSL lifetime, SSH reachability, Podman, Gateway, Komodo Core/Mongo,
and Periphery enrollment belong to one irreducible host-native bootstrap ring
that `fleet-manager` can inspect and recover even while the Gateway or Vault
relays are down.

## Non-Goals / Boundaries

- No dependency on proprietary Docker Engine or Docker Desktop licensing.
- No plaintext secrets committed in knowledge manifests, stored in Komodo
  databases, or baked into static container environments.
- No treating containers as untrusted multi-tenant sandboxes prior to explicit
  isolated worker-pool design.
- No silent fallback from central federated authority (such as central task
  dispatch) into local standalone queues on outage.
- No tool or service implementation source inside `plugins/`.

## See Also

- Parent: [machine fleet](../README.md)
- Siblings: [Declarative Fleet Gateway](../gateway/README.md),
  [Composable Fleet Loadouts](../loadouts/README.md)
- Related visions: [Vault Service](../../vault/README.md),
  [Plugin Service Model](../../plugin-services/README.md)
- Patterns: [declarative-fleet-containers](../../../docs/patterns/declarative-fleet-containers.md),
  [standalone-service-layout](../../../docs/patterns/standalone-service-layout.md)
