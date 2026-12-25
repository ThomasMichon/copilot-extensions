# Pattern: declarative-fleet-containers

**Serves:** *Vision machine-fleet/declarative-containers*, *Vision machine-fleet/gateway*, *Vision vault* §Features/`explicitly-trusted-federation`.
**Exemplars:** `fleet-manager` (`komodo_workload.py`, `komodo_roles.py`, `loadouts.py`, `gateway_ssh/gateway_role.py`), `services/dispatch/`, `services/pr/`, `services/chat/`.

## Problem

Adopting a new suite service across a mixed fleet of headless Linux cloud hosts
(CDEs) and interactive Windows/WSL development boxes (MDBs) currently requires
imperative host builds, per-service SSH port forwards, hand-written container
configs, and manual Vault relay setup. At the same time:

1. Proprietary Docker Desktop / Docker Engine licensing rules out Docker as the
   fleet's container runtime.
2. User-interactive machines hold operator authentication, whereas headless
   Linux hosts and containers cannot run interactive logins and need a uniform
   way to reach the Gateway and obtain short-lived tokens.
3. User-space clients (`agent-vault`, `agent-pull-requests`, `agent-dispatch`,
   `agent-index`, `agent-chat`) each evolved ad-hoc federation configs and
   installation-profile switches.

## Standard approach

### 1. Kubernetes-style declarative manifest in the knowledge repository

Declare fleet desired state in `<knowledge-repo>/.copilot-extensions/fleet.yaml`
(`apiVersion: fleet.copilot-extensions.dev/v1`), compiled deterministically to
canonical JSON for `fleet-manager`'s strict validator:

- **`kind: Fleet`**: controller host, Komodo substrate ref, and pinned
  `suite-release.lock.json` (immutable `apps/*` versions + `services/*`
  `@sha256:...` OCI digests).
- **`kind: Machine`**: logical machine identity (`<host>` vs `<host>-wsl`),
  role class (`user-interactive` vs `non-interactive`), OCI runtime
  (`podman-rootless-systemd`, `podman-wsl`, `none`), Periphery enrollment ref,
  and CPU/RAM/disk capacity grid.
- **`kind: ServiceDeployment`**: assigns a suite service template from
  `services/<domain>/loadout-template.json` to named target machine(s), with
  typed non-secret config, Gateway `slot`/`pathPrefix`, `vault://` secret
  references, persistent volume retention policy (`preserve-on-delete`),
  `storageGenerationPolicy` (e.g., `fresh-root-required`), and resource limits.
- **`kind: PersistentContainer`**: operator-defined arbitrary persistent
  containers pinned by immutable `@sha256:...` digest under an approved
  unprivileged policy class (privileged options, host-sensitive mounts, and new
  external exposures require separate explicit admission).
- **`kind: HostFederation`**: role/machine-matched user-space policy consumed
  by `worktree-manager` / `agent-machines` during ordinary updates (declaring
  `agent-vault` `runtimeProfile: ssh-federated-relay`, persistent task
  enablement, relay grants, and client Gateway paths).

Reconciliation consumes **only** an exact reviewed knowledge-repo revision
paired with a verified `suite-release.json` — never a dirty checkout.

### 2. License-clean OCI runtime: Rootless Podman + Compose v2 + Komodo Periphery

- **Select Rootless Podman + Compose v2 (`docker-compose` v2 binary) over
  `podman.sock`**, not Docker Engine/Desktop and not `nerdctl`/`containerd`:
  Komodo Periphery talks the Docker Engine REST API (`bollard`) and invokes
  Compose v2; `containerd`/`nerdctl` is gRPC-only without a native Docker REST
  socket, whereas Podman exposes a native Docker-compatible `podman.sock`.
- **Qualify Podman readback explicitly:** `docker_connected: true` does not
  prove workload compatibility. Podman differs from Docker on `NanoCpus`
  (populated only with explicit CPU period settings), volume inspect fields,
  UID mapping, and SELinux labels. Use a Podman-aware verifier in
  `komodo_workload.py` rather than relaxing custody checks.
- **Mixed Linux CDE and Windows MDB-WSL lifecycle:**
  - *Linux CDEs:* Dedicated rootless Podman user (`loginctl enable-linger`),
    Podman Quadlets for the host-native bootstrap ring (Gateway, Komodo
    Core/Mongo, Periphery), and rootless `komodo-periphery` pointed at that
    user's `podman.sock`.
  - *Windows MDBs (`<host>-wsl`):* Addressed as a distinct logical machine.
    Because WSL2 `systemd` exits when no Windows client holds the distro open,
    an MDB-WSL host is eligible for persistent container placement **only**
    when a Windows-side Scheduled Task keeper proves cold-boot recovery without
    interactive logon.

### 3. Interactive vs. non-interactive auth and Container-to-Gateway reachability

- **User-interactive machines** (developer desktops/laptops) hold interactive
  provider auth (`gh`, `az`, WAM/GCM), run the custom Entra app token pump over
  SSH into headless Linux hosts (enabling private-subnet calls to the Gateway),
  and host redundant `agent-vault` `federated-relay` credential custodians.
- **Non-interactive machines and every container** hold no long-lived operator
  credentials. Every service container ships/mounts the **`agent-vault` Gateway
  client** (`fleet-manager` + `agent-vault` client CLI) to request short-lived,
  scope-bound tokens on demand through the Gateway.
- **Uniform Container-to-Gateway reachability (zero topology-specific code in
  container images):**
  - *Controller host (co-located containers):* Attach to a dedicated internal
    Podman network (`fleet-gateway-internal`) reaching `https://fleet-gateway:8787`
    with verified TLS and pinned `gateway-ca.pem`.
  - *Remote headless hosts (worker CDEs):* A host-native Gateway conduit daemon
    uses the host's user-pumped Entra custom-app token (or enrolled machine
    proof) to maintain an authenticated private-subnet channel to the central
    Gateway and exposes a host-private read-only Unix socket + `gateway-conduit.json`
    mounted into each local container.
  - *MDB-WSL hosts:* The Windows host's persistent `PrivateGatewaySshMesh`
    forwards the single multiplexed Gateway `:8787` endpoint into WSL, where
    the local conduit exposes the identical socket + `gateway-conduit.json`
    mount into WSL containers.
  - Inside every container, `GATEWAY_ORIGIN`, `GATEWAY_CA`, and the mounted
    conduit look identical regardless of which machine hosts the container.

### 4. Trust boundary and secret hygiene

Until dedicated untrusted worker-pool sandboxes are designed, fleet containers
are for **tidiness, dependency/state isolation, and declarative ergonomics**,
not hostile multi-tenant sandboxing. The real trust boundary is that every
machine belongs to the single operator and is gated by operator-owned
authentication.

Even under this ergonomics posture:
- Plaintext secrets **never** enter Git, Komodo MongoDB, Stack `environment` /
  `.env` files, inspectable container environment variables, or Gateway logs.
- Forge/API tokens are fetched short-lived on demand via the container's
  `agent-vault` Gateway client (`credential_command`), never mounted as static
  long-lived tokens.
- Keep `agent-vault` custodians and operator signing keys outside the managed
  Podman engine's socket ownership.

### 5. Uniform user-space service federation envelope

All host-side apps (`agent-vault`, `agent-pull-requests`, `agent-dispatch`,
`agent-index`, `agent-chat`) read a consistent projected envelope
(`~/.copilot-extensions/federation/<domain>.json`, schema
`copilot-extensions.service-federation/v1`) carrying `mode`, `gateway`
(`origin`, `conduit_file`, `ca_file`, `slot`, `path_prefix` — all multiplexed
over the single `:8787` Gateway), `auth`, and fail-closed `on_unavailable`
policy, while preserving each service's distinct semantics:

- `agent-vault`: installation profile (`ssh-federated-relay`), persistent
  Scheduled Task enablement, and relay grants remain three explicit gates; the
  update driver (`worktree-manager`) reads the declared `runtimeProfile` during
  the canonical update transaction so profile selection never conflicts with
  Source-managed activation.
- `agent-pull-requests`: reads through Gateway, writes directly to forges using
  host credentials, and emits an asynchronous `202 refresh-hint` (retrying the
  hint independently, never retrying a confirmed forge write).
- `agent-dispatch`: central review labels bind strictly to the central
  coordinator and pause on outage rather than falling back to local `tasks.db`.

### 6. Safe rollout and bootstrap-ring invariants

1. **Irreducible bootstrap ring:** OS/WSL lifetime, SSH + pinned trust,
   Podman, Gateway, Komodo Core/Mongo, and Periphery enrollment have one
   host-native owner recoverable even when Gateway and Vault relays are down.
2. **Candidate-only Gateway staging:** Stage candidate Gateway policy first,
   converge and verify the exact container generation, then flip the serving
   route, drain, and fence the predecessor. Preserve independent per-service
   `last-known-good` state.
3. **Serialized Komodo convergence:** Komodo 2.3.4 lacks conditional
   Stack-write fencing; serialize by physical resource, disable competing
   Komodo auto-updates, record `OperationIntent` + `TargetReceipt` in
   `NodeJournal`, and recover in-flight operations after timeout before
   retrying. Unreachable is not absent; deleting YAML never deletes volumes.

## See Also

- Vision: [`visions/machine-fleet/declarative-containers/`](../../visions/machine-fleet/declarative-containers/README.md)
- Layout & naming: [`standalone-service-layout.md`](standalone-service-layout.md)
- Gateway routing: [`visions/machine-fleet/gateway/`](../../visions/machine-fleet/gateway/README.md)
- Vault authority: [`visions/vault/`](../../visions/vault/README.md)
