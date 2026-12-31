# Sub-Effort B — Rootless Podman + Komodo Workload & Mixed-Fleet Substrate

Back to [master effort](../README.md).

## Owned Scope
- `fleet-manager/src/fleet_manager/komodo_workload.py`, `komodo_roles.py`, `komodo_profile.py`, `komodo_health.py`
- `fleet-manager/src/fleet_manager/podman_verifier.py` (new)
- `fleet-manager/src/fleet_manager/wsl_podman_keeper.py` (new)
- `fleet-manager/tests/test_komodo_podman_workload.py`, `test_wsl_podman_keeper.py`

## Predecessors
- None (Wave 1 — immediately parallelizable; coordinates with `podman-runtime-and-image-sources` #11386).

## Tasks
- [ ] Add Podman-aware inspect/readback verification for Komodo 2.3.4 over rootless `podman.sock` + Compose v2 (`docker compose` binary pointed at the same Podman socket/storage), explicitly handling Podman `NanoCpus` CPU-period semantics, `volume_identity`, UID mapping, and SELinux labels without relaxing custody checks.
- [ ] Extend `KomodoWorkloadSelection` beyond single-container/two-volume/`depends_on == ()` limits to support: bounded multi-container stacks, declared `depends_on`, read-only rendered non-secret config mounts, and `retention: preserve-on-delete` volume metadata.
- [ ] Extend `gateway_role.py`'s Podman Quadlet generator (`render_podman_quadlet`) to cover the irreducible host-native bootstrap ring (Gateway, Komodo Core/Mongo, rootless Periphery) with `loginctl enable-linger` and recovery when Gateway is down.
- [ ] Implement a Windows-side headless Scheduled Task WSL keeper (`wsl_podman_keeper`) so `<host>-wsl` logical machines keep rootless Podman + Periphery alive across cold reboots without interactive logon, with explicit eligibility gating (`requiresColdBootKeeper`).

## Non-Goals / Guardrails
- No Docker Engine / Docker Desktop dependency and no `nerdctl`/containerd Komodo shim.
- Never place plaintext secrets in Komodo Stack `environment` or `.env`.

## Acceptance Gate
- Unit tests + real Linux rootless Podman + Komodo 2.3.4 readback qualification on one CDE and one `<host>-wsl` cold-reboot recovery proof; `mypy` + `ruff` + CI green.
