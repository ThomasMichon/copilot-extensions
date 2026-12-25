# Sub-Effort D — Container-to-Gateway Reachability, Per-Container Vault Client & User-Space Federation

Back to [master effort](../README.md).

## Owned Scope
- `fleet-manager/src/fleet_manager/container_conduit.py` (new) — host-owned authenticated Gateway conduit for remote CDEs (consuming user-pumped Entra custom-app tokens over SSH) and MDB-WSL (`PrivateGatewaySshMesh`)
- `plugins/agent-vault/` (lightweight per-container `agent-vault` Gateway client entrypoint + declarative `runtimeProfile` / `windows_scheduled_task` policy)
- `worktree-manager/` (update-transaction consumption of `HostFederation.vault.runtimeProfile`, eliminating Source-identity conflict on `ssh-federated-relay`)
- `libs/configuration-layers/` + host apps (`agent-pull-requests`, `agent-dispatch`, `agent-index`, `agent-chat`) for `copilot-extensions.service-federation/v1` envelope projection

## Predecessors
- None (Wave 1 — immediately parallelizable; coordinates with `vault-service` #8729).

## Tasks
- [ ] Design & implement uniform Container-to-Gateway reachability:
  - Co-located containers on the controller host reach `https://fleet-gateway:8787` over an internal Podman network with pinned `gateway-ca.pem`.
  - Remote headless hosts run a host-native Gateway conduit daemon authenticated with the user-pumped Entra token (or machine proof) and expose a read-only private Unix socket + `gateway-conduit.json` mounted into local containers.
  - MDB-WSL hosts bridge the Windows `PrivateGatewaySshMesh` `:8787` forward into the identical WSL conduit socket + `gateway-conduit.json`.
- [ ] Package a lightweight per-container `agent-vault` Gateway client (`agent-vault gateway-token` / `credential_command`) supporting multi-controller failover in a single `/vault/token-fetch` call and real `token_expires_at` propagation, included in every `services/*` base image.
- [ ] Teach `worktree-manager`'s canonical update transaction to read declared `runtimeProfile` (`ssh-federated-relay`) and `windows_scheduled_task` policy so `agent-vault` builds and activates its federated-relay dependencies cleanly on user-interactive relay hosts.
- [ ] Define and project the uniform `copilot-extensions.service-federation/v1` envelope (`~/.copilot-extensions/federation/<domain>.json`) over the single `:8787` Gateway, keeping each service's fail-closed semantics intact (e.g., central `agent-dispatch` never falls back to local `tasks.db`; `agent-pull-requests` retries `202 refresh-hint` independently of forge writes).

## Non-Goals / Guardrails
- Never expose unauthenticated backend ports off loopback; never store long-lived operator tokens inside container images or mounts.

## Acceptance Gate
- Integration tests prove identical container `agent-vault` client behavior over controller internal network, remote CDE Entra-token conduit, and MDB-WSL conduit; Source-managed `agent-vault` `ssh-federated-relay` update succeeds cleanly on Windows; CI green.
