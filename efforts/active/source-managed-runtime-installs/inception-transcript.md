# Inception request record

This is the operator's request record for
[Source-Managed Runtime Installs](README.md). Quoted operator text is retained
verbatim except for the explicitly marked private-host redactions.
The implementation plan is a separate interpretation, not part of these quotes.
Assistant design responses are summarized separately below; they are not
additional operator instructions.

The later [2026-11-02 automatic-update control request](automatic-update-control.md#request)
is retained verbatim with its bounded follow-up plan. It does not replace the
original maintenance, setup, source or execution-owner requests below.

## Independent V1-to-V2 repair acceptance

Operator direction, 2026-10-29:

> I think a very important test will be:
>
> 1. Install worktree-manager suite V1, get it all running
> 2. Install worktree-manager suite V2 in repair mode. Avoid needing to even check the previous version's existence, just force-install
> Applying and starting the new version without uninstalling, deleting, unregistering, or touching the old version should briefly result in both old and new versions running at one, all bunstubs replaced, and any task registrations updated. The old version *should* notice that it's outmoded and shut down on its own, after the new version starts. In theory, the install flow itself hardly needs to do anything about the old version

This requests an independent repair-install acceptance test, not a live-host
installation or teardown authorization. The earlier agent-recommended
displaced-code-removal implementation remains unpublished while its role is
reconciled with this start-first/self-retirement requirement.

The coordinator asked whether this contract applies to ordinary updates as well
as repair/force-install. The operator selected:

```text
update_scope=normal-and-repair
```

The same publish/start-first and old-owner self-retirement contract therefore
governs ordinary updates and repair/force-install, not only the test's repair
invocation.

## Disposable services and YAML maintenance banner

Operator direction, 2026-10-25:

> Okay, focus on getting the upstream vision alignment to support the notion of all copilot-extensions services being properly "disposable", with support for a yaml "maintenance banner" file that simultaneously acts as a killswitch against auto-update, and a notification to all agents about what is going on. We'll need to pair that with an instructions file in agent-conduct-guidance which informs agents that if the tools they need to invoke from the agent-* catalogs appear to be missing, they need to look at the provided yaml file for instructions, polling every 30 minutes via scheduled prompt until the blockage clears. Agents are not to attempt their own self-repair if the maintenance banner is up and has an explanation for the outage.

The [alignment contract](maintenance-banner.md) distinguishes this requested
shared YAML control from the earlier JSON-only source companion. Its proposed
filename, compatibility ordering and parser/admission safeguards are
agent-recommended implementation detail. No activation or host teardown is
authorized by this request capture.

## Critical connectivity exemption

Operator direction, 2026-10-25:

> One thing we should ensure: machine-to-machine connectivity services must be spared from any uninstall/reinstall snenanigans and must be treated like "critical" session-state holders, similar to Copilot mux or session-host wrappers. We should audit whether each form of SSH host/client/gateway mechanics would be impacted if we attempted a "complete uninstall" of all other copilot-extensions services on a machine. For example, agent-ssh *positions* keys and performs OpenSSH setup, but in theory it isn't itself the service which manages SSH requests. We should draw clear boundaries there. We don't want a force uninstall over SSH to suddenly kill SSH.

Follow-up scope clarification:

> credential relays are fair game for uninstall. credential relays aren't needed for direct machine management, so it's okay if an uninstall takes those out.

This qualifies the earlier all-supporting-services disposability statement.
Protect actual access-bearing connectivity, not every component that provisions
it or brokers agent credentials. Source audit and reviewed intent correction
are tracked in #9048; neither statement authorizes a live uninstall or transport
change.

## Initial request

> We have a general problem that when we try to stabilize copilot-extensions in main, we have no good way of uniformly validating the suite against live usage. Presently, our installation package is coupled to `copilot plugin update`, and the sessionStart hooks in the various plugins bootstrap the version-slot install folders for the payload.
>
> I want to consider the following:
> 1. Allow a local config switch to decouple the service installs from the Copilot sessionStart hooks, so that only Worktree Manager takes responsibility for service updates.
> 2. Add a configuration switch, and susequent support, for Worktree Manager to maintain an independent install-source checkout of copilot-extensions, which can be kept in sync with main, pinned to older, marked-stable main commits, or instead pointed at dev for direct install from dev.
> 3. Get dev so that our service suite installers can be sourced directly from dev, instead of the plugin payloads or the vendor-merged main checkouts. This would entail ensuring the copy-to-version-slot flow properly live-vendors necessary dependencies, and that the binstub redirects support hash-based dev slots. We'll want to switch from a singular, mutable "dev" slot to immutable, hash-marked dev slots. We won't source from worktrees or "dirty" dev checkouts, only clean, merged versions, but sourcing directly from dev on opted-in machines will allow for faster turnaround time when validating fixes.

## Plugin delivery and narrow hook boundary

> I expect our plugins to still have the Copilot-side of things still handled by Copilot's own update system. All the skills, instructions, etc. will still come through the plugin marketplace. If we wanted to support overrides for that, too, it gets more complicated, because we'd need to redirect the marketplace definition to a local folder. We want all behaviors of the plugin hooks to run except the part where it copies out the service payloads into the version-slot folder and updates the binstub. That's the part the local config needs to control.

## Thin adapters and future plugin sourcing

> This does, of course, mean that hooks and extensions might not be version-locked to the backing service, and so will need to be as "thin" as possible, either quickly redirecting to durable installed binstubs (preferred), doing  everyting in-place, or having drift-compatible contracts with the host services.
>
> Allowing plugin-sourcing from the local checkout probably *is* a long-term goal, too, but we need to be careful not to cause "shadowing" where Copilot sources both the marketplace version and the local-checkout version in parallel and causes pickup to stall.

## Execution request

Only the private host name is replaced below; platform, ordering and intent
are unchanged.

> Great. Help build out vision updates, make an effort, and help drive this to reality. We can start by working on making a dev-sourced install path work in a clean-room container on WSL. Then, we can see if we can modify [native Windows host] to detach from the marketplace, and get it working internally using a local branch. This will let us iterate quickly.

## Scope confirmation

The coordinator proposed `source-managed-runtime-installs` as the canonical
effort slug and asked whether the native Windows pilot should detach only
runtime deployment or also change plugin-content sourcing.

The operator selected:

```text
effort_slug=source-managed-runtime-installs
windows_pilot_scope=runtime-only
```

## Full transition and recurring maintenance

Only the private host name is replaced below. The request's complete installed
service/tool scope and regular source-maintenance requirement are retained.

> Your current mission is to get [native Windows host] onto dev-backed copilot-extensions installs for all services and tools, making fixes as needed to ensure everything works end-to-end. Make sure we have a regular flow to keep the source dev checkout healthy and updated, for example using agent-machines maintenance to sync it and re-run the install on an interval. Fix service installers, vendoring, etc, as appropriate to get the faster development and preview loop fully functional

The earlier runtime-only clarification still governs Copilot plugin-content
delivery; "all services and tools" does not authorize enabling unselected roles.

## Execution follow-through

> Sounds like good progress. Keep going!
>
> Be sure to build out the effort as you go and track durable goals as you continue

## Assistant analysis - summary, not operator requirements

The existing source override belongs to the Manager's self-updater. Existing
claim-owned development generations retain editable source, so they are not
the requested clean merged-source deployment. Promotion already supplies
canonical vendor materialization and version-composition machinery to reuse.

Recommended implementation details include exact per-run source resolution,
retaining dependency/profile identities alongside the commit, testing source
removal and failed candidates, and keeping a known-good Manager recovery
selection while canarying services. These are marked agent-recommended in
the effort where they exceed the literal request.

## Manager-owned automatic maintenance

Private consuming-harness names, the private machine name and the private
alternative-controller name are replaced below. The default-off choice,
delegated setup consent, Windows startup preference and end-of-setup outcome
are retained. The operator's reference to Windows Task Manager concerns
scheduled-task registration in the preceding discussion; the implementation
must not assume that every current-user scheduled task requires elevation.

> The problem with Windows Task Manager is it requires a UAC prompt, which works well from some agent-driven situations but not others. It's easier to use Windows Autorun registrations to launch custom daemons than to use Task Scheduler.
>
> copilot-extensions should make auto-update opt-in, but we can allow the consuming harness repo to do that opt-in on behalf of the user or local machine. [A consuming harness] would enable it (though we could also use [an external update controller]). And [another consuming harness, available on its owning machine] would also enable it; at the end of setup of that repo, which installs worktree manager, we'd want auto-update to be enabled.

The coordinator clarified planning-only versus implementation and adoption.
The operator selected:

```text
scope=implement-and-adopt
```

## Explicit repair authorization and legacy pre-launch audit

The coordinator asked whether legacy interruptions could use a separate,
request-bound operator-audited pre-launch recovery path rather than exclusively
machine-verifiable cleanup proof. The operator answered:

> Allow the audited pre-launch recovery, but in the end if the operator says to do a repair, clean install, force reinstall, or whatever, no evidence is needed; just do it

This approves the audited path without making it a prerequisite for explicit
repair. The plan distinguishes operator authorization from native cleanup
proof and retains the original failed outcome. The standing clarification is
not itself a concrete request to run repair on any host.

## Wholesale same-installation cutover

After a progress update emphasized custom-root/installation-cell qualification,
the operator clarified the existing runtime-only target:

> I'm confused: with install-from-dev-branch, we do expect to be installing to the same global space, replacing the main-sourced install with dev install. It's just that the installers themselves source from a dev-hash instead of a main-version.

> Er specifically have the global binstubs pointing at the dev install slot, and have the dev install work with the same runtime data as the main install would have

> Right, we're not doing custom-cell/root for this. This is a wholesale cutover

This is a wholesale replacement of code in the existing installation, not a
second installation or runtime-data migration. Existing global commands and
services must select the immutable Dev generation while using the existing
Main installation's data/configuration. Separate scoped-install capability
does not gate this transition. The clarification does not itself authorize
a concrete host cutover, restart or configuration change.

## Fresh-default upstream installation orchestration

> The path is simple:
> `<repo> update` -> `worktree-manager update --project=<repo>`
> `update` should get intercepted by the global-install binstub, and direct to re-install from upstream source, unless overridden by an environment variable. We should then run the `irm/iex` command that pulls from GitHub main. Upon running, it should check for any local overrides (like dev-based install mode, marketplace cell, test override, etc.) and then be the install/update orchestrator. Its *default* assumption should be "I'm going to do a fresh install", and shold want to just blit over everything fresh if it can, after installing into its assigned slot folder.
> Now, the installer/updater should have "recognizers" for valid existing footprints, which will permit incremental/ZDD updates and installs. So if it finds a match, then we can attempt incremental/ZDD install and cutover. But if we *don't* have a match, we want a "hard-kill" install, which just clears known runtime (non-persisted) state, kills known processes, unsets scheduled tasks, deletes only non-config globals, and starts fresh.
> The use of "receipts" and checks is reversed. We check for the *ability to do incremental*, not *permission to update*. Obviously, we want to succeed in doing an incremental update every time, but our default fallback needs to be a "mostly fresh install", ensuring the old version goes silent.

This changes the default recovery model: positive footprint recognition admits
incremental/ZDD reuse; absence of that match selects the mostly fresh path,
not refusal merely because old receipts are missing. Configuration and durable
data remain outside runtime cleanup. Existing protected session/connectivity
and scoped host-operation constraints remain; this architectural direction is
not a concrete request to clean or terminate processes on a particular host.

## Recognizer manifests and footprint migrations

> What we likely need are "recognizer" manifests that keep track of expected runtime footprints. This provides two things:
> 1. A list of everything we can assume is safe for us to clear/delete
> 2. A list of markers and known version/contract ranges for each thing we find to ensure incremental update is possible.
> Agents which make changes to what gets installed will need to take care to update the manifest as they add things, both to ensure what they add is trackeed, but also to handle deltas. This is equivalent to adding the schema-upgrade code for a DB installer every time you make a schema change in the product.

The proposed manifest has distinct reset-scope and incremental-compatibility
roles. Installed-footprint changes carry their corresponding manifest and
delta/migration updates, rather than leaving new artifacts or old layouts
untracked. This refines the fresh-default direction above; it does not turn
recognizer mismatch into permission to erase unknown data or into a veto on
the scoped fresh installation.

## Intentional footprint schema evolution

Operator refinement, 2026-10-31:

> I think append-only might be the wrong pattern here; let's understand what we needed that for

> Yes, let's do some rework here. We need to be intentional about schema changes and allow backwards compatibility when practical, but let's not let that chain us down long-term

This refines the original manifest/migration request: maintain the current
contract and useful legacy transitions deliberately, rather than requiring a
full runtime snapshot for every source change. The
[bounded implementation proposal](footprint-contract-evolution.md) separates
operator intent from recommended schema, compatibility and validation choices.
It grants no concrete installation, cleanup, service or rollout action.

## I/O-only installation refusal boundary

> Under what conditions can an install still refuse? Or are these cases where that previous refusal which now ensure never refuse? As far as I am concerned, the only thing which can block an install is I/O errors, like file locks and lack of write permissions

This is the operator's installation-failure boundary, not a claim that current
installers already conform. Existing-layout, recognition, receipt, ownership
metadata and compatibility disagreements must not become installation vetoes.
Actual I/O failures remain explicit; application readiness must not be claimed
without evidence. Separating file/registration application from readiness
reporting is an agent-recommended realization of this boundary.
This intent revision does not authorize a live-host install or removal.

## Compact scratch and Git paths

> We could use a shorter scratch folder name and also just figure out how to use shorter paths in Git

Keep temporary path prefixes compact and avoid materializing unrelated Git
trees when acquiring the Manager's payload and required libraries. This
refines the path-length remedy; it does not authorize moving or deleting
active scratch data or changing the installation's durable data root.

## Promotion-mediated backing checkouts and app staging

Operator refinement, 2026-10-31:

> Right. We want to ensure we stay out of the way of the new effort's mostly-uv-native wheel-first and pyproject-strict approach. The new effort should still support the "install from any backing checkout" approach you are doing here, with the caveat that all source-install footprints must be done by a "promotion" flow, which produces a main-equivalent snapshot and matching pre-built wheels for fast install.

> One important piece of that effort requires that every "app" have a split "install" and "activate" flow. Probably would look more like having `install --stage` and `install`; `--stage` just loads the venv up and ensures everything is ready for the cutover, and then a normal `install` handles the binstub updates, version slot redirect update, and then launches the now-current versions to launch and cause the outgoing versions to sunset.

The source choice remains flexible, but all installable source representations
come from promotion as a main-equivalent snapshot and matching prebuilt wheels.
Source expansion and first-party builds belong to that flow, not a parallel
downstream assembler. The existing cached-source-wheel-assembly effort owns its
UV-native, pyproject-strict construction direction.

Every app must separate candidate staging/readiness from active publication and
launch. The two command spellings are proposed; this capture neither implements
them nor authorizes sending new flags to older providers. The outgoing owner
sunsets after the successor starts, not merely when its selector changes.
Existing installation/data, lifecycle and rollout custody remain unchanged.

## Git-addressed local promotion without version increments

Operator discussion, 2026-11-01:

> So, to deploy from a dec checkout, we have two paths we can consider:
> 1. Make it possible to directly use dev raw source as the install-source for uv.
> OR
> 2. Use a local promotion run to create a main-equivalent local footprint, with built wheels, and install from there
> I guess we could have a "dev-install" be to just kick #2 whenever we do `<repo> update` and the local config says to use the dev install

The assistant recommended the second path: local Dev selection enters the
existing promotion flow, whose snapshot and wheels feed the same UV installer
and stage/activate lifecycle. Reusing matching outputs was a recommendation,
not yet an implemented update route.

Operator agreement:

> Agree; reuse outputs if the input source didn't change, bashed on git-hash, since we won't be incrementing versions for locally-sourced installs, only official main versions.

Settled summary: when the existing local configuration selects Dev installation,
`<repo> update` consumes a local promotion result for the selected Git commit.
Reuse its complete outputs when that source hash is unchanged. Local promotion
does not increment package versions; official Main releases remain the version
authority. Distinct source commits may therefore have the same package versions
while selecting different snapshots, wheels and immutable installed code.

Agent-recommended realization: retain the selected official Main version seed
alongside the source commit, and preserve the canonical provider's existing
wheel/interpreter/platform compatibility checks. Git source identity does not
make an incompatible wheel installable or an incomplete promotion reusable.
Do not add another version counter, builder, cache or fingerprint framework.
This agreement changes the proposed source/update contract, not installed
configuration, provider ownership or rollout authority.

## Clean-break wheel/uv migration

Operator clarification, 2026-11-03:

> I don't really need back-compat with the old system; I'm planning on having a "force-fresh install" script declard publicly on the copilot-extensions readme, to help operators stuck on older arbitrary versions "blow away" that which came before. Once we move to the new system, I of course want to maintain back-compat. But the uv-from-first-party-wheel flow is a "clean break" that we are working toward.

Settled summary: do not require the wheel-first/uv installation model to carry
legacy installer protocols, source-packet formats or in-place compatibility
with arbitrary pre-wheel versions. Provide a standalone force-fresh migration
script discoverable from the public README. Preserve compatibility among
supported generations of the new model after that cutover.

This withdraws the proposed legacy-compatibility requirement; it does not
authorize executing a wipe or change the retained configuration/data, protected
session/connectivity and installation-resource boundaries.
The exact script spelling, implementation and validation decomposition remain
agent-recommended realization choices, not additional operator requirements.

## Successful V2 startup owns roll-forward

Operator clarification during Manager staging implementation:

> What is triggering selectors to roll back? The roll forward should occur on successful start of V2, nothing from V1 should be able to trigger a roll back

The incoming V2's successful startup is the commit point. Start it through its
own installed code and confirm that exact generation before publishing the
selection. A displaced V1 may drain and retire; its condition or response is
not authority to reverse the committed incoming generation.

Cancellation after acknowledged V2 startup must settle forward publication,
not restore V1's selector files. Unconfirmed startup remains an explicit
incomplete outcome, not success. Publication failure after the commit point
retains evidence for its owning installer rather than silently selecting the
predecessor. This clarification changes no host permissions or rollout custody.

## Manager-owned app footprints and local promotion

Operator direction, 2026-11-16, successive turns preserved verbatim. These
requests amend the target and its preparation model; they are not evidence of
implemented conversion or authorization to deploy on a host.

### Installation ownership and footprint

````text
Okay, we first need to move install management out of agent-worktrees and into worktree-manager.
We need to do a heavy rewrite of the install flow across the board. We need one fully-onboarded component which installs and updates using only the ideal new flow.

Help describe the "footprint" of a fully-converted app to the new flow.

I imagine something like this:

<repo>/
  apps/
    vault/
      pyproject.toml
      bin/
        setup.ps1
        setup.sh
        setup.cmd
      src/
        ...

becomes

~/
  .copilot-extensions/
    apps/
      vault/
        versions/
          <version>/
            pyproject.toml
            bin/
              setup.ps1
              setup.sh
              setup.cmd
            src/
        version.yaml
        bin/
          setup.ps1
          setup.sh
          setup.cmd
  .local/
    bin/
      agent-vault.ps1
      agent-vault.sh
      agent-vault.cmd

The content of
<repo>/apps/<app>
should be wholesale copied to
~/.copilot-extensions/apps/<app>/versions/<version>
Then running the `setup --stage` from within the app-version's bin folder should internally handle the `uv run` with the target python version.
If we have prebuilt wheels, we can copy them into some by-convention location for the target version, so the `setup` binstub will know to look for them.
Running the setup binstub with `--stage` should avoid updatng `version.yaml` (or whatever we are using for the version marker). Running `setup` without it will update the version pointer, and ensure the downstream binstub redirects are all in place, matching the current version (version-neutral bin, and ~/.local/bin).

Compare the actual best-path installer architecture to what I just outlines.
````

### Promotion and shared IPC components

````text
I expect dev-to-main promotion to take care of producing wholly-copyable directories. That's what our vendoring flow is supposed to do: main will carry copies of vendored libs across every apps/<app>/src which consumes it. Now, "shared dependencies", like "ssh-manager", etc, will be their own "apps" or "libraries" that have their own installers, and are intended to be referenced cross-process. If agent-vault needs ssh-manager for whatever reason, then our install orchestrator needs to install ssh-manager and run its setup --stage before agent-vault's full setup is allowed to run. We have several "shared libraries" in this manner. Importantly, their code is not *imported*; it's invoked using the version-neutral binstubs and communication is handled via IPC only.
````

### Pinned Dev and WIP installation

````text
For installing from a pinned commit of the dev branch, or a WIP on top of dev, the promotion flow needs to be run locally to produce an install-footprint folder, from which we run the install orhestration. That handles all vendoring, as well as assignment of local versions.
````

### Capture before refactoring

````text
Be sure to capture this in vision-doc updates, a verbatim effort snapshot, and perhaps also in a tracking issue, before we get started refactoring apps to use this new, proper model.
````

Settled scope: the existing promotion owner produces the installation input;
Manager owns generic installation orchestration, not Worktrees. Main promotion
materializes embedded library code in each consuming app. Shared runtime
components have their own install/setup/version lifecycle and are invoked only
through version-neutral binstubs and IPC, not imported implementation code.
Local promotion of pinned Dev or frozen WIP assigns local output versions;
this refines the earlier no-local-version-increment assumption without changing
official release authority or mutating tracked source versions.

The marker filename and precise wheel convention remain implementation choices.
Vault and SSH Manager illustrate the dependency relationship; they are not an
implementation assignment. The initial requested deliverable is this reviewed
capture before refactoring. The [receiving plan](app-footprint-transition.md)
marks agent-recommended sequencing and validation separately.

## Manager reference and clean-break layout

Subsequent operator direction, 2026-11-16, preserved verbatim. This extends
the capture-only milestone into a bounded implementation assignment; it does
not transfer existing source/resource ownership or authorize host rollout.

### Complete delivery and reference selection

````text
Don't just open PRs and leave them: drive them through to completion. Let's scope this worktree's effort to have a clear let of outcomes, which should be recorded durably in this worktree's charter and be refreshed on every context clear
````

The reference-selection question stated the proposed bounds:

````text
Which reference component should this worktree own through complete install/update implementation, validation and merge? The charter will also include moving installation management into Manager and producing complete Main/pinned-Dev/WIP footprints. Every PR remains owned through review, fixes, required CI, actual merge and source-worktree finalization. Host/fleet rollout, credentials/access changes and unrelated app conversion are excluded unless separately authorized. Vault would use only its actual declared dependencies—not the hypothetical SSH Manager dependency from the example.
````

The operator selected:

````text
Worktree Manager itself
````

### Common application and repository hierarchy

````text
We could go so far as to update the new flow to specifically install its versions under ~/.copilot-extensions/apps/<app> instead of the current ~/.agent-<app> tree. Until the point where ~/.local/bin is updated to point to the new install locations, the new and old versions could live side-by-side.
We should also endeavor to make the `versions/<version>` folders stateless beyond initial setup: all runtime state needs to live *outside* this location. Preferably
~/.copilot-extensions/
  apps/
    <app>/
      state/
      config/
      ...
And we'll long-term want to seek to move per-repo config to
~/.copilot-extensions/
  repos/
    <repo>/
      worktrees/
      config.yaml
etc.
Basically, this is the "marketplace-cell" hierarchy, just repurposed to achieve a "clean break" transitioning to the better install footprint.
````

### Exclusively version-owned disposable state

````text
Hm, we might have to make a slight exception to the "stateless" rule for any state which is owned purely within an executing version-slot (like disk caches to avoid memory bloat, temporary DBs, etc., but nothing that needs to persist across version updates). But we should be "clean" about separation, using a proper state/ folder under the version slot.
````

Settled interpretation: use the new app root with legacy/new coexistence until
explicit command activation. Durable state/configuration stays outside slots.
The later clarification permits exclusively version-owned, discardable runtime
data under a slot's own `state/` directory, not arbitrary writes into code or
state required across updates. Repository relocation is a long-term target,
not part of the selected reference's live effects.

## Legacy first-use foreground mapping

The legacy first-use migration decision, 2026-11-20, preserves the existing
foreground default and complete parent Goal. The assistant's question and
offered choices below are decision context, not additional operator wording.

Assistant decision question:

````text
The foreground default is settled, but this legacy `provision -Wait` entrypoint has no execution-mode declaration. Which migration should unblock #9026? I recommend mapping it to foreground semantics. Both choices require receiver-first source review and preserve the existing native/deployment holds.
````

Offered choices:

````text
Map -Wait to foreground (recommended): finite work follows the caller; record interruption/recovery honestly
Preserve explicit legacy-background compatibility: add declared mode and accepted-owner evidence before caller loss
````

The operator selected, verbatim:

````text
foreground
````

Settled interpretation: map this legacy `-Wait` route to ordinary foreground
semantics. Its finite construction/provisioning remains caller-owned; missing
ordinary receipts do not become success. Honest interruption/recovery,
explicit background work and independently accepted service startup remain
distinct. The receiving contract and corresponding acceptance change clear
source review before implementation. This selection does not authorize native
escape, containment or Job weakening, deployment, or another owner's source or
resource takeover.

### Finite PR-watch calls and the PR service

See also the subsequent [app-wide sequencing decision](#app-portfolio-and-recovery-order).

> pr-watch doesn't need ZDD cutover: each call routes to the "current install" and runs until done. Since it's a tool-call which exists, we don't need live cutover. Only the `agent-pull-requests` service will need cutover when it comes to the PR toolset.

This supersedes the earlier requirement to hand off a PR-watch writer during
tool installation. Preserve the service's separate lifecycle and state.

> Right. So long as a tool call only holds CWD on either the local calling worktree, the user ~/ root, or the tool's owned version slot folder, we don't need a live cutover, if that tool callhas a guaranteed "end" time. Only long-running services, which are expected not to terminate, need to have cutover flows.

> Right. The flow of B retiring A only applies to the long-running service daemons, too. It shouldn't apply to most time-bounded calls. For example, `agent-worktrees list` or `agent-worktrees create` always terminate, so they don't need to be killed during an update. `agent-worktrees embody` does a "fire and forget" to create a mux session and terminates itself, so it's safe. `agent-worktrees copilot` should hand over to `[t|ps]mux attach -t ___`, so ideally the root is just a [sh|cmd|ps1] file that doesn't need cutover either.

### App portfolio and recovery order

Footprint selection amendment:

> Note that we should permit a single config file placed into ~/.copilot-extensions/___ which will contain the config resolved by all tools and services, which will inform it which install footprint we are using; if it's not present we assume the old footprint
>
> For now, the new bootstrap should check for that file, and abort if the config doesn't permit the new footprint. We'll add a flag to the new bootstrap to force and update to the config file to accept the new footprint.

> For this whole effort, we need to make a big manifest of every known binstub (e.g. `agent-worktrees`, `agent-bridge`, etc.) and every long-running service daemon we expect to initialize. We should list its current known status with respect to the install footprint. By-default, every tool or service is expected to "just start". If we make the transitions to storing local runtime state in the new footprint, and track it per-version with recovery and migration, then no tool or service should ever have a reason to block startup on any checks. Once we have all tools and services so they work with full-recovery-by-default, then we move to supporting migration and handoff from outgoing versions. But we need breadth-first handling of every tool or service in our plugin roser.
>
> For tools which simply operate on live state, these will be the easiest to validate, since they don't maintain a cache which requires cutover. For tools which simply call into long-running services, these should also be easy to validate, so long as they know to look in the right place for port-discovery and have support for re-checking if they get a 403/404/50x from their call. Tools we need to watch out for are any which directly read or write "runtime state" to maintain a cache independent of live data.
>
> For services, we expect few services to directly read or write live date without having an intermediary cache. This is because we really want to avoid live services agressively polling non-optimized data or upstream services. We prefer local caching with push-notifications and delta-sync APIs. But this means that after an update, the new version needs to either grab an export from the previous version and migrate it, or re-create from scratch. Re-creation from scratch *is* accpetable as a default behavior, provided it's not super slow. Notably, rebuilding the agent-worktrees roster is quite expensive, and so we consider the `.<repo>/worktrees` content to be live state, but the DB created from that is much cheaper and can be re-created.
>
> When I say "plugins", I actually mean "everything installable from copilot-extensions". As we are moving away from delivering these via marketplace plugins via this work, let's refer to these as "apps"

> Ideally, we install all apps in parallel

> We will need to modify agent-worktrees and other relevant apps to support the "new footprint" install path, which doesn't care about its source marketplace at all. This is part of the work you'll need to track in the manifest.
>
> In the manifest, track for each app:
> - Does it support a clean copy-to-version-slot deployment?
> - Does it support clean pre-built wheels?
> - Does it have binstubs which all use `uv run` (create a row per binstub)
> - Does it support `--stage`?
> - Does it boot cleanly without an existing version present or any existing runtime/live data?
> - Does it support recovery?
> - Does it support migration from previous versions?
> - Does it support tracking its outstanding processes and clean shutdown?

> Right. The bootstrap must not set any shims; the apps just need to be updated to support being installed and invoked by the new-footprint bootstrap.

## Committed test strategy

After every roster app was converted and side-by-side publication merged, the
operator asked for a testing strategy and adopted the proposed tiers as the
plan forward ([summary](app-footprint-transition.md#committed-test-strategy-operator-adopted)).

> Help come up with a viable testing strategy for the install-footprint conversion

> Great. Get this updated as gthe new plan forward, and resume working toward goal

## Real-machine migration

After T0-T3 merged, the operator directed T4 and a fleet migration
([plan](app-footprint-transition.md#real-machine-migration-operator-directed)).

> T4: We can do the dogfood on this machine.
> If we have a way to migrate our fleet to the new footprint first for a bit and use it, that would be great. I'm okay with suspending all operations except SSH for a bit across the fleet to get everything carefully migrated to the new footprint. We can also use the exercise to figure out how to make migration be part of the process.
