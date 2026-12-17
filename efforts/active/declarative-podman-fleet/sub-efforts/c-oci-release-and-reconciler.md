# Sub-Effort C — OCI Suite Release Pipeline & Controller Reconciler

Back to [master effort](../README.md).

## Owned Scope
- `.github/workflows/` (OCI image build & `suite-release.json` publication alongside `validate-and-promote`)
- `services/*/Containerfile` + `services/*/service-contract.json`
- `fleet-manager/src/fleet_manager/reconciler.py` (new) + `fleet-manager/src/fleet_manager/__main__.py` (`reconcile` verb)
- `fleet-manager/tests/test_reconciler.py`

## Predecessors
- Requires Sub-Effort A (manifest compiler & admission) and Sub-Effort B (Podman-aware `KomodoWorkloadOwner`).

## Tasks
- [ ] Add standardized `Containerfile` and `service-contract.json` to each `services/<domain>/` (`dispatch`, `pr`, `index`, `chat`, `ssh`, `gateway`), built with Podman/Buildah and published by immutable `@sha256:...` digest to GHCR during release promotion.
- [ ] Emit a signed `suite-release.json` tying together promoted host application wheel versions (resolved from their active source locations until Wave 3 moves them to `apps/<domain>/`), `services/*` `@sha256` digests, and compatible protocol versions.
- [ ] Implement `fleet-manager reconcile` controller loop (watching reviewed `<knowledge-repo>` git revisions + `suite-release.lock.json`):
  1. Run `plan` + `design` + standing-policy admission (fail-closed on any unapproved elevated delta or capacity breach).
  2. Stage **candidate-only** Gateway routes/grants first (`AF-06`).
  3. Serialize Komodo stack convergence per physical resource (disabling Komodo auto-update), recording `OperationIntent` + `TargetReceipt` in `NodeJournal` and recovering timed-out operations before retrying.
  4. Flip serving Gateway route only after candidate readiness and state compatibility pass; drain and fence predecessor while preserving per-service `last-known-good`.
  5. Treat unreachable hosts as unknown (never absent) and manifest deletion as stop/unroute only (never deleting persistent volumes).

## Non-Goals / Guardrails
- No whole-machine creation/deletion; no fleet-wide atomic rollback that disrupts healthy sibling services.

## Acceptance Gate
- Canary deployment of one stateless service from reviewed manifest + verified `suite-release.json`, plus simulated Komodo timeout recovery and failed-candidate route-rollback tests; CI green.
