# Sub-Effort F — Dual-Layout Updater & Prose-Only `plugins/` Migration

Back to [master effort](../README.md).

## Owned Scope
- `tools/materialize_main.py` and its trusted-updater parity copy in `worktree-manager/`
- `worktree-manager/scripts/update_entry.py`
- Explicit standalone setup/update entrypoints (`install/*/bootstrap.{sh,ps1}`) and thin `PATH`-first plugin connectors (`plugins/*/scripts/*`)
- Progressive relocation of Python source from `plugins/agent-<domain>/src` -> `apps/<domain>/src` and `services/pr` -> `services/pull-requests`

## Predecessors
- Wave 3 — execute **last** after dual-layout upgrade/rollback gates pass (do not rename directories before updating the materializer and updater).

## Tasks
- [ ] Update both `tools/materialize_main.py` (replacing the narrow `agent-dispatch` exception with general `apps/<domain>` + `services/<domain>` support) and `worktree-manager/scripts/update_entry.py` (dual-layout lookup resolving both legacy `plugins/*/src` and new `apps/<domain>` during explicit setup/update flows).
- [ ] Remove any remaining hook or first-use self-provisioning and plugin-local `pyproject.toml` metadata lookups from plugin connectors (`plugins/*/scripts/*`): explicit setup/update runs strictly through `worktree-manager` or `install/<domain>/bootstrap.{sh,ps1}`, while plugin connectors resolve an installed runtime on `PATH` or fail fast with setup/update guidance.
- [ ] Prove clean install, existing binstub repair, upgrade, and rollback on both Windows and Linux without a sibling repo checkout under dual layout.
- [ ] Migrate tool/daemon Python source incrementally from `plugins/agent-<domain>/` into `apps/<domain>/` and align `services/pr/` -> `services/pull-requests/` (preserving distribution names, CLI entrypoints, and Gateway route IDs), leaving `plugins/<domain>/` strictly prose (`skills/`, `agents/`, `rules/`), `plugin.json`, `hooks.json`, and thin frontdoor scripts.
- [ ] Add a CI structure guard asserting `plugins/` contains zero `pyproject.toml` or runtime Python `src/` packages once migration completes.

## Non-Goals / Guardrails
- Never break marketplace plugin IDs (`agent-*@copilot-extensions`), published CLI binary names, or `install/<domain>/bootstrap.{sh,ps1}` URLs.

## Acceptance Gate
- Evaluated against [authoritative runtime replacement](../../../../visions/installer/README.md#authoritative-runtime-replacement): incoming runtime readiness plus complete current selection defines installation/update success, separate from best-effort predecessor retirement; automatic/manual classification, user state, and active session keepers are preserved, and the then-current generation is protected during cleanup.
- Clean-room install, update, binstub-repair, and rollback matrix passes on Windows and Linux with zero sibling checkouts; structure guard green in CI.
