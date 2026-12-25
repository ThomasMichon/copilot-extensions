---
name: troubleshooting-agent-dispatch
description: Diagnose a stalled, stuck, or silently-starved agent-dispatch task queue -- queued tasks that never claim/spawn, a dead-lettered task, a self-exclusion that permanently strands a task, a supervisor that reports healthy but does nothing, or "no logs anywhere to diagnose with". Use when asked to "troubleshoot agent-dispatch", "agent-dispatch isn't spawning anything", "task stuck queued", "supervisor stalled", "dead-lettered task", "rearm spawn", "carried session confirmed gone", "clear a task exclude", "agent-dispatch has no logs", or "diagnose a stuck dispatch lane".
---

# Troubleshooting agent-dispatch

Diagnose from the outside in: **daemon liveness -> reservation history -> the
task's own fields -> the log files**. Never guess from `list`/`show`/`doctor`
alone -- each of those omits exactly the state this skill exists to surface.

## Quick checks

A reviewer or other durable worker may stop its process after a turn while its
conversation remains resumable. An expired task lease is not proof that the
conversation died. For a retained worktree with a missing bridge handle, the
headless factory uses the non-forcing worktree resume path; a live interactive
holder defers recovery rather than being stopped. See
[cold headless bodies](../../docs/spawn-supervisor.md#headless-fleet-body---headless--the-reliable-remote-embodiment).

For an emitter process that is alive but produces nothing, inspect election
separately from process health with `emitter doctor <spec> --holder <machine>`.
`ok: true, held: false` is not successful production; it can be an ordinary
fresh remote pin or a stale pin left by a host/guest identity migration.
Never infer death or wait for automatic TTL takeover: leases are pinned.
Use [Emitter recovery](../../docs/emitter-recovery.md) for source eligibility,
report-first diagnosis, and explicit renewal-fenced repair. Verify each host's
current source declarations; a stale checkout is not an identity-detector bug.

For **completed work with held terminal housekeeping**, use
[held cleanup recovery](../../docs/cleanup-recovery.md), not failed-task rearm.
After correcting the underlying fault, preview the exact reservation with
`reservations retry-cleanup <key> --expected-generation <generation>`.
Apply only that preview with an audit reason and a stable request ID; the
existing supervisor owns the leased retry and all disposal guards. No pruning,
forced removal, task requeue or guessed record repair is part of recovery.

> **Readiness (`PATH`-first).** Invoke `agent-bridge`, `agent-dispatch`, `agent-mcp` directly on `PATH` (`~/.local/bin`, with `.local/bin/` in the session folder retained as a compatibility forwarder when `PATH` was not inherited).

```bash
agent-dispatch doctor --check-live-sessions   # ground truth for started/claimed tasks, PLUS
  # (separately) a queued task whose current spawn reservation genuinely FAILED
agent-dispatch supervise --repo <lane> --label <L> --max-concurrent N \
  --max-attempts N --headless-agent <A> --no-reactive --once   # the single most
  # useful diagnostic: prints dead-letter summaries doctor/list never surface
agent-dispatch reservations list --task <id>              # full reservation history
agent-dispatch reservations list --state failed            # every dead-lettered attempt
agent-dispatch show <task_id>                               # excludes/hold_reason/spawn_reservation
```

`agent-dispatch doctor --check-live-sessions`'s main
repo/label sweep only checks worktree existence for tasks already
`started`/`claimed` -- it still says nothing about an ordinary `queued`
task that never gets picked up. It DOES separately query (independent of
that sweep's own `--limit`) any `queued` task whose *current* spawn
reservation is genuinely `FAILED` -- the "tried once, landed back in
queued, nothing else surfaced why" shape -- and reports it with the
`queued_with_reservation_detail` verdict (copilot-extensions#5209). **This
check can fire on a task that is simply between retry attempts, not only
one permanently stuck** -- after any failed attempt a task's current
reservation stays `FAILED` right up until the scheduler reserves the next
attempt, so a healthy task mid-retry can show this verdict too; it is
advisory, not a dead/alive distinction. What DOES distinguish "exhausted
every attempt" from "about to retry" is the dead-letter projection (see the
row below) -- if a task keeps showing this verdict across repeated
`doctor` runs with no new attempt ever reserved, that is the actual signal
something is stuck, not the verdict's mere presence once. It also won't
catch a task that simply never got a reservation at all, and `doctor` can
still report "healthy" while the supervised lane itself has stalled. Use
`agent-bridge status <session>` /
`agent-bridge list --active --all-projects --json` for ground truth on a
suspected-dead body instead of trusting a task's recorded status alone.

---

## Symptom -> cause -> action

| Symptom | Likely cause | Action |
|---|---|---|
| Queued tasks never get claimed/started; `daemon-status`/`supervise daemon-status` reports the lane `"running": true` the whole time | **Stalled supervised-lane subprocess.** The outer daemon only checks that each declared unit's *process* is alive, not that its own internal claim loop is still ticking -- a wedged inner loop looks identical to a healthy one from the outside. | Restart via a sanctioned path that actually cycles the supervisor (a plain `<repo> update` skips an already-current runtime with `SKIPPED (current)` and leaves a wedged supervisor untouched): run `<repo> update --force-runtime agent-dispatch` on managed hosts (or legacy `install.ps1 -Action update` on standalone/legacy hosts; on POSIX you can also restart the owning systemd user unit). This performs graceful cutover and retires prior supervisor generations without killing in-flight work. **Never kill a supervisor process by hand** -- `supervisor_health.py`'s own stall detector says exactly this. During `worktree-manager footprint migrate`, stop supervisors cleanly through their owner (`agent-dispatch _retire-supervisors --install-dir <root>` on Windows, or the systemd user unit on POSIX). |
| `agent-dispatch supervise ... --once` prints `N spawn-dead-lettered task(s)`, but `list`/`show`/`doctor` show nothing wrong | A task hit `--max-attempts` failed spawn reservations and is held out of auto-retry -- a **reservation-history** guard, not a task-status change (the task stays `queued`, never becomes `dead_letter`). Nothing else surfaces this; you must run `supervise --once` (or read the supervisor log, see below) to see it at all. | `agent-dispatch reservations list --task <id> --state failed` to see why each attempt failed, then `agent-dispatch reservations rearm <id> --permit --reason "<why, citing the fixed root cause>"` (requires >= `min_failures`, default 3; the task must be queued and unowned with no active reservation). |
| A rearmed task **immediately** dead-letters again, every time against the exact same `local-body:<id>` / `fleet-body:host:id` session handle in its failure `detail` | **Carried-session bug** (copilot-extensions#4978, fixed in #4990 -- confirm your `agent-dispatch status` version includes it). `reserve_spawn` carries the most recent reservation's `session_handle` forward (across *every* task sharing the same `exclusive_key`) as a resume candidate, and only drops it once that reservation is marked `release_requested=1` in a terminal state. Pre-fix, `fail_spawn`/`settle_spawn`/`rearm_spawn` never set that flag, so a confirmed-gone body's handle got carried and re-resumed forever. | Update agent-dispatch (`<repo> update` / `worktree-manager update`, or legacy `install.ps1 -Action update`) to a build with #4990. If still on an older build and you need to unstick a task *now*: confirm via `agent-dispatch reservations list --task <id>` that recent `detail`s repeat the same session handle, then as a last resort directly mark that reservation's row `release_requested=1` in `tasks.db` (back up the DB first; this is a stopgap, not a substitute for updating). |
| A task's `excludes` permanently contains `machine:<the-lane's-only-permitted-machine>` (or any token that excludes its only viable target) and it never gets claimed again | **Self-exclusion with no undo.** `yield --exclude`/`--exclude-self` appends a durable token with no symmetric way to remove it before copilot-extensions#4966. | `agent-dispatch unexclude <task_id> [--exclude <token>]` (omit `--exclude` to clear every exclusion). Needs a build including #4966; confirm `unexclude` appears in `agent-dispatch --help`. |
| A task sits `queued` with a non-null `hold_reason`/`hold_actor` long after whatever blocked it was actually fixed | **Stale operator hold** (Phase 1's "Pause" primitive) outlived its root cause -- holds are never auto-cleared. | `agent-dispatch show <task_id>` to read the hold reason, confirm the cause is actually fixed, then `agent-dispatch unpause <task_id> --actor <you>`. |
| Nothing shows up in any log file at all, even for an obviously-misbehaving supervisor | Pre-copilot-extensions#4990, **no logging handler was ever configured anywhere in the package** -- every `log.info`/`log.warning`/`log.exception` call was silently dropped, and both daemons run headless (`pythonw.exe`, no console) with nowhere for the logging module's stderr fallback to go. | Update to a build with #4990, then read `<install_dir>/logs/coordinator.log` and `<install_dir>/logs/supervisor.log` (`<install_dir>` is `~/.copilot-extensions/apps/agent-dispatch` on the new footprint, or `~/.agent-dispatch` on legacy -- `install_paths.install_dir()` resolves the active path). Still nothing? Confirm the daemon actually restarted after the update (`agent-dispatch status`) -- a stale pre-fix process keeps running with no handler until it's cycled. |
| A headless worker reports something like `Unsupported native sessions host effect custom_agent_prompt` and self-releases or yields | A **host-level limitation in that specific embodiment**: some headless ACP sessions cannot invoke a custom sub-agent (`@name`) at all. This is not an agent-dispatch bug to fix here -- it's a capability gap the *worker identity* driving the task must route around. | The task's own worker-identity/prompt should fall back to a non-sub-agent path for that capability (e.g. `agent-mcp materialize <bridge> --no-serve` projects an MCP tool catalog into standalone CLI stubs invocable directly, bypassing the blocked delegation). If the identity has no such fallback documented, that's a gap in the *consuming repo's* worker-identity doc, not in agent-dispatch. |
| A task is `queued`, `exclusive_key` is set, nothing is held/excluded/dead-lettered, and a `reservations list --state reserving,spawned,releasing` shows a genuinely fresh `reserving` row for a *different* task on the same `exclusive_key` | Working as designed: `max_concurrent` (often 1 for a "one headed browser at a time" lane) means only one task on that `exclusive_key` spawns at a time. | Not a bug -- wait for the in-flight attempt to resolve (succeed, fail, or dead-letter) before expecting the next task to start. |

---

## Reading `reservations list` output

Every row matters more than it first looks:

- `state` -- see the state-machine table in `docs/spawn-supervisor.md`
  (`reserving -> spawned -> settled`, with `cold`/`releasing`/`failed`/
  `rearmed` as the recovery/retry states). Only `release_requested=1` **and**
  a terminal state (`settled`/`failed`/`rearmed`) retires a carried session.
- `detail` -- the human-readable reason; repeating identical text/session
  handles across consecutive `attempt`s is the carried-session tell.
- `session_handle` -- `local-body:<id>` (this host's agent-bridge session),
  `fleet-body:<host>:<id>` (a remote pool host), or `script-<id>` (a plain
  subprocess worker). Cross-check liveness directly:
  `agent-bridge status <id>` (local) rather than trusting
  the reservation's own last-known state.
- `worktree_ownership` -- `created` (this reservation owns worktree
  teardown), `reused`/`targeted` (carried from elsewhere; never delete it
  based on this reservation alone).

## See also

- [../../docs/spawn-supervisor.md](../../docs/spawn-supervisor.md) -- the full
  reservation state machine, the supervisor loop's per-cycle steps, and the
  `release_requested`/logging notes this skill's table summarizes.
- [../../docs/entity-relationship-model.md](../../docs/entity-relationship-model.md)
  -- the suite-wide diagnostic playbook: given a task id, which command
  resolves its worktree/session/bridge state.
- The main `agent-dispatch` skill's "Gotchas" section for everyday (non-stuck)
  usage pitfalls -- this skill is specifically for *stuck/silent* failures.
