# Migrating an existing machine to the new application footprint

Use this procedure to migrate an existing legacy installation (`~/.<app>`) to
the Manager-owned application footprint (`~/.copilot-extensions/apps/<app>`),
one machine at a time, without stopping active Copilot sessions or SSH.

For a **fresh** machine with no prior state to carry over, use
[New-footprint machine onboarding](new-footprint-bootstrap.md) instead. For
artifact ownership and repair rules, see
[Installation footprint and repair boundaries](installation-footprint.md).

## Safety invariants

- **Keep SSH up throughout.** `agent-ssh` and `agent-ssh-service` are protected
  carriers: `worktree-manager footprint migrate` never quiesces, copies, or
  switches them.
- **Do not stop or relaunch active Copilot sessions.** Pinned runtime slots
  stay in place. Forward migration installs legacy forwarding shims
  (`~/.<app>/bin/resolve-runtime.{ps1,sh}`, enabled by default; opt out with
  `--no-legacy-shims`) so sessions started before the switch keep resolving
  through the active `apps/<app>` slot.
- **One machine at a time.** Finish verification and soak on one host before
  starting the next. Suspend non-SSH autonomous work on the target host during
  its migration window.
- **Preserve rollback.** The migration copies state into the incoming root and
  records a journal under `~/.copilot-extensions/footprint-migration/`. Do not
  delete legacy `~/.<app>` trees or the migration journal until the host has
  soaked cleanly.

## Inspect an already migrated profile

Use the post-migration convergence plan to distinguish the selected source from
what existing frontdoors and user/checkout settings reference:

```shell
worktree-manager doctor --footprint-convergence --json
worktree-manager doctor --footprint-convergence --checkout /path/to/checkout --json
```

Omit `--json` for a summary. Run without `--checkout` for the neutral profile,
then select an anchor or worktree explicitly to inspect its settings over the
user registration. With no override, a new-footprint profile can select the
Manager-owned Main mirror; its sibling receipt supplies commit provenance.
For a checkout override, the report labels the observed pipeline Dev head
without running Git or asserting full install-source qualification. The preview
does not execute launchers, fetch a remote marketplace, or call the migration,
overlay, or cleanup writers. The
`copilot-extensions.footprint-convergence` v1 report keeps the intended
promoted source, observed command frontdoors, registration layers, application
markers, and process references separate; a successful command means the
report was produced, not that the profile is converged.

On the new footprint, add `--inspect-late-writes` to compare previously
journaled worktree tracking and launch-attempt files with the copied versions.
It reports legacy-only edits, two-sided divergence, and a missing target for a
changed legacy file. It checks at most 128 pairs and only ordinary files up to
128 KiB; an unreadable or larger journal makes the evidence unavailable. A
partial or empty result does not prove that no legacy writer remains. This
preview does not reconcile anything or report newly created files or databases.

The explicit `footprint reconcile` preview also reports journaled Worktrees
disposition-history pairs separately as `dispositionHistory`. It observes
bounded file evidence without showing contents or including histories in
reconciliation approval, settlement, or writes. The native history writer can
trim old entries, so histories are not merged as append-only logs.

On Linux or WSL with the new footprint selected, add `--inspect-posix-autostart`
to compare the primary Vault, Bridge, Dispatch coordinator and Dispatch
supervisor user-systemd registrations with their selected application launchers.
The report distinguishes persistent enablement, missing or masked units, stale or
foreign launcher targets, and incomplete manager evidence such as a pending
reload or a drop-in. It also shows the corresponding legacy unit's enablement.
Declared startup overrides or an existing environment file make the result
unverified; the preview does not read potentially credential-bearing files.
It checks the default scoped unit names, not named profiles, and does not infer
that a missing or disabled unit should be enabled. It never writes a unit,
reloads the manager, or checks whether the daemon is serving.

The POSIX Worktrees pre-tool and post-tool hook entries use an explicitly
bound plugin payload first. Without one, an ordinary profile follows
`install-footprint` to its installed hook client. An invalid or redirected
selector, or a missing client on the selected footprint, does not cause the
opposite copy to run. Pre-tool continues to report unavailable policy evidence
in that case. This does not replace a hook already loaded by an older session.

During apply on Linux or WSL, migration transfers boot enablement for a
classic named Dispatch supervisor only from an exact, current legacy hold.
It verifies the copied profile and the loaded scoped unit without starting the
supervisor. Disabled or masked units, custom registrations and drop-ins are
not rewritten. The `namedSupervisorAutostart` switch evidence distinguishes
those cases from a verified registration. Rollback holds the new enablement
and restores the original legacy link. This does not provision the primary
units or named profiles owned by a master supervisor.

An interrupted fragment/link publication resumes only with the same held
legacy registration, prepared file identities, and selected unit. A missing
published link is not recreated: it may be a deliberate disable. Before the
registration hold ledger can move a visible link, the migration verifies and
commits that publication so a later restore need not reuse its old inode. At boot, a
named unit waits with bounded backoff only for a proven finite hold and
revalidates its profile, runtime and native unit before accepting work.
Script-backed workers require a unified cgroup v2 mount and run in their own
systemd user scopes. An unconfirmed launch retains its reservation rather than
being replayed. A legacy Dispatch reader cannot settle these scoped handles, so
rollback keeps the application selected until its supervisor finishes retiring
the scoped attempts. Re-run the rollback plan after they have settled.

The plan compares published frontdoors against the running Manager's trusted
installer renderer and the selected application's declaration. A match is not
command execution or ownership to overwrite it. Process evidence covers
visible images and command lines; empty or partial results do **not** make a
slot or directory disposable. The native installation and GC owners must
recheck current, rollback, and live references before any retirement. Do not
rerun `footprint migrate --apply` merely to clear these findings.

Add `--plan-retirement` to list exact numbered runtime slots for review:

```shell
worktree-manager doctor --footprint-convergence --plan-retirement --json
```

The optional `retirement.slot_review` report combines current and rollback
selectors, durable runtime references from the existing versioned-runtime
reader, and positive process observations. Incomplete or malformed evidence
is reported separately. `retain` means a protection was observed;
`owner-review-required` never means eligible for deletion. No cleanup locks
are acquired, no GC is invoked, and neither legacy directories nor runtime
slots are changed. The native GC owner must establish custody and recheck
all protections for any eventual retirement.

### Reconcile late Worktrees writes

After a forward migration that recorded legacy writer custody, preview a
bounded reconciliation from an independent Manager terminal:

```shell
worktree-manager footprint reconcile
worktree-manager footprint reconcile --confirm <fingerprint> --owner-session <session>
```

Confirmation is an installation-owner action, not an automatic migration
or a side effect of `--plan` or `--status`. It requires the original held-over
writers to have exited and no active runner, maintenance, or writer in the
affected roots. Linux/WSL can also prove the old cohort is gone after a reboot
of the same verified machine and profile. A different PID namespace during
the same boot is not proof of exit. Older migrations without writer
custody cannot use confirmed reconciliation. This first writer-custody
contract supports Linux/WSL and native Windows profiles. Recheck the preview
if custody, the selector, or any compared file changes.
Use reconciliation-aware Manager and Worktrees front doors before confirming
the operation, including the shell and hook copies used by retained sessions.

The sweep copies bounded Worktrees tracking files and eligible attempt
records when the selected copy still matches its baseline or a new destination
is absent. Both-changed files, deletions, and databases are not overwritten or
merged. The applied migration journal points to the exact private reconciliation
receipt, including preserved preimages, and stores the last verified hashes.
Rollback uses those hashes to distinguish reconciled data from subsequent
legacy edits and preserves displaced conflicts.

Before its first confirmed exchange, reconciliation upgrades the applied
journal to the reconciled schema. Managers without support for that schema
refuse rollback rather than overlook an unsettled write or a newer baseline.
Use a reconciliation-aware Manager for subsequent rollback.

If publication was interrupted, `reconciliation-unsettled` points to the
receipt. The same preview provides a `settlementFingerprint` only when
readback matches the recorded before/after states. With installation-owner
approval, `worktree-manager footprint reconcile --settle <fingerprint>
--owner-session <session>` confirms this evidence without copying or replaying
any data. If evidence does not match, leave the hold in place and investigate
the receipt; do not remove the marker to continue.
The durable `reconciliation-hold` blocks ordinary affected writers even after
the temporary fence and maintenance end. It clears only after verification
or a proven prepublication refusal. It is not the selector-recovery marker.

## Step 1 — Update Worktree Manager and legacy applications

Run from a fresh terminal, or clear inherited legacy Manager environment pins
first (`WORKTREE_MANAGER_ROOT`, `WORKTREE_MANAGER_ENGINE_ARGV`):

```powershell
# PowerShell (Windows)
$env:WORKTREE_MANAGER_ROOT = $null
$env:WORKTREE_MANAGER_ENGINE_ARGV = $null
worktree-manager --version
```

```bash
# POSIX (Linux / macOS / WSL)
unset WORKTREE_MANAGER_ROOT WORKTREE_MANAGER_ENGINE_ARGV
worktree-manager --version
```

Update the machine on its current (legacy) footprint so `worktree-manager` and
installed plugins carry fence-aware front doors, maintenance-owner admission,
autostart registration holds, and legacy forwarding shims:

- From an adopted project checkout:
  ```bash
  worktree-manager update --detach --json
  worktree-manager update --request-status <request-id> --json
  ```
  `--request-status` inspects the request once and exits `0` even while the
  update is still running or after a failure. Poll until the JSON reports
  `"state": "completed"` and `"exit_code": 0`; if it reports a non-zero
  `exit_code` or `"state": "interrupted"`, inspect `log_path` and resolve the
  update failure before proceeding to Step 2.
- If the installed `worktree-manager` predates the current update driver, refresh
  Manager first through `worktree-manager/bootstrap.ps1` (Windows) or
  `worktree-manager/bootstrap.sh` (POSIX), then run `worktree-manager update`.

## Step 2 — Run a read-only plan and clear every refusal

```bash
worktree-manager footprint migrate --plan
```

Confirm `"direction": "legacy-to-new"`, `"ready": true`, and `"refusals": []`.
Common refusals and how to resolve them before proceeding:

| Refusal | Resolution |
|---------|------------|
| `front-door-not-fence-aware` | Update `agent-worktrees` on the legacy footprint so `~/.local/bin/agent-worktrees*` honors the write fence, then re-run `--plan`. |
| `maintenance-admission-unsupported` | Update the named legacy applications so their active gates admit migration lifecycle verbs, then re-run `--plan`. |
| `registration-access-denied` (Windows) | One or more enabled legacy scheduled tasks are administrator-owned (`O:BA`) or `RunLevel=Highest`. From an **elevated** prompt on that host (with operator approval), run the exact `schtasks /Change /TN "<name>" /DISABLE` commands listed in the refusal, then re-run `--plan`. Tasks disabled by hand are not re-enabled automatically on rollback. |
| `incoming-writers-running` | A writer is already active on the destination footprint. Stop it through its owner before re-running `--plan`. |
| `hosted-by-state-writer` | Run with `--detach` (required in Step 4), or outside `agent-worktrees run`. |
| `fence-unreadable`, `fence-invalid` | Inspect `writeFence` in `--plan` or `--status`, then follow [orphan fence recovery](#recover-an-orphaned-write-fence). Do not remove or replace the fence to force progress. |
| `stage-chat-host-unqualified` | Have the Chat deployment owner qualify a separate migration of the existing installation, including its hosting profile and data. A core-only Chat artifact is not a substitute for an existing host. |
| `writer-lease-scan-failed` | The writer census is unavailable. Have the installation owner inspect the lease directory and restore readability before re-planning. Do not remove leases to force the migration through. |

Forward plans list `requiredApplicationExtras` for detected legacy application
roles. An Index host requires `server` and `store`; a client-only Index needs
neither. Preparation requests these extras and rejects a staged artifact that
lacks them.

### Windows logon registrations after switching to `new`

On Windows with `install-footprint=new`, legacy scheduled tasks naming
`~/.<app>` (such as `\Agent Bridge` pointing to
`~/.agent-bridge/start-agent-bridge.ps1`) are intentionally kept disabled
rather than deleted so rollback remains reversible. A disabled legacy task is
not evidence that relaunch selects the new footprint. The authoritative Windows
registered launcher for `install-footprint=new` is the current-user
`HKCU\Software\Microsoft\Windows\CurrentVersion\Run\copilot-extensions-<app>`
entry invoking `~/.copilot-extensions/apps/<app>/logon.ps1`, which resolves
`current-version` and invokes `-m <module> __source-start`.

Verify Windows registered-launcher selection read-only (independently of live
daemon serving state) with:

```shell
worktree-manager footprint convergence --inspect-windows-autostart --json
```

### Recover an orphaned write fence

When writers report an unreadable or invalid fence, inspect it without
changing anything:

```shell
worktree-manager footprint migrate --status
worktree-manager footprint migrate --repair-fence
```

Only if the preview says `ready: true`, and the installation owner approves
the recovery, confirm the preview's `fingerprint` from the same profile:

```shell
worktree-manager footprint migrate --repair-fence --confirm-fence <fingerprint> --owner-session <session>
```

The command refuses if a runner may still migrate, maintenance is held, the
original process may still write, or the observed fence has changed. Its
owner witness covers the same file generation, including across renewals.
An expired lease or an unrecognizable PID is not evidence that the owner
exited. Older fences, non-file obstructions, unsupported filesystems or
process domains (including a different Linux boot/PID namespace), and lost
or damaged provenance may not be repairable by this command. Leave such
fences closed and have the installation owner establish custody.

On success the original file and a before/after `receipt.json` are in the
reported private quarantine directory. Inspect the receipt and repeat
`--status` before retrying writes. The repair does not rerun migration,
change the selector, settle a launch, or release a separate selector-recovery
hold. If a repair was interrupted, use its prepared receipt to inspect the
source and destination before considering another action.

## Step 3 — Stop non-auto-quiesced writers through their owners

`footprint migrate` automatically stops and restarts declared service receivers
(`agent-worktrees`, `agent-dispatch` coordinator, `agent-index`, `agent-vault`)
and holds user-modifiable legacy autostart registrations. A timed-out lifecycle
command settles its owned command tree before reporting a timeout. It does not
kill a service that deliberately detached from that tree. If cleanup cannot
be confirmed, do not release maintenance or start compensation until the
outstanding command has been settled. For a timed-out start,
the receipt and `services.log` record any observed service PIDs on the selected
side. Those PIDs are observations, not proof of ancestry or permission to kill
or retry them. Finite verbs keep a bounded diagnostic excerpt; service start
and Manager hand-off append to `services.log` directly so inherited output
remains writable after the command exits. A failed switch or deferred restore
records cleanup uncertainty without erasing which footprint was selected.

The resident Worktrees nudge hook holds its writer lease only while evaluating
a callback. It yields without writing if the migration fence is already up.
An in-flight writer remains visible until it finishes; finishing the nudge
does not release a separate lifetime lease used by another writer.

On Linux and macOS, the Python writer lease records the process's birth and,
when available, the current boot and PID domain. Darwin lease birth values
use native epoch microseconds, matching the migration census. Lease inventory
and migration plan/status remain read-only by default. To inspect or prune
provably stale Python leases outside a migration, use:

```shell
worktree-manager footprint leases
worktree-manager footprint leases --confirm <fingerprint> --owner-session <session>
```

Confirmation uses user maintenance exclusion, rechecks the exact observation,
and records which stale leases it removed. A missing domain, unreadable
inventory, changed file, or live owner is not permission to remove anything.
Older leases without the domain record are left alone by this command.
Native PowerShell lease behavior is unchanged.

Three writer classes
are deliberately **not** stopped automatically and must exit before `--apply`
so the drain does not time out:

1. **Worktree Picker windows** (`picker` / `picker-streamer` entries in
   `--plan` `receivers` / `operatorSteps`):
   Close any open Picker TUI windows on the target host.
2. **Agent Bridge daemon** (terminates hosted Bridge sessions):
   Check `agent-bridge status --json` and confirm `"live_host_count": 0` (end
   or migrate any hosted sessions first), then run:
   ```bash
   agent-bridge service stop
   ```
3. **Agent Dispatch autonomous supervisors** (if present in `--plan`
   `receivers` as `dispatch-supervisor`):
   - **Windows** (`_retire-supervisors` is Windows-only):
     ```powershell
     agent-dispatch _retire-supervisors --install-dir "$HOME\.agent-dispatch"
     ```
   - **POSIX (Linux / macOS / WSL)**: stop each running supervisor through its
     owning service (for example `systemctl --user stop agent-dispatch-supervisor.service`
     or any per-profile supervisor unit) or foreground launcher.

## Step 4 — Run detached migration and monitor to completion

Always pass `--detach`. Pass `--owner-session <session-id>` whenever
`COPILOT_AGENT_SESSION_ID` is unset in the environment (including in a fresh
local terminal or over SSH); otherwise detached launch refuses with
`owner-session-required`:

```bash
worktree-manager footprint migrate --apply --detach --drain-timeout 600 --owner-session <session-id>
```

Poll read-only status until `state.status` is `"finished"` (do not interrupt a
running migration or kill its runner PID):

```bash
worktree-manager footprint migrate --status
```

Check `"outcome": "applied"` and inspect `receipt.summary`:
- `notes` reminds you to unlock Vault if the Vault service was running
  (`agent-vault unlock`; it restarts locked).
- If the switch failed and kept the incoming footprint (`selector=new`), follow
  the receipt's `advice` and inspect `setup.log` and `services.log` under
  `~/.copilot-extensions/footprint-migration/<migration-id>/`.

## Step 5 — Verify the migrated machine and soak

Run these checks before starting the next host in the fleet:

1. **Selector and maintenance released:**
   - `~/.copilot-extensions/install-footprint` contains `new`.
   - `~/.copilot-extensions/maintenance.json` reports `"status": "complete"`.
2. **Front doors and project launch:**
   - `worktree-manager --version`, `agent-worktrees --version`,
     `agent-dispatch health`, and other installed `<app> --version` commands
     exit `0` from the `apps/` footprint.
   - Bare `<project>` (for example `example-harness`) opens the Worktree
     Picker cleanly (confirming machine-global `control-plane-providers.d`
     discovery).
3. **Legacy forwarding shims (for pre-switch sessions):**
   - Dot-sourcing `~/.agent-worktrees/bin/resolve-runtime.ps1` (or sourcing
     `resolve-runtime.sh`) resolves the Python interpreter under
     `~/.copilot-extensions/apps/agent-worktrees/versions/<slot>/`.
4. **Services and connectivity:**
   - SSH connectivity remains intact.
   - Active Copilot sessions survived without restart.
   - Start `agent-bridge` (`agent-bridge service start`) and confirm
     `agent-bridge status --json` reports `"ready": true` with
     `worktree_record_writer.installation_root` under `apps/agent-worktrees`.
   - Unlock Vault (`agent-vault unlock`) if used on this host.
   - Re-enable autonomous Dispatch supervisors only after verification passes.
5. **Local promotion footprint & existing-worktree overlays:**
   - On direct `main` hosts (no explicit `promoted-footprint-override.json`),
     confirm `~/.copilot-extensions/main-marketplace` and
     `~/.copilot-extensions/main-marketplace-state.json` exist and contain zero
     `.local-promotion-in-progress.json` marker.
   - Confirm `agent-worktrees refresh-promoted-overlays --json` reports
     `"ok": true`, `"override_active": true`, and `"errors": []`, and that
     existing worktrees' `.github/copilot/settings.local.json` entries point
     `extraKnownMarketplaces.copilot-extensions` to the local promotion
     footprint directory.
6. **Rollback readiness check (read-only):**
   - `worktree-manager footprint migrate --plan` reports
     `"direction": "new-to-legacy"`, `"selector": "new"`, and `"ready": true`.

Allow the migrated host to soak under normal use before migrating additional
machines.

## Fleet-wide cutover: retiring global `copilot-extensions`

Once **every** machine in the fleet has migrated to `selector=new` and soaked
cleanly, retire the global remote `copilot-extensions` marketplace registration
in this order (do not uninstall global `copilot-extensions` while any machine
still relies on `selector=legacy`):

1. **Verify every host resolves a local promotion footprint:**
   - Direct `main` hosts have a current `~/.copilot-extensions/main-marketplace`
     (materialized by `footprint migrate`, onboarding, or `worktree-manager update`).
   - Local-promotion hosts have a validated `promoted-footprint-override.json`
     pointing to their constant local promoted footprint `<root>`.
2. **Repair `.github/copilot/settings.local.json` across every existing worktree:**
   - Run `agent-worktrees refresh-promoted-overlays --json` on each host and
     confirm `"ok": true`, `"override_active": true`, and `"errors": []`.
   - This sweeps all registered project anchors, all `worktree`/`knowledge`-class
     repositories in `repos.yaml`, and every live `git worktree list` checkout,
     healing stale footprint paths or legacy GitHub `copilot-extensions` entries
     while preserving custom operator edits and unrelated `enabledPlugins`.
   - Any existing worktree opened or resumed later also repairs its own
     `.github/copilot/settings.local.json` dynamically before Copilot starts
     (`prepare_for_launch`, `compose-plugins`, `worktree_sync`, `bind-session`,
     and background `SessionStart`).
3. **Audit user-global activation and uninstall global `copilot-extensions` registrations on each host:**
   - Repository `.github/copilot/settings.local.json` overlays redirect
     marketplace sources (`extraKnownMarketplaces`), not user-global
     `enabledPlugins` or user-level session-extension activation (which Copilot's
     loader still requires at user level). Before removing global installations,
     audit `~/.copilot/settings.json` / `~/.copilot/installed-plugins/` to confirm
     every required plugin and session extension has a supported local-source
     replacement or re-installation from the local promotion footprint directory.
   - Once verified, remove obsolete global remote `copilot-extensions` plugin
     installations and the remote `copilot-extensions` marketplace registration
     via Copilot's plugin CLI
     (`copilot plugin uninstall <plugin>@copilot-extensions` /
     `copilot plugin marketplace remove copilot-extensions`) so no session
     silently falls back to a stale global remote payload under
     `~/.copilot/installed-plugins/copilot-extensions/`.
4. **Coordinated restart of live agents:**
   - Restart active Copilot sessions (via clean context handoff / resume or
     coordinated Picker / Bridge restart) so every running agent reloads its
     plugins exclusively from the local promotion footprint declared in its
     worktree's `.github/copilot/settings.local.json`.

## Rolling back to the legacy footprint

If a migrated machine must return to the legacy footprint:

1. Close any open Picker windows, verify `"live_host_count": 0` on
   `agent-bridge`, stop `agent-bridge` (`agent-bridge service stop`), and stop
   any running Dispatch supervisors:
   - **Windows:** `agent-dispatch _retire-supervisors --install-dir "$HOME\.copilot-extensions\apps\agent-dispatch"`
   - **POSIX:** stop each supervisor through its owning user service or
     foreground launcher.
2. Confirm readiness:
   ```bash
   worktree-manager footprint migrate --plan
   ```
3. Run detached rollback (passing `--owner-session <session-id>` whenever
   `COPILOT_AGENT_SESSION_ID` is unset) and watch to completion:
   ```bash
   worktree-manager footprint migrate --rollback --detach --drain-timeout 600 --owner-session <session-id>
   worktree-manager footprint migrate --status
   ```
   Confirm `"outcome": "rolled-back"`.
4. Verify `~/.copilot-extensions/install-footprint` contains `legacy`, held
   autostart registrations were restored (any elevated Windows tasks disabled
   by hand in Step 2 must be re-enabled from an elevated prompt), legacy
   forwarding shims were removed, and services are healthy.
