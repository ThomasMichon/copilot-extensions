# Automatic-update ownership and legacy handover

Parent: [Resources](resources.md#fleet-update).

Agent Machines reads Manager's inert `automatic-updates.json` contract without
importing or launching Manager. `WORKTREE_MANAGER_ROOT` selects its directory;
otherwise it is under `USERPROFILE/.worktree-manager` (or the current home).
An absent file preserves standalone behavior. An unreadable, malformed,
duplicate-field or unknown-field policy is refused visibly, never treated as
absent. Version 1 requires exactly:

```json
{
  "schema": "copilot-extensions.automatic-updates",
  "version": 1,
  "owner": "disabled",
  "provenance": "explicit-user",
  "user_disabled": true,
  "interval_seconds": 3600,
  "project": null,
  "external_controller": null
}
```

`owner` is `disabled`, `manager` or `external`. Provenance must be a nonempty
string, `user_disabled` a boolean, interval an integer from 300 through 86400,
and project null or a nonempty string. Manager ownership requires a non-null
project. External ownership requires a nonempty controller string; non-external
owners require a null controller. A true `user_disabled` requires
the disabled owner; conflicting declarations are refused. Strings must be
single-line and contain no control characters. Manager owns policy enrollment and writes;
Agent Machines only reads it.

| Effective policy | Self sweep | Manual `fleet-update run` | Legacy fleet registration |
| --- | --- | --- | --- |
| Absent | Existing sync/update/restore behavior | Existing opt-in applies | Existing opt-in applies |
| Manager or external | Sync and restore, no suite update | Refused: use the selected owner's canonical path | Blocked, including stale `present` resources |
| Disabled | Sync and restore, no suite update | Refused: this is a legacy automatic request | Blocked |
| Invalid/unreadable | No suite update; maintenance runs but result is an error | Error | Error, including dry-run |

Watchdog/SSH maintenance is unchanged. Maintenance-safe restore still applies
its normal resource/module consent filters. Neither a policy refusal nor a
handoff disables general dependency convergence. Manual retirement remains a
separate explicitly authorized operation; neither owner detection nor dry-run
stops a task, deletes a unit, starts Manager or rewrites policy.

Every fleet run, even an explicitly invoked `fleet-update run`, requests the
legacy automatic path rather than a foreground update. With any explicit policy
file (including disabled/default provenance), it is refused. Explicit foreground
updates remain available through `worktree-manager update`.

New fleet definitions call the guarded AM wrapper, not Manager directly.
The wrapper uses only the complete installed Manager selection under the
standard user-local root. It validates the versioned binstub, completion marker,
payload version and unchanged selector/key-file identity, then probes global
`--version` and well-formed `--help`. A guarded Manager must additionally return
validated `automatic-updates ownership --json` for that same root. It receives
`update --automatic-trigger legacy-agent-machines` and owns the canonical lock.

A positively identified legacy help/version protocol instead takes the shared
update transaction, rechecks policy **absence**, revalidates generation and
capability, then calls unflagged `worktree-manager update` while holding custody.
Explicit disabled/default-provenance policy is not absence. Unknown, failed,
corrupt or mismatched probes refuse; a generation change defers. No failed
update is retried unflagged, and a newly guarded process refusing the held lock
with exit 5 remains deferred. The wrapper never probes `update --help`, because
old Manager versions can self-update before forwarding that option.

Manager is required only for the opted-in fleet path, as before. Other AM
maintenance has no Manager runtime dependency. This adapter does not select a
new project or source: the existing standalone update context still applies.

An already-installed pre-flag definition cannot be intercepted by the AM run
wrapper because it invokes Manager directly. An explicit disable therefore
does not prove that such a remaining job is suppressed. All existing fleet triggers need
explicit retirement before adoption, and any active old self/fleet update must
finish before handover.

Use `agent-machines fleet-update inventory --json` for read-only
policy, exact legacy identities, pre-flag detection, retirement requirements
and in-flight evidence independent of requirement package discovery/validation.
The result carries schema `copilot-extensions.legacy-update-inventory`, version
1, `ok` for complete successful inspection, and a separate `adoption_ready`.
Each `legacy_artifacts` entry includes `identity`, `present`, `enabled`,
`in_flight`, `preflag_trigger`, `retirement_required`, `blocks_adoption`,
`lock_owner_pid`, `execute`, `arguments`, `trigger_kind` and `detail`. Trigger
classification distinguishes `am-wrapper`, `direct-manager-preflag` and
`direct-manager-marked`; lack of a marker alone never identifies a pre-flag job.
The library equivalent is
`legacy_update_inventory.inventory_legacy_updates()`. Unknown scheduler/service
state is a blocker, not proof of inactivity. Linux inventory uses non-loading canonical-file, activation-link and GetUnit
presence observations. Loaded or unavailable definitions remain unverified,
with in-flight state unknown; guarded lifecycle changes separately bind the
effective definition. Windows inspection reports the named task's state.
Live AM sweep lock owners are also reported, including manual invocations
outside a scheduled task/service; unreadable lock evidence blocks adoption.
This evidence is a snapshot, not a lock or race-free handover certificate.
The self sweep holds Manager's shared
`automatic-updates/update-transaction/zdd-cutover.lock` across its suite phase,
checking policy only after acquiring that lock. Enrollment and canonical updates
therefore cannot race the standalone policy check. Repository sync and restore
remain outside this transaction; contention defers only suite updating and
reports the run as deferred after maintenance.
The lock comes from the shared `agent-zdd` library, not a Manager runtime import.
Legacy fleet registration takes the same transaction and rechecks consent before
creating a trigger, so enrollment cannot race a stale standalone admission.
Registration, definition refresh and re-enabling also apply the shared exact
ownership/inactivity proof before mutation, including at the native register or
rewrite boundary. Known inactive historical definitions may migrate to the AM
wrapper; foreign/edited, running/queued or unverifiable artifacts are preserved.
Genuine addressed absence is allowed. Linux uses explicit non-loading
file/activation/manager evidence rather than treating missing property output
as absence; Windows uses the addressed root COM query. Windows rechecks ownership and idle state in the mutating
PowerShell invocation before force-registration.

`inspection_complete: false` means an observation was unavailable or refused,
even when a live lock already proves an update is active. Missing/malformed
observations are not inactivity evidence. The inventory never loads a missing
name through a property query or treats a loaded definition as verified;
the separate guarded lifecycle owns explicit reload/effective-property
admission before effects. Existing
task writers use the legacy home-relative unit directory; if XDG_CONFIG_HOME
selects another directory, inventory and retirement report that path gap as a
blocker rather than hiding possible triggers.

Explicit uninstall validates exact supported ownership at the destructive
boundary, including the pre-flag fleet definition. Same-name foreign actions,
extra actions/triggers, unit overrides/drop-ins, symbolic unit files or unrecognized activation links, unknown state,
active/queued tasks/services and live lock owners refuse retirement without
stopping or deleting anything. A current Manager/external policy does not block
explicit retirement of an inactive, owned old trigger.

Windows uninstall never calls Stop-ScheduledTask: it rechecks the definition and
idle state before unregistering. Linux removal retains the updater flock and
addressed manager connection, rechecks complete ownership and inactivity before
each effect, observes timer-stop job completion and narrowly removes only the
canonical activation link and unit files. It never stops a service or uses broad
unit-file disablement. A later error retains possible mutation rather than
claiming no change. See [the architecture](architecture.md) for the source
composition and outstanding native qualification; these observations do not
replace canonical transaction and post-retirement in-flight verification.

These checks govern automatic-controller enrollment and legacy retirement,
not installation of ready incoming runtimes with complete current selections.
