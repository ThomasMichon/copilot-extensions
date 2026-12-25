# Composable 3-layer checklist, adaptive cadence and durable SQLite ledger

Use with [maintain-agent-infrastructure](../SKILL.md) and
[host_maintainer_ledger.py](../scripts/host_maintainer_ledger.py). This ledger
is durable state over existing owners; it is not a daemon, scheduler or grant
of authority.

## 1. Cross-worktree SQLite state home

Persist per-host maintenance state outside any single session or worktree:

- Default path: `~/.copilot-extensions/maintainer/<host>.sqlite3`
  (overrideable with `$HOST_MAINTAINER_LEDGER_DB` or `--db`).
- Uses stdlib `sqlite3` in WAL mode (`busy_timeout=5000`, `foreign_keys=ON`).
- Survives native context rollovers, session restarts and worktree handoffs.
- Tables: `schema_meta`, `charter`, `grants_holds`, `checks`, `check_runs`,
  `action_items` and `sweeps`.
- Render three strictly byte-capped Markdown views into the bound knowledge
  repo or effort home without letting prose grow unbounded:
  - `checkpoint.md` (`<2 KiB` default via `render checkpoint`)
  - `rolling-summary.md` (`<15 KiB` default via `render summary`)
  - `ledger.md` (newest-first sweep/run log via `render ledger`)

## 2. Composable 3-layer checklist

Compose host checks declaratively in order `base -> harness -> knowledge`:

1. **Layer 1 (`base`)**: [assets/checklist-base.json](../assets/checklist-base.json)
   — organization-neutral checks derived from configured plugins (`plugin_gate`)
   and target platform (`os_gate`: `all|windows|linux|wsl|macos`). Read-only
   detection is kept separate from grant-gated mutations (`mode`: `read-only`
   vs `grant-gated`).
2. **Layer 2 (`harness`)**: adopter harness addendum JSON (stateless, no
   personal hostnames or private paths) covering harness-level services and
   environments.
3. **Layer 3 (`knowledge`)**: operator's bound knowledge-repo addendum JSON
   covering private fleet services, gateway topology, container pods and
   operator-specific follow-through rules.

Sync layers idempotently by `check_id`:

```bash
python <skill-base>/scripts/host_maintainer_ledger.py --host <host> checks sync \
  --layer base:@<skill-base>/assets/checklist-base.json \
  --layer harness:@<harness-addendum.json> \
  --layer knowledge:@<knowledge-addendum.json>
```

Later layers may add checks, override intervals/tiers/gates or disable a check
explicitly (`"not_applicable": true` with a non-empty `not_applicable_reason`).
Omitting a check in a later layer never drops an earlier layer's check, and
existing runtime streaks and intervals are preserved across syncs.

## 3. Reliability-adaptive check frequencies

Do not run every check at maximum frequency on every sweep. Query due checks
with `checks due --os <os> --plugins <csv>` and run only what is due:

- **Tier 1 (high frequency, 15m–60m):** two-way SSH mesh (`ssh_mesh_two_way`)
  and update-driver / recovery-status health (`update_driver_health`).
- **Tier 2 (medium adaptive, 15m–6h):** full update currency, machine
  visibility, disk/CPU/memory, duplicate daemons, footprint consistency,
  session/mux/telemetry health, launch/resume and bridge/dispatch failures,
  session-sync freshness.
- **Tier 3 (slow adaptive, 30m–24h):** HDD/SSD SMART health, legacy-artifact
  detection/cleanup, twice-daily `FINAL` worktree bulk cleanup
  (`final_worktree_bulk_cleanup`, 12h base), `agent-index` and harness/fleet
  addendums.

Deterministic adaptation rules in `record_check_run`:

- **`fail`:** tightens immediately (`current_interval_s = max(min, current // 2)`),
  resets `consecutive_passes = 0`, increments `consecutive_failures`, and sets a
  2-pass anti-flap recovery hold (`recovery_hold_remaining = 2`).
- **`pass`:** increments `consecutive_passes` and resets `consecutive_failures`.
  During the 2-pass anti-flap hold after a failure, `current_interval_s` stays
  at `min_interval_s`. Once `consecutive_passes >= 3` and no open `action_item`
  remains on that check, `current_interval_s` backs off by `1.5x` toward
  `max_interval_s` (capped at `base_interval_s` while the rolling 20-run failure
  rate exceeds `15%`).
- **`unknown`:** recorded distinctly from `pass` and `fail`; holds at
  `base_interval_s`, increments `sweeps.coverage_gaps_count` and never advances
  `healthy_streak`.

## 4. Zero "pre-existing" dismissal and fix-driver tracking

Every failed check must map to a durable tracked `action_items` row:

- `checks record <check_id> --status fail` **requires `--symptom-key`** and
  atomically opens or updates a deduplicated open row in `action_items` (unique
  on `(check_id, symptom_key)` while `status IN ('open', 'dispatched', 'mitigated')`).
- Track `issue_url`, `dispatch_task_id`, `notified_at`, `owner`,
  `assigned_agent` and `commission_status`
  (`unassigned|requested|assigned|in_progress|fixed|waived`) so filed-but-unassigned
  failures stand out clearly in `action list --unassigned-only`,
  `render checkpoint` and `render summary`.
- `action close <id> --disposition resolved` refuses closure unless the check
  has recorded a verified `pass` run at or after `last_seen_at`; use
  `--disposition transferred --transferred-to <ref>` when transferring to a
  named external owner or tracker.
