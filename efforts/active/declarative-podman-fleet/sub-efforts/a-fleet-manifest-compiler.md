# Sub-Effort A — Fleet Manifest Compiler & Standing-Policy Admission

Back to [master effort](../README.md).

## Owned Scope
- `fleet-manager/src/fleet_manager/manifest_compiler.py` (new) + `fleet-manager/src/fleet_manager/__main__.py` (`compile`, `plan`, `design` YAML support)
- `fleet-manager/src/fleet_manager/admission_policy.py` (new)
- `fleet-manager/src/fleet_manager/loadout_templates.py` (register built-in templates for `gateway`, `dispatch`, `pull-requests`, `index`, `chat`, `ssh`)
- `fleet-manager/tests/test_manifest_compiler.py`, `test_admission_policy.py`

## Predecessors
- None (Wave 1 — immediately parallelizable).

## Tasks
- [ ] Define `apiVersion: fleet.copilot-extensions.dev/v1` multi-document YAML schema (`Fleet`, `Machine`, `ServiceDeployment`, `PersistentContainer`, `HostFederation`) with strict unknown-key rejection and duplicate-key checks.
- [ ] Implement deterministic YAML -> canonical JSON compilation feeding existing `fleet-manager` `plan()` and `design()` capacity/resource-grid checks without mutating any host.
- [ ] Add built-in `loadout-template` entries for `services/gateway`, `services/dispatch`, `services/pr` (`pull-requests`), `services/index`, `services/chat`, and `services/ssh` alongside `actions.arc`.
- [ ] Implement standing-policy admission diff classifying each change as `admitted-standing` (known unprivileged template + approved grants) vs. `requires-explicit-approval` (privileged flag, host-sensitive mount, new external exposure, new credential/write grant, or volume deletion) and refusing dirty checkouts.

## Non-Goals / Guardrails
- Read-only compilation, diffing, and admission only; zero SSH/Komodo/host mutations.
- Never accept plaintext secrets in YAML (`vault://` logical references only).

## Acceptance Gate
- Unit tests cover valid/invalid multi-doc manifests, unknown/duplicate fields, capacity overrun rejection, dirty-revision refusal, and standing vs. elevated admission classification; `mypy` + `ruff` + CI green.
