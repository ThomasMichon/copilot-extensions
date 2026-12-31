# Sub-Effort E — Filtered ADO Discovery to `serve-master` Composition (`Slice 2C`)

Back to [master effort](../README.md).

## Owned Scope
- `services/pr/src/agent_pull_requests_service/repository_config.py`, `local_config.py`
- `plugins/agent-pull-requests/src/agent_pull_requests/watch_observer.py`, `repository_projection.py`, `repository_reviewer.py`, `protocol_base.py`
- `plugins/agent-dispatch/src/agent_dispatch/producers/pr_service_reviewer_evaluator.py`
- Targeted unit/integration tests across `services/pr`, `plugins/agent-pull-requests`, and `plugins/agent-dispatch`

## Predecessors
- None (Wave 1 — immediately parallelizable; directly unblocks full declarative ADO `global:pr-reviewer` shadow rollout).

## Tasks
- [ ] Add explicit opt-in `population_filter` per-repository config on `repository-local/v1` (admitted only for `provider: "azure-devops"`), selecting population qualification BEFORE the legacy `pr-watch inventory` GitHub/Gitea provider gate and qualifying BOTH `providers_v3` + `filter-acquisition/v2` AND the ADO snapshot contract.
- [ ] Reject filters compiling to `[None]` (unfiltered full-repository scan) on large ADO repositories.
- [ ] Preserve `query_rotation` (`offset/v1`) cursors per `(target, filter_revision)` across cycles, include only `match is True` (never `"unknown"`), and never infer departure from partial or rotated-partial scans.
- [ ] Apply ADO `Retry-After` population cooldown to ADO snapshot reads as well (including `refresh-hint` and reconciliation) so a `200 Retry-After` never triggers a snapshot burst.
- [ ] Handle confirmed open-PR deselection cleanly: bound open-departure retention so assignment churn cannot fill the 400-row summary ring, ensure `refresh-hint` on a retained nonmember never restores membership, and update `pr_service_reviewer_evaluator` so confirmed deselection (distinct from partial/unknown coverage) cleanly settles active tasks.
- [ ] Enforce fail-closed `shadow_only` write fencing at the mutation boundary (blocking all five native ADO vote codes `-10/-5/0/+5/+10` even when an ambient `az` login or PAT exists).

## Non-Goals / Guardrails
- No silent downgrade from `providers_v3`; no change to existing GitHub/Gitea `repository-local/v1` behavior.

## Acceptance Gate
- Focused tests cover all six items above (including deny-by-construction test blocking all 5 vote codes including `0`, open-PR deselection without filling the 400-row ring, and cooldown propagation to snapshots); `mypy` (Linux & Windows) + `ruff` + CI green.
