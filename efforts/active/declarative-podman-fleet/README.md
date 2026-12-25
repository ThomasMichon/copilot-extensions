# Declarative Podman Fleet & Prose-Only Plugins

- **Slug:** `declarative-podman-fleet`
- **Repo:** copilot-extensions
- **Branch(es):** Reviewed vision/pattern/effort PR first, then independent per-sub-effort PRs against `dev`
- **Created:** 2026-12-17
- **Status:** Active
- **Vision:** [machine-fleet/declarative-containers](../../../visions/machine-fleet/declarative-containers/README.md),
  [plugin-services](../../../visions/plugin-services/README.md),
  [vault](../../../visions/vault/README.md)
- **Patterns:** [declarative-fleet-containers](../../../docs/patterns/declarative-fleet-containers.md),
  [standalone-service-layout](../../../docs/patterns/standalone-service-layout.md)

## Goal

Achieve Kubernetes-style declarative fleet configuration authored in a user's
knowledge repository, interpreted by `fleet-manager`, and reconciled via
Komodo/Periphery over license-clean rootless Podman across a mixed fleet of
headless Linux cloud hosts and interactive Windows/WSL machines — with
user-interactive vs. non-interactive auth separation, an `agent-vault` Gateway
client in every container, uniform Container-to-Gateway reachability, consistent
naming between containerized services and user-space peers, and prose/thin-script-only
`plugins/`.

## Guiding Intent

Compose and extend `fleet-manager`'s existing Komodo workload owner, Gateway
vault fetch, and loadout catalog rather than inventing a new scheduler. Keep
each existing service authority intact, standardize the Gateway federation
envelope across host apps, and migrate tool/service source out of `plugins/`
only after dual-layout update and rollback gates pass.

## Context

`fleet-manager` already ships `role_bindings.py`, `komodo_workload.py`,
`loadouts.py`, and Podman Quadlet generation in `gateway_role.py`, while
`services/{pr,dispatch,index,chat,ssh}` provide standalone service packages.
This effort closes the delta to the
[declarative-containers vision](../../../visions/machine-fleet/declarative-containers/README.md)
and [declarative-fleet-containers pattern](../../../docs/patterns/declarative-fleet-containers.md)
through six non-overlapping sub-efforts (`A`–`F`).

## Request

Operator direction (2026-12-17, public-safe verbatim summary):

- Declare service role-to-machine assignments and arbitrary persistent
  containers in `<knowledge-repo>/.copilot-extensions/fleet.yaml`; after a
  reviewed update, `fleet-manager` on the controller reconciles them via
  Komodo/Periphery onto target machines.
- Replace Docker with license-clean Podman (selected over `nerdctl` for Komodo
  Periphery Docker-REST compatibility) across mixed headless Linux and
  Windows/WSL machines.
- Separate user-interactive machines (supplying operator auth, pumping delegated
  Entra custom-app tokens into headless Linux hosts over SSH, and hosting
  `agent-vault` relays) from non-interactive hosts and containers (every
  container carries an `agent-vault` Gateway client to obtain tokens via
  Gateway).
- Until untrusted worker pools are introduced, treat containers as tidiness and
  ergonomics rather than hard security sandboxes; the security boundary is
  operator-owned machines gated by operator-owned auth (while keeping plaintext
  secrets out of Git, Komodo DB, static container env, and logs).
- Standardize user-space service Gateway federation config and naming between
  containerized services (`services/<domain>/`) and client peers
  (`apps/<domain>/`), and move all tool/service source out of `plugins/` so
  `plugins/` carries only Copilot prose and thin scripts.

## Participants

| Participant | Role in this effort | Reached via |
|---|---|---|
| Campaign owner | Vision/pattern alignment, sub-effort integration, PR stewardship | Managed `copilot-extensions` worktrees |
| Sub-effort workers (`A`–`F`) | Independent parallel execution of non-overlapping sub-efforts | `fleet-monitor` / `agent-dispatch` or parallel worktrees |
| Adopter | Private knowledge-repo manifest, release lock, and live rollout approval | Downstream private knowledge repository |

## Coordination

- **Dispatchable sub-efforts:** Each sub-effort (`A`–`F`) owns a disjoint code
  scope and explicit acceptance gate so `fleet-monitor` or parallel worktrees
  can work them concurrently. Parallelizable Wave 1: **A**, **B**, **D**, **E**;
  Wave 2: **C** (builds on A+B); Wave 3: **F** (source move last, after
  dual-layout updater proof).
- **Adjacent owners preserved:** Composes existing `linux-role-fleet`,
  `podman-runtime-and-image-sources`, and `vault-service` efforts without
  creating a competing scheduler, credential owner, or task authority.
- **Privacy:** Public artifacts stay generic; adopter-specific machine names,
  tenant IDs, and private rosters live in the adopter's knowledge repository.

## Plan

- [x] **Sub-Effort A — Fleet Manifest Compiler & Admission Diff:** Kubernetes-style `fleet.yaml` schema, deterministic YAML->JSON compiler, `fleet-manager plan`/`design` diff, and standing-policy admission (`#16694`) — see [sub-efforts/a-fleet-manifest-compiler.md](sub-efforts/a-fleet-manifest-compiler.md).
- [x] **Sub-Effort B — Rootless Podman + Komodo Workload & Mixed-Fleet Substrate:** Podman-aware `komodo_workload.py` verifier, multi-container/config-mount/dependency support, bootstrap-ring Quadlets, and Windows `<host>-wsl` cold-boot keeper (`#16702`) — see [sub-efforts/b-podman-komodo-workload.md](sub-efforts/b-podman-komodo-workload.md).
- [x] **Sub-Effort C — OCI Suite Release & Controller Reconciler:** Podman/Buildah OCI builds + GHCR `@sha256` digests + signed `suite-release.json` (`#16725`, `#16871`, `#16873`, `#16885`, `#16890`), plus native live Komodo reconciler, timer renderer, Gateway PKI/policy bootstrap, worker Periphery enrollment, and workstation opt-in CLIs — see [sub-efforts/c-oci-release-and-reconciler.md](sub-efforts/c-oci-release-and-reconciler.md).
- [x] **Sub-Effort D — Container-to-Gateway Reachability, Per-Container Vault Client & User-Space Federation:** Controller internal Podman network + remote host-owned Gateway conduit, uniform `agent-vault` / `fleet-manager` Gateway token client, `service-federation/v1` envelope, and `worktree-manager` declarative `runtimeProfile` update hook (`#16695`) — see [sub-efforts/d-container-gateway-and-vault-client.md](sub-efforts/d-container-gateway-and-vault-client.md).
- [x] **Sub-Effort E — Filtered ADO Discovery to `serve-master` Composition (`Slice 2C`):** Opt-in filtered-population inventory driver for `azure-devops` in `services/pr` (`#16697`) — see [sub-efforts/e-ado-filtered-pr-master.md](sub-efforts/e-ado-filtered-pr-master.md).
- [ ] **Sub-Effort F — Dual-Layout Updater & Prose-Only `plugins/` Migration:** Phase 1 dual-layout explicit setup/update materializer and driver landed (`#16726`); Phase 2 drains remaining tool/service Python source out of `plugins/` into `apps/<domain>/` and `services/<domain>/` — see [sub-efforts/f-prose-only-plugins-migration.md](sub-efforts/f-prose-only-plugins-migration.md).

## Validation Plan

- [x] **Wave 1 (A, B, D, E):** Unit/contract suites + rubber-duck review; rootless Podman + Komodo readback qualified on multi-node Linux hosts; container Gateway Vault client proven end-to-end; ADO filtered `serve-master` proven with fail-closed `shadow_only`.
- [x] **Wave 2–3 (C):** Signed `@sha256` OCI digests + `suite-release.json` published to GHCR via `publish-suite-oci.yml`; live multi-node rootless Podman fleet + unified `fleet-gateway` + autonomous 5m Komodo reconciler verified.
- [ ] **Wave 4 (Turnkey Assembly & F Phase 2):** Native `fleet-manager` assembly/opt-in CLIs + `assembling-declarative-fleet` skill landed, live hosts migrated off host-local glue, and Sub-Effort F Phase 2 `plugins/` source drain validated across Windows and Linux.

## Journal

- **2026-12-17:** Created canonical vision, prescriptive pattern, and 6 independently dispatchable sub-efforts (`A`–`F`).
- **2026-12-18–19:** Landed and promoted Sub-Efforts A–E and F Phase 1 (`#16685`–`#16890`), published signed GHCR OCI releases, and verified live 2-node rootless Podman + Komodo + unified `fleet-gateway` + workstation federation; productized remaining assembly/reconcile/opt-in flows into native `fleet-manager` CLIs and the `assembling-declarative-fleet` skill.
