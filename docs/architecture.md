# Architecture Overview

This is the current composition/reference page, not a supplied operator
harness or a future-feature catalog. New adopters can start with
[installation](installation.md), [capability selection](capabilities.md), and
[adoption](adoption.md); the [documentation index](README.md) maps the reading
path. Exact commands and schemas remain owned by the linked components.

For the execution path rather than the installation layout, see
[How an automated task runs](agent-lifecycle/README.md): who assigns work,
where the agent runs, how it returns a result, and who cleans up.

How the plugins fit together: installation topology, runtimes, endpoints, and
credential relay. Runtime-backed plugins deploy a plugin-owned Python package
with `uv`, generated payload-local commands, and session command glossaries.
Compatibility management wrappers remain in `~/.local/bin` during the
installation-cell migration. Payload-only plugins load their skills, hooks,
and extensions without a separate Python runtime package.
The [marketplace manifest](../.github/plugin/marketplace.json) owns the roster;
the lifecycle tables below classify its components without duplicating a
second prose inventory. For component internals, follow the owner links.

Payload activation and session-extension activation have different scope:
trusted repository settings govern repo payloads, but the current extension
loader uses user-level enablement and persisted install state. Follow
[installation](installation.md) and its owner reference rather than inferring
extension readiness from a repository plugin setting.

## The plugins

The independently packaged [fleet-manager](../fleet-manager/README.md) is a
standalone product, not a marketplace plugin. Its owner page defines current
planning, release, and deployment scope. Installing a client does not itself
establish a hosted controller or container manager.

The Manager and Worktrees public suite-update commands, Worktrees staging and
hook apply share the
[durable execution driver](../worktree-manager/README.md#durable-update-execution).
Callers enqueue and observe; a finite background worker holds one kernel-backed
transaction authority over the existing canonical update chain. This execution
mechanism does not enroll recurring maintenance or make Manager a dependency of
standalone plugins. Individual installers and remaining native plan-action adapters keep
their existing custody until their separately tracked migration.

The standalone [PR watch service](../services/pr/README.md) hosts the existing
PR replay/Gateway/native-observation core in an explicitly launched process.
It supplies a normal wheel, external credential-reference configuration,
separate first provisioning, passive bounded-age readiness and graceful drain,
without Copilot or marketplace hooks. Its offline non-root container recipe
and existing `container.service` role references do not themselves construct,
place or activate a fleet workload. Native PR operation remains independent.

The standalone [SSH service](../services/ssh/README.md) registers an explicit
enrollment/public-directory control plane through the existing Gateway service
channel. Declared principal/generation bindings gate automatic public-key
admission; an optional explicit peer policy instead retains a pending public
candidate until exact authenticated approval, with separately selected recovery.
Durable revisions and bounded notifications let the existing machine
Fleet owner converge agent-ssh profiles and native login authorization.
Its offline container recipe is independent of Copilot or a source checkout.
An optional owned, non-root Linux OpenSSH child provides the native relay with
distinct relay keys and verified listener custody before registration. Native
OpenSSH remains the data plane: this registration does not introduce generic
TCP routing into the HTTP Gateway or complete managed SSH installation.

The standalone [agent-chat-service](../services/chat/README.md) currently
provides dependency-free conversation state and a callable RPC core, plus an
explicit optional `service` role for independently installed foreground hosting.
That role reuses canonical single-instance/endpoint ownership, authenticated
bounded local HTTP and the store-owned drain boundary. POSIX uses a private
Unix socket; Windows currently uses the documented OS-assigned loopback fallback.
The separate optional `client` role uses canonical owned provider execution.
Its installed command uses explicit nonsecret configuration and
preserves output/flush/CAS and stable-request recovery. The core also provides
an explicit store-owned drain/undrain boundary for an embedding lifecycle owner,
preserving committed state and fencing held waits. Default imports do not start
a listener. Neither role supplies an installer, supervisor, connection plugin or
managed cutover; those remain separate slices of the
[graduation effort](https://github.com/ThomasMichon/copilot-extensions/blob/dev/efforts/active/agent-chat-graduation/README.md).

### Runtime plugins (managed application footprint + `PATH` commands)

On the **new application footprint** (`~/.copilot-extensions/install-footprint`
= `new`), managed runtimes install under `~/.copilot-extensions/apps/<app>/`
with durable state outside immutable `versions/<slot>/.venv/` slots and public
commands directly on `PATH` (`~/.local/bin/` + per-project `<repo>` binstubs).
Legacy `~/.<app>/` roots remain supported on unmigrated (`legacy`) machines.

| Plugin | Kind | Application footprint home (legacy home) | Global command surface (`PATH` binstubs) | Lifecycle |
|--------|------|--------------|---------|-----------|
| [agent-worktrees](../plugins/agent-worktrees/) | Session plugin (skills + project-scoped hooks/extension) | `~/.copilot-extensions/apps/agent-worktrees/` (`~/.agent-worktrees/`) | `~/.local/bin/agent-worktrees` + per-project binstubs | Automatic behavior requires a session in an adopted project's anchor/linked worktree; global availability alone remains inert |
| [agent-pull-requests](../plugins/agent-pull-requests/) | Cross-repo PR CLI | `~/.copilot-extensions/apps/agent-pull-requests/` (`~/.agent-pull-requests/`) | `~/.local/bin/agent-pull-requests` | On-demand status/create/merge/wait without a local checkout; current GitHub account/token resolution uses `agent-worktrees repos gh <owner/repo> -- ...`. Optional [Gateway replay adapter](../plugins/agent-pull-requests/docs/watch-gateway.md) is source-only, not an activated fleet service. |
| [agent-bridge](../plugins/agent-bridge/) | Persistent HTTP service | `~/.copilot-extensions/apps/agent-bridge/` (`~/.agent-bridge/`) | `~/.local/bin/agent-bridge` | Always-on daemon (Windows scheduled task / Linux systemd user unit) |
| [agent-codespaces](../plugins/agent-codespaces/) | CLI + credential relay | `~/.copilot-extensions/apps/agent-codespaces/` (`~/.agent-codespaces/`) | `~/.local/bin/agent-codespaces` | On-demand CLI; ships a static `references/bridge-provider.json` manifest discovered on demand (TTL + mtime cached) by the agent-bridge daemon (with `providers.d/` retained for compatibility) — the daemon drives its provider over a process boundary |
| [agent-containers](../plugins/agent-containers/) | CLI + `container:` provider | `~/.copilot-extensions/apps/agent-containers/` (`~/.agent-containers/`) | `~/.local/bin/agent-containers` | On-demand CLI; ships a static `references/bridge-provider.json` manifest discovered on demand (TTL + mtime cached) by the agent-bridge daemon (with `providers.d/` retained for compatibility) |
| [agent-mcp](../plugins/agent-mcp/) | Standalone MCP bridge (stdio) | `~/.copilot-extensions/apps/agent-mcp/` (`~/.agent-mcp/`) | `~/.local/bin/agent-mcp` | Spawned per-call by an agent's `mcp-servers` entry; no bridge integration |
| [agent-ssh](../plugins/agent-ssh/) | SSH profile emitter + verifier | `~/.copilot-extensions/apps/agent-ssh/` (`~/.agent-ssh/`) | `~/.local/bin/agent-ssh` | On-demand CLI; owns SSH profile modules, explicit static fleet target description and a read-only exact-session topology/profile snapshot (no probes or launch-time provisioning); ships static registrar manifests under `references/agent-dispatch/registrar/` discovered on demand by `agent-dispatch` |
| [agent-logger](../plugins/agent-logger/) | Session-logging CLI + writer agent + local/rescue sync sources | `~/.copilot-extensions/apps/agent-logger/` (`~/.agent-logger/`) | `~/.local/bin/agent-logger` | On-demand CLI + a scheduled `session-sync` (Windows task / Linux systemd timer); ships a static `references/cold-store-provider.json` manifest discovered on demand by `agent-bridge` |
| [agent-dispatch](../plugins/agent-dispatch/) | Task-queue engine + per-host coordinator + CLI/MCP | `~/.copilot-extensions/apps/agent-dispatch/` (`~/.agent-dispatch/`) | `~/.local/bin/agent-dispatch` | On-demand CLI + optional always-on coordinator and label-gated embody supervisor(s) (Windows tasks / Linux systemd units); discovers active plugin `references/agent-dispatch/registrar/` declarations on demand behind a TTL + mtime cache |
| [agent-index](../plugins/agent-index/) | Lightweight retrieval CLI + managed host companion | `~/.copilot-extensions/apps/agent-index/` (`~/.agent-index/`) + dispatch-owned host generations | `~/.local/bin/agent-index` | Explicit configured host service supervised and provisioned only by running agent-dispatch; independent warm engine unchanged |
| [agent-machines](../plugins/agent-machines/) | Machine-state reconciler CLI | `~/.copilot-extensions/apps/agent-machines/` (`~/.agent-machines/`) | `~/.local/bin/agent-machines` | On-demand CLI (no daemon, no `sessionStart` hook); reconciled explicitly or through its declared installer/readiness flow |
| [agent-vault](../plugins/agent-vault/) | Local secret store: CLI + vault service | `~/.copilot-extensions/apps/agent-vault/` (`~/.agent-vault/`) | `~/.local/bin/agent-vault` | On-demand CLI + a persistent vault daemon (Windows scheduled task / Linux systemd user unit); discovers registered repository configs directly (`repo_discovery.py`) without a `sessionStart` hook; ships a `vault-askpass` SUDO_ASKPASS helper |
| [budget-guidance](../plugins/budget-guidance/) | Current budget-posture CLI | `~/.copilot-extensions/apps/budget-guidance/` (`~/.budget-guidance/`) | `~/.local/bin/budget-guidance` | On-demand CLI and output-free [exact-session cue](../plugins/budget-guidance/docs/session-guidance.md); offline readings plus explicitly authorized [external readers](../plugins/budget-guidance/docs/external-readers.md); unconfigured budget remains unavailable |

### Payload-only plugins (no installer, no runtime)

| Plugin | Kind | Deployed as | Lifecycle |
|--------|------|-------------|-----------|
| [efforts](../plugins/efforts/) | Planning and execution skills, plus opt-in transactional agendas with ordered subqueues and context-qualified continuations | Marketplace payload (skills + assets + standard-library Python helper) | Loaded on demand when a skill matches; legacy execution remains explicit; no runtime to install; optional agency/Manager delivery is separately negotiated |
| [visions](../plugins/visions/) | North-star skills (`envisioning`, `visions-setup`) | Marketplace payload (skills + assets) | Loaded on demand when a skill matches; no runtime to install |
| [context-handoff](../plugins/context-handoff/) | Continuity writer + session **extension** + `/handoff` skill | Marketplace payload (scripts, extension, and skill; no per-plugin `sessionStart` hook) | `write_session_guidance.py` runs inside `agent-worktrees`' consolidated `sessionStart` pass (`session_dynamic_guidance.py`) and remains directly invocable standalone; extension is auto-discovered from the enabled plugin's `extensions/` dir |
| [customizing-copilot](../plugins/customizing-copilot/) | Customization and CLI-diagnostics skills (authoring skills, sub-agents, MCP servers, plugins, harnesses, review, startup hangs, module decomposition, agent hoisting, guidance-change A/B evaluation) | Marketplace payload (skills) | Loaded on demand when a CLI customization or startup-diagnostics prompt matches; no runtime to install |
| [copilot-extensions-harness](../plugins/copilot-extensions-harness/) | Consumer diagnosis, release checks and canonical repair boundary | Payload-only skills and static consumer projection | No hooks, agents or runtime; unrelated product tasks do not acquire source-maintenance scope |
| [copilot-extensions-maintainer](../plugins/copilot-extensions-maintainer/) | Optional contribution, review, release-triage and clean-room procedures | Payload-only skills, agents, static maintenance projections and scoped publication guard | `defaultEnabled: false`; enablement is availability, not authority; explicit source assignments can use repository docs without enabling it |
| [wsl-setup](../plugins/wsl-setup/) | WSL2 setup / troubleshooting skills | Marketplace payload (skills) | Loaded on demand when a WSL-setup prompt matches; no runtime to install |
| [harness-knowledge](../plugins/harness-knowledge/) | Stateless-harness → knowledge-repo binding skill (`binding-knowledge`) | Marketplace payload (skill + configurator script) | Loaded on demand when a harness-setup prompt matches; no runtime to install |
| [ai-attribution](../plugins/ai-attribution/) | Ambient publication-policy writer + publication/setup skills | Marketplace payload (dependency-free scripts + skills/docs/examples; no per-plugin `sessionStart` hook) | `write_session_guidance.py` runs live inside `agent-worktrees`' consolidated `sessionStart` pass (`session_dynamic_guidance.py`) and remains directly invocable standalone; setup reconciles the static fallback; detailed publication workflow loads on demand; no runtime to install |
| [agent-conduct-guidance](../plugins/agent-conduct-guidance/) | Independent ambient conduct modules and task-time procedures, including charter-bounded useful autonomy and persistent operator effect-scope pre-clearance; the plugin README owns the module list | Marketplace payload (always-on plugin rules + skills) | No grant broker, automatic tool approval or runtime; original evidence and current limits remain with existing effort/checkpoint/resource owners |
| [agent-roles](../plugins/agent-roles/) | Sustained fleet-monitor, pull-request-review and scoped issue-triage skills with charter templates and runbooks | Marketplace payload (skills + assets + always-on plugin rule) | Explicit adoption only; no scheduler, queue or daemon; existing owners retain authority, custody and completion |
| [agent-remote-driver](../plugins/agent-remote-driver/) | Independent headless Session Host core plus SDK extension; TCP broker and optional `acp.v1` WebSocket access | Marketplace extension payload; separate locked Python application | Plugin activation discovers the extension only. The optional installed app owns its user-mode service through the ordinary application build/install owner; its compact receiving export is TCP-only. Plugin-only activation does not provision that service, and default-mode promotion remains unqualified. |

Every runtime plugin is itself a **Python package** — its `src/` package plus
any vendored `libs/` — installed by its own `scripts/install.*` / `scripts/init.*`
with `uv venv` + `uv pip install <plugin_dir>`. `copilot plugin install/update`
only moves the marketplace payload; the runtime venv, compatibility management
wrapper, and service are deployed (and updated) by that installer step. The
payload-local agent shims move with the payload itself. The repo uses
**`uv`/`uv pip`** throughout
— not `uvx`, `uv tool install`, or `pipx`. The full payload-vs-runtime contract
lives in [install-contract.md](install-contract.md).

Agent Index's optional host `[store]` footprint is the narrow
[managed companion](patterns/managed-companion-runtime.md) exception: its own
installer provisions only the lightweight base/client package. The running
dispatch supervisor consumes an attributed declaration to build and select
immutable host generations; plugin commands and session hooks cannot install
or launch that host. Namespaced host integration is not yet supported.

Every runtime `agent-*` plugin also carries `payload-invocation.json`, generated
POSIX/PowerShell/CMD shims under its payload `bin/` or manifest `outputDir`, and
an `emit-command-catalog` pure contributor for standalone/fallback inspection.
Agent-facing skills resolve logical commands through the attributable session
glossary or session launcher directory rather than ambient `PATH`.
`~/.local/bin/agent-*` remains a legacy management compatibility surface while
runtime roots are still unqualified; repo/project binstubs remain the intended
machine-global command surface.

## Session-start consolidation & hot-path architecture

Across `copilot-extensions`, `agent-worktrees` owns the **single** runtime
`sessionStart` hook (reduced from 32 hooks across 15 plugins, enforced in CI by
`tools/test_session_start_consolidation_e2e.py` and
`tools/check-hook-architecture.py`):

1. **No `bootstrap-check` hooks at `sessionStart`.** Explicit installers and
   updates own runtime installation and upgrades; `agent-vault` and other
   services discover registered repositories directly from machine-level
   config (`plugins/agent-vault/src/agent_vault/repo_discovery.py`) rather than
   via session-start drop-in or version-check hooks.
2. **Cached on-demand service discovery instead of `register-*` hooks.**
   `agent-bridge` (`_plugin_provider_discovery.py`) and `agent-dispatch`
   (`_registrar_plugin_cache.py`) walk active plugin roots
   (`references/bridge-provider.json`, `references/cold-store-provider.json`,
   `references/agent-dispatch/registrar/`) directly on demand behind a
   thread-safe TTL + mtime/env-fingerprint cache, preferring live active
   plugins over stale legacy `*.d` drop-ins while preserving operator-authored
   drop-in compatibility.
3. **Single-hook launcher surface & static catalog consolidation.**
   `plugins/agent-worktrees/scripts/session_catalog_consolidator.py` runs in
   process inside `agent-worktrees`' `sessionStart` pass, materializing
   `$SESSION_STATE/.local/bin` command launchers across active plugins and
   writing the static command-catalog guidance files for the 7 static-only
   plugins (`agent-bridge`, `agent-containers`, `agent-logger`,
   `agent-machines`, `agent-mcp`, `agent-pull-requests`, `agent-vault`) with
   zero extra shell or Python spawns.
4. **Consolidated, cached dynamic session guidance & 16 KiB budget.**
   `plugins/agent-worktrees/scripts/session_dynamic_guidance.py` runs
   post-lifecycle within the remaining hook budget, executing the 7 dynamic
   writers concurrently via `sys.executable -B` (`CREATE_NO_WINDOW` on Windows)
   into launch-private staging with lock-serialized publication, launch-owner
   verification, `perf_counter()` deadline handoff strictly inside the outer
   cutoff, and identity-checked process-tree cleanup. Stable repo/machine-scoped
   outputs (`agent-codespaces`, `agent-index`, `agent-ssh`) are served from an
   input-keyed per-(plugin, version, cwd) disk TTL cache with zero subprocesses
   on warm starts (`AGENT_WORKTREES_DYNAMIC_GUIDANCE_REFRESH=1` forces refresh);
   live-state writers (`agent-dispatch`, `ai-attribution`, `budget-guidance`,
   `context-handoff`) always run fresh. `agent-worktrees`' own guidance file
   uses a 16 KiB budget with graceful `fit_guidance_budget` trimming rather
   than dropping the file at 4 KiB. Deployed helper scripts are kept in parity
   across `install.ps1`, `install.sh`, `installer.py`,
   `runtime_install_publication.HOOKS`, and `uninstall-profile.json`.
5. **Hot-path lock, batching, and shutdown-budget requirements (ongoing
   convergence).** `preToolUse`, `postToolUse`, `sessionEnd`, and background
   daemon loops are governed by
   [hook architecture](patterns/hook-architecture.md) and
   [cold-spawn latency budget](patterns/cold-spawn-latency-budget.md):
   shared-data locks must protect short state transitions only (never held
   across Git, subprocesses, network, or scans so hooks do not starve into
   `state-lock-busy`; dedicated singleton/cutover leases remain separate),
   repeated scans should cache with mtime/TTL invalidation and back off
   persistent failures, lookups should batch instead of spawning N per-item
   CLIs or multi-hop shell wrappers, and `sessionEnd` must fit inside Copilot
   CLI's 1.5 s shutdown budget. **Current adoption remains partial:** some
   existing daemon paths (such as `status-monitor` pane reconciliation under
   `state_lock` and cold-Python `sessionEnd` teardown) are still converging
   toward these requirements.

Agent Machines' Windows shim delegates to its plugin-owned payload runtime
dispatcher. That dispatcher owns first-use installer output and result
forwarding; the resolved-runtime path invokes the command directly. Its
[Windows provisioning diagnostics contract](install-contract.md#agent-machines-windows-first-use-diagnostics)
describes stream handling, encoding, and process/cleanup responsibilities.

The repository now also carries the non-operative
`libs/installer-readiness/` foundation for a later out-of-plugin configurator.
It defines plugin-owned installer/readiness metadata, joins enabled settings to
validated marketplace installation-cell receipts, and produces a validated
dependency plan without executing it. No runtime plugin publishes an adapter in
this slice, and no central orchestrator is introduced; each plugin's existing
self-provisioning path remains independent and authoritative.


## Install topology — marketplace to local paths

### New-footprint onboarding

The **new application footprint** (`~/.copilot-extensions/apps/<app>/`,
selected by `~/.copilot-extensions/install-footprint` containing `new`) is the
primary managed deployment topology. Fresh machines onboard through
[New-footprint machine onboarding](new-footprint-bootstrap.md)
(`install/new-footprint/bootstrap.{sh,ps1}`); existing legacy (`~/.<app>/`)
machines migrate in place via `worktree-manager footprint migrate`
([Footprint migration runbook](footprint-migration.md)) without stopping SSH
or active Copilot sessions. The legacy Worktree Manager bootstrap
(`worktree-manager/bootstrap.{sh,ps1}`) remains intact so unmigrated machines
keep functioning on the legacy footprint until migrated.

The onboarding flow divides responsibility at the incoming Manager:

1. **Bootstrap discovers before it writes.** After downloading its tools,
   it inspects the new footprint's source root, registered projects and local
   knowledge pairings. It accepts a harness remote (preferred) or local checkout
   via argument or `HARNESS_REPO`, reuses a matching registered checkout or
   clones under the selected source root (default `~/src`), refreshes registered
   harnesses without discarding local changes, and registers the requested
   harness before reading install-source policy.
2. **Bootstrap resolves one promoted install-source before installing Manager.**
   The bootstrap download revision does not select the installed version.
   Resolve the configured promoted install-source (an explicit
   `--promoted-footprint` / `COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT` /
   `~/.copilot-extensions/promoted-footprint-override.json` local promoted
   footprint, or a promoted remote `main` commit). Install Manager from that
   promoted source. On a fresh machine with no harness input, install Manager
   alone and leave the registry empty.
3. **The incoming Manager owns onboarding.** Preserve any machine-local
   pairing. For an unbound harness, accept an explicit knowledge-repository
   environment input or look up default pairings, then verify access and
   establish the local binding.
4. **Manager hoists plugins and stages the union.** Use each registered
   harness's effective settings, paired knowledge overlays and target machine
   policy to determine required services and dependencies. Stage the complete
   union from the selected promoted footprint before activation.

### Source footprints vs. promoted footprints

The suite strictly separates **source footprints** (raw development checkouts
on `dev`, PR branches, or trees with unconsumed `.changefiles/` — **never**
valid install-sources) from **promoted footprints** (the only valid
install-sources):

- **Official promoted `main` releases** carry `.github/release-pipeline-state.json`
  and consume verified pre-built wheels from published GitHub Releases.
- **Machine-local promoted footprints** are built atomically from committed Git
  objects by `tools/local_promoted_footprint.py` into a **constant target
  directory** (`<root>/{apps,wheels,source,marketplace,install-source.json,promoted-footprint.json}`),
  with transactional rollback backups in sibling `<parent>/.<output>.backups/`
  (`--restore`), shared read/write leases (`<parent>/.<output>.rw.lock`),
  fail-closed `.local-promotion-in-progress.json` recovery, scheduled 3-slot
  pruning (`--prune-only`, respecting active footprint and live-session leases),
  and pure-schema git-excluded `<checkout>/.github/copilot/settings.local.json`
  marketplace overlays (`agent-worktrees refresh-promoted-overlays`) whose
  ownership ledger lives outside `~/.copilot/` in
  `~/.copilot-extensions/agent-worktrees/promoted-footprint-overlays.json`.
- **Standalone verification:** `python3 tools/runtime_smoke_test.py` validates
  an installed host (locally or over `--ssh <alias>`) in `<=5 min` with zero
  installs.

For artifact ownership across new and legacy footprints and canonical
installer-equivalent repair boundaries, use the
[installation footprint reference](installation-footprint.md).

### Python installation: target and current adoption

The [managed-Python contract](install-contract.md#project-owned-managed-python)
requires each Python project to declare its version and explicit setup to let
`uv` manage the interpreter and environment, independent of system/user PATH
Python. This includes the foundation needed before Python installation helpers
can run. Runtime dispatch still uses the selected completed environment, not
ambient Python or an interpreter-acquiring ordinary launch.

Every app launcher is a migration target: use `uv` from PATH and let it select
Python for the declared project, rather than assuming any installed Python
location. Application-generation resolution and interpreter selection are
separate responsibilities.

**Current implementation is mixed:** wheel/application construction already has
explicit interpreter inputs, while legacy evaluator and pre-runtime bootstrap
paths still select or require host Python. This architecture revision does not
change those paths. Their migration and cold/offline/version-coexistence
qualification remain open in the existing
[installation plan](https://github.com/ThomasMichon/copilot-extensions/blob/dev/efforts/active/source-managed-runtime-installs/managed-python.md);
the [legacy selector description](install-contract.md#path-python-evaluator-bootstrap)
records current behavior, not an exemption from the target.

### Replacement lifecycle: target and current adoption

The installer's
[authoritative runtime replacement](../visions/installer/README.md#authoritative-runtime-replacement)
is the durable target for installer bugs, efforts and implementation reviews.
Explicit/manual update is an authoritative runtime replacement, not a request
for permission from the incumbent. Old recovery/ZDD, custody/provenance,
capability support and stale transaction/queue state cannot veto it; only
automatic updates are subject to automatic-maintenance inhibition.
Bounded internal write coordination cannot become a persistent live-writer
refusal or separate operator-recovery demand. Required state-preserving data/
schema migrations remain part of real incoming readiness, not optional legacy
recovery.

The target success boundary is all requested incoming versions actually ready
and running where required, with every applicable current-version pointer,
route, launcher and service/task registration selecting them. Outgoing central
services use kill-by-default replacement. Without reliable handoff, the
outgoing service and its owned daemon tree are force-stopped before incoming
startup; a reliable path gets one bounded attempt, then forced cutoff if it
does not settle. Old locks, schema/handoff failure and drain delay cannot block
startup. Artifact/registration cleanup remains independent, not a long-grace
substitute for activation-time cutoff. At mutation time, current selection,
native identity, installation and central-service role exclude later/reselected
generations, session hosts/keepers, session-owned Bridge/agent processes,
foreground clients and unrelated processes. Configuration, credentials,
repositories, worktrees, sessions and databases are retained.
Conflicting work admission may close/transfer or be excluded before incoming
serving readiness; do not make that transfer wait for installation completion,
voluntary predecessor exit or indefinite old-lease release.

The incoming construction target is quick copying, a pure UV/wheel-backed
physical environment and simple app setup before cutover, without repeated
fingerprint/admission rejection gates during construction/setup. Authentic input
selection and actual copy/setup/health failures remain separate obligations.

**Current implementation, not target qualification:**
Current Worktrees asynchronous installation already separates ready successor
publication from predecessor drain/exit and retains canonical retirement custody
with the selected resident. Before promotion, the new resident attempts a bounded
`successor-handoff` notice to its exact predecessor; receipt does not close old
admission. After serving readiness, it persists a five-minute retirement deadline
separately from the legacy custody record. Its existing reconciliation loop
attempts native forced retirement after expiry, under current cutover/route
authority, without making installation wait for old exit. Unconfirmed cleanup
retains runtime and process custody. Removal of incumbent-admission/queue fences
and adoption of the current kill-by-default cutoff remain realization work.
Resident-owned retirement custody and grace describe the older implementation;
they do not qualify the current bounded-attempt/forced-cutoff target.
Current compatibility paths and native cleanup tests do not qualify the whole
contract. The [install contract](install-contract.md#authoritative-replacement-and-completion)
records this distinction; other services adopt independently. Real source/build,
authentication, I/O and incoming-health failures remain failures.

Each plugin is vendored by the Copilot CLI into `installed-plugins/`, then its
installer deploys a self-contained runtime under `~/.agent-*`. **At run time
nothing depends on a git checkout of this repo.**

```mermaid
flowchart TB
    MP["Marketplace<br/>ThomasMichon/copilot-extensions<br/>(.github/plugin/marketplace.json)"]
    subgraph IP["~/.copilot/installed-plugins/copilot-extensions/"]
      direction LR
      AW["agent-worktrees/<br/>scripts • src • skills • hooks.json"]
      AB["agent-bridge/<br/>scripts • src • libs/ssh-manager"]
      AC["agent-codespaces/<br/>scripts • src"]
      AN["agent-containers/<br/>scripts • src"]
      AM["agent-mcp/<br/>scripts • src"]
      AS["agent-ssh/<br/>scripts • src • contract"]
      AL["agent-logger/<br/>scripts • src"]
      AD["agent-dispatch/<br/>scripts • src"]
      AV["agent-vault/<br/>scripts • src"]
      AI["agent-index/<br/>scripts • src"]
      AK["agent-machines/<br/>scripts • src"]
      PO["efforts/ • visions/ • context-handoff/ • customizing-copilot/ • copilot-extensions-harness/ • wsl-setup/ • harness-knowledge/ • ai-attribution/ • agent-conduct-guidance/ • agent-roles/ • agent-remote-driver/<br/>(payload-only: skills / hooks / extension)"]
    end
    subgraph RT["Local runtimes"]
      RW["~/.agent-worktrees/<br/>versions/ • current-version • bin"]
      RB["~/.agent-bridge/<br/>versions/ • current-version • config.yaml • sessions.db"]
      RC["~/.agent-codespaces/<br/>versions/ • current-version"]
      RN["~/.agent-containers/<br/>versions/ • current-version • leases/holds • rescues"]
      RM["~/.agent-mcp/<br/>versions/ • current-version • deploy-manifest.json"]
      RS["~/.agent-ssh/<br/>versions/ • current-version • deploy-manifest.json"]
      RL["~/.agent-logger/<br/>versions/ • current-version • digests • sync task"]
      RD["~/.agent-dispatch/<br/>versions/ • current-version • queue db • coordinator • supervisor profiles"]
      RV["~/.agent-vault/<br/>versions/ • current-version • secret store service"]
      RI["~/.agent-index/<br/>versions/ • current-version • service + engine"]
      RK["~/.agent-machines/<br/>versions/ • current-version"]
    end
    CAT["sessionStart command glossaries<br/>logical command → exact payload shim"]
    BIN["~/.local/bin/<br/>legacy agent-* management wrappers + project binstubs"]
    MP --> AW --> RW
    MP --> AB --> RB
    MP --> AC --> RC
    MP --> AN --> RN
    MP --> AM --> RM
    MP --> AS --> RS
    MP --> AL --> RL
    MP --> AD --> RD
    MP --> AV --> RV
    MP --> AI --> RI
    MP --> AK --> RK
    MP --> PO
    AW --> CAT
    AB --> CAT
    AC --> CAT
    AN --> CAT
    AM --> CAT
    AS --> CAT
    AL --> CAT
    AD --> CAT
    AV --> CAT
    AI --> CAT
    AK --> CAT
    RW --> BIN
    RB --> BIN
    RC --> BIN
    RN --> BIN
    RM --> BIN
    RL --> BIN
    RD --> BIN
    RV --> BIN
    RI --> BIN
    RK --> BIN
    AC -.->|providers.d/ manifest → provider command over process boundary| RB
    AN -.->|providers.d/ manifest → provider command over process boundary| RB
```

> The `PO` node — `efforts`, `visions`, `context-handoff`, `customizing-copilot`,
> `copilot-extensions-harness`, `wsl-setup`, `harness-knowledge`, and
> `ai-attribution`, `agent-conduct-guidance`, `agent-roles`, and
> `agent-remote-driver` —
> deploy entirely from the marketplace payload — no installer, no
> `~/.agent-*` runtime, no binstub.

The Driver's independently installed Python application is separate from that
extension-only activation. Its Python implementation lives in the ordinary
[`copilot-driver-core` shared library](../libs/copilot-driver-core/README.md);
Bridge and the Driver application consume the same canonical distribution.
New keyed Bridge launches export its canonical Host
into retained runtime storage, with no executing Bridge/Worktrees/Manager
dependency. Existing receiving adapters retain their supported TCP contracts.
Fresh portable mux receiving ships the same compact executable in its existing
support archive and selects headed CLI support before native creation. Its
original attempt retains the common broker and launch-bound extension, private
socket and registration; reuse and uncertain creation never enter a direct
Copilot fallback.
See the [Driver application](../plugins/agent-remote-driver/README.md#independent-session-host-application)
and [ACP WS boundary](../plugins/agent-remote-driver/docs/session-host-websocket.md).

### Agent-facing invocation and command glossaries

The payload that contributes an operational skill also contributes the command
that skill uses. `hooks.json` emits a small structured catalog mapping each
logical command id to the exact payload-local `argv`; consumers append arguments
and never reconstruct the path, scan installed marketplaces, or substitute a
same-named global wrapper.

Static prose may refer to a sibling's logical command, but never to that
sibling's payload or runtime path. The sibling owns and emits its mapping. A
missing or ambiguous mapping is unavailable, not a reason to fall back to
`PATH`.

The marketplace-owned startup stack is declared rather than inferred. Plugin
hooks retain ownership of their own side effects and guidance, and no custom
cross-plugin authority coordinates, caches, spills, or reruns those
contributions. Guidance that must reach the agent uses the
[session-scoped dynamic guidance](patterns/session-scoped-dynamic-guidance.md)
pattern: a checked-in pointer directs the agent to the exact session's
file. Native host-composed `additionalContext` may become the preferred
dynamic convergence path only after behavior is proven at the supported
version floor.

On current Copilot CLI hosts, a successful `sessionStart` `additionalContext`
result is not written into the durable local timeline as part of the persisted
`system.message`. The first model request instead receives it as a synthetic
user input immediately before the transformed user prompt. Continuations within
that response chain inherit it through the model API's `previous_response_id`,
so the host does not resend it with every tool continuation. A resumed process
reconstructs the local timeline and runs `sessionStart` again to rehydrate this
ephemeral input.

This makes resume robustness distinct from ordinary aggregation. Follow-up
[#1508](https://github.com/ThomasMichon/copilot-extensions/issues/1508)
proposes a fail-closed `userPromptTransformed` recovery path. Unlike command
`userPromptSubmitted` output, which the host discards, a transformed-prompt
replacement is model-facing, stored in session history, and replayed on resume.
The recovery path would re-prove current trust, authority, cwd, and active-stack
identity before adding one compact load-before-action pointer; session-state
receipts record computation and fallback application, never claim that the
model consumed startup context.

Command glossaries are static breadcrumbs. They contain command ownership and,
at most, stable bounded machine/repository pivots. Worktrees, sessions, leases,
health, providers, and live agents are queried on demand because an initial
snapshot would stale immediately. In particular, agent-bridge emits its command
mapping rather than a worktree/session catalog; its CLI discovers the live
service endpoint and topology when invoked.

### Context handoff composition

`context-handoff` is payload-only, but its integrated lifecycle composes two
optional sibling capabilities without absorbing their responsibilities:

- `agent-worktrees` remains the authority for session/worktree identity,
  process ancestry, mux ownership, candidate association, succession, head
  movement, title updates, and identity-bound process retirement.
- `agent-dispatch` is an optional durable handoff store. A managed worktree and
  reachable coordinator produce a pinned task; otherwise a resolvable managed
  worktree or adopted anchor uses a one-time file in machine-local worktree
  state.
- An active effort is optional objective context. It selects a compact
  effort-backed relay, but neither an effort nor a knowledge repository is a
  handoff storage or lifecycle dependency.

The full continuation is persisted before launch. The successor receives only
a bounded, single-line locator: task summary, `/consume-handoff`
recommendation, and one short opaque task/file recovery locator. Executable
source and shell commands never enter the seed. Copilot creates no successor
session until that initial prompt is submitted, so startup records only a
candidate association. Explicit consumption checkpoints the baton and
acknowledges the successor before succession/head movement, title update, and
verified predecessor retirement.

Extension and extension-free flows share the same SDK-free core. Cross-plugin
calls never use ambient `PATH` to select the sibling payload or its Python
runtime: they resolve the owning sibling payload inside the same
provenance-checked marketplace installation cell. On Windows and POSIX, the
payload resolver may locate or provision that authoritative runtime, but the
actual command runs as direct, isolated, UTF-8 Python argv with inherited
`PYTHONPATH`/`PYTHONHOME` removed. Prompt, title, and payload text therefore
never become batch source or pass through a shell-to-native argument
re-serialization boundary.

The complete lifecycle and invocation contract is
[`patterns/context-handoff-lifecycle.md`](patterns/context-handoff-lifecycle.md).
Plugin-specific behavior, degraded modes, and evaluation evidence are in the
[`context-handoff` README](../plugins/context-handoff/README.md).

The complete authoring pattern is
[runtime-agent-plugin](patterns/runtime-agent-plugin.md). The current roster is
guarded by `libs/payload-invocation/tests/test_agent_plugin_coverage.py`.

Key rule: the **agent-codespaces and agent-containers commands are owned by
their own plugins**; agent-bridge never re-points or imports them. Bridge
provider registration is an explicit management boundary and currently requires
the legacy machine-global `~/.local/bin/<name>` wrapper, not a session-glossary
entry; registration skips the provider when that wrapper is absent. Each
provider drops a small JSON manifest into
`~/.agent-bridge/providers.d/<name>.json` from its own `sessionStart` bootstrap
hook, and the daemon scans that directory and drives the provider command
**over a process boundary** (`<command> namespace-list` / `namespace-resolve …`).
The daemon runs from its own isolated versioned venv where a provider package is
neither importable nor on `PATH`, so this seam never depends on importing the
provider — a malformed or missing manifest is simply skipped with a warning
(discovery never raises). This keeps one canonical CLI per plugin and avoids
version skew. agent-mcp is standalone: no bridge integration or resolver. Its
agent-facing skills use the payload command glossary; static `mcp-servers`
startup remains an explicit compatibility boundary during migration.

**Cold-store providers** are a second, sibling provider *kind* (see
`visions/plugins/agent-bridge` §Concepts/*cold-store providers*), keyed by
**capability** rather than address namespace: they answer "give me this
session's content" when the daemon's own live session ledger has nothing for
a requested ID. A cold-store provider drops its manifest into
`~/.agent-bridge/cold-store-providers.d/<name>.json` (schema: `capability`,
`command`, plus the same `plugin`/`plugin_root` attribution fields as a
namespace provider) and the daemon drives `<command> session-fetch
<session-id> --json` over the same process-boundary discipline. The verb's
exit-code contract: `0` = found (stdout is `{"session": {...}, "events":
[...]}`, with `session.session_id` required and matched against the request),
`3` = not found (a legitimate miss, never an error), anything else = a
provider error that is logged and treated as "this provider could not
answer" — never raised to the caller. `GET /api/v1/sessions/{id}`,
`GET /api/v1/sessions/{id}/transcript`, and
`GET /api/v1/worktrees/{id}/sessions/{session_id}/transcript` all fall
through to a registered `session-fetch` provider once their live answer has
nothing for the requested session — the bare metadata/transcript routes
when the live ledger misses (a bare session may have no `worktree_id` at
all, so there is no owning agent to resolve through in the first place),
the worktree-scoped transcript route when there is no live owning agent for
the worktree at all *or* the owning agent's own local session-state has
nothing for that session (its `session-transcript` verb answers an absent
session with an empty list, not an error). All three mark the cold-store
answer `read_only`/`at_rest` in their existing response shape.
`GET /api/v1/worktrees/{id}/sessions` (the worktree-scoped *listing*) does
**not** fall through to a cold-store provider yet — the cold-store contract
is session-ID-keyed (`session-fetch <id>`), not worktree-keyed, so there is
no provider verb to enumerate a worktree's sessions; adding one is a
follow-up slice, not a wiring gap in the existing mechanism.

A separate `GET /api/v1/worktrees/{id}/lineage` route shells to
`<project> worktree-lineage --worktree <id> --json` and forwards its graph
verbatim: the current head, every session with its predecessor/successor,
the head-transition history, and the handoff ledger (each entry carries its
own `state`, so a caller can tell a genuine **fork** — more than one
simultaneously `pending` handoff — from ordinary resolved/cancelled
history). This reuses agent-worktrees' own already-bounded, already-tested
`lineage_surfaces.worktree_lineage` surface rather than re-deriving
fork/lineage semantics in the bridge from the plain session list (an
earlier draft of this route tried exactly that, using the unfiltered
`handoffs` history instead of the `pending`-filtered/`state`-aware view —
caught by review before merge).
agent-logger is the reference cold-store provider (see its own plugin docs);
`agent-bridge doctor` reports findings for both `providers.d` and
`cold-store-providers.d`.

## Ports

Endpoint owners publish live discovery state rather than assigning a universal
port map. Explicit port pinning and documented compatibility routes are
component-specific; the table below distinguishes live discovery from
explicit pinning and compatibility fallbacks.

| Port | Owner | Purpose |
|------|-------|---------|
| **dynamic** (ephemeral) | agent-bridge daemon | HTTP API the CLI talks to. Binds an OS-assigned port and publishes it to the routing table (`active.json`); clients resolve it there — `agent-bridge status` reads the live port. The former fixed **9280/9281** (Windows/WSL) is retired as a default; a positive `port:` in `config.yaml` (or `--port`) still pins one, and `9280` remains only a last-resort client fallback. |
| **dynamic** (ephemeral) | agent-bridge elevated sub-daemon | Windows admin sub-daemon publishes its live endpoint in its own elevated routing table. Clients discover that port; `9281` is the legacy compatibility fallback when no active table is published. See the [endpoint owner](../plugins/agent-bridge/src/agent_bridge/elevated.py). |
| **dynamic** by default | credential relay hosted by agent-bridge | `credentials.relay_port: 0` selects an OS-assigned port published by the daemon; agent-codespaces follows it for the SSH reverse-forward. A positive value pins a port; `9857` is only a last-resort compatibility fallback. See the [relay owner workflow](../plugins/agent-codespaces/skills/codespaces-lifecycle/SKILL.md#credential-relay). |

## Agent plugins vs harness plugins — and two senses of "harness"

The word **harness** lands in two unrelated places; keep them apart:

1. **A harness _plugin_** — a payload-only `<repo>-harness` plugin whose skills
   teach an agent how to consume *one specific repo* safely.
   `copilot-extensions-harness` is the reference implementation, with optional
   source procedures in `copilot-extensions-maintainer`:
   enable it in a control repo instead of hand-writing a per-repo narrative.
   Authoring one is the **`customizing-copilot:authoring-harness-plugins`** skill's job.
2. **A control-_harness_ repo** — *your own* control-plane repo (a dotfiles-style
   hub) that drives Copilot sessions across many repos and machines. Building one
   is the **`customizing-copilot:building-harnesses`** skill + the
   [harness runbook](harness-runbook.md); its config lives in
   [§ The control-harness repo](#the-control-harness-repo) below.

Neither is an **agent / runtime plugin** — the `agent-*` plugins
(agent-worktrees, agent-bridge, agent-mcp, …) that actually *do* work: isolate
worktrees, bridge messages, wrap MCP servers. In the patterns vocabulary those
are **runtime CLI** or **runtime service** shapes, whereas both a
`<repo>-harness` plugin and the planning/authoring plugins (efforts, visions,
customizing-copilot) are **payload-only**. The full taxonomy is
[docs/patterns § Plugin shapes](patterns/README.md#plugin-shapes).

## The control-harness repo

A control repo can supply shared policy and topology to selected mesh plugins;
it is one composition choice, not a prerequisite for every plugin.
`my-control-harness` below is a **hypothetical example**, not a shipped harness
or fixed identity. Where each config file
belongs — in the repo (committed) vs machine-local (`~/`) — is laid out in
[Configuration — In the Repo vs On the Machine](configuration.md).

```mermaid
flowchart LR
    subgraph Repo["my-control-harness (your control repo)"]
      MY["machines.yaml<br/>(machines + SSH)"]
      AG["acp-agents.json<br/>(agent definitions)"]
      CY[".agent-codespaces/config.yaml<br/>(Codespace overrides + relay policy)"]
      CN["containers.yaml<br/>(fleet defaults)"]
    end
    MY --> WT["agent-worktrees<br/>(terminal/SSH targets)"]
    MY --> BR["agent-bridge<br/>(machine topology)"]
    AG --> BR
    CY --> CSp["agent-codespaces<br/>(create + relay)"]
    CN --> CTp["agent-containers<br/>(fleet + lease)"]
    Repo -.->|provisioned into each CodeSpace| GH["GitHub Codespaces"]
```

- `agent-worktrees register` → project binstub + worktree root.
- `agent-bridge config adopt` → a topology profile pointing at `machines.yaml`
  + `acp-agents.json`.
- `agent-codespaces config adopt` → registers a repo that carries a
  supplementary `.agent-codespaces/config.yaml` so it is read live on every
  operation. **Most repos need no config** — machine/location defaults, the
  `/workspaces/<basename>` checkout, and the git-credential relay are all
  convention-derived; adopt only a repo that deviates.
- `agent-containers` reads `containers.yaml` (resolved via
  `$AGENT_CONTAINERS_CONFIG`,
  `<repo>/.copilot-extensions/agent-containers/containers.yaml` (canonical;
  legacy bare `./containers.yaml` remains readable), or
  `~/.agent-containers/containers.yaml`) — keep it in the control repo to share
  fleet defaults. Mutable coordination state defaults to
  `~/.agent-containers/`; a
  Windows/WSL pair intentionally sharing one Docker provider can set the same
  filesystem-visible `$AGENT_CONTAINERS_STATE_DIR` so admission records remain
  atomic across both environments.

> agent-mcp's transport configuration is **per-agent**, not dependent on the
> mesh topology — preferably **in-repo** (`--config .copilot-extensions/agent-mcp/agents/<name>.mcp.yaml`)
> for repo-scoped agents, or **user-global** under `~/.agent-mcp/bridges/<name>`
> for personal/cross-repo MCPs.

See [machine-config](../plugins/agent-bridge/docs/machine-config.md) for the
file formats and [codespaces-setup](../plugins/agent-codespaces/skills/codespaces-setup/SKILL.md)
for `.agent-codespaces/config.yaml`.

## Credential relay

The relay forwards selected host credentials to a CodeSpace on request rather
than requiring baked-in PATs. All requests pass a
policy gate (action allowlist + per-source host/resource allowlists).

```mermaid
sequenceDiagram
    participant Space as CodeSpace (git / gh)
    participant Tunnel as SSH reverse tunnel (live port)
    participant Relay as Credential relay (host)
    participant Src as Source (GCM / gh auth / az)
    Space->>Tunnel: git-credential request
    Tunnel->>Relay: forward to discovered loopback endpoint
    Relay->>Relay: policy gate (action + host/resource allowlist)
    Relay->>Src: fetch credential
    Src-->>Relay: token
    Relay-->>Tunnel: token (never logged)
    Tunnel-->>Space: token
```

| Source | Action | Backed by | Default |
|--------|--------|-----------|---------|
| `git-credential` | `get`/`store`/`erase` | local Git Credential Manager | on |
| `gh-auth` | `get-github-token` | `gh auth token` | on |
| `az-login` | `get-azure-token` | `az account get-access-token` | **off** (high-trust; opt-in) |

## Communication paths

```mermaid
flowchart TB
    A["Copilot CLI session<br/>(host machine)"]
    A -->|"agent-bridge send local"| L["Local agent<br/>(another worktree, subprocess)"]
    A -->|"agent-bridge send dev-wsl"| R["Remote agent<br/>(SSH to another machine)"]
    A -->|"agent-bridge send codespace:name"| C["CodeSpace agent<br/>(auto-start + SSH + relay)"]
    A -->|"agent-bridge send container:name"| N["Container agent<br/>(docker exec + gh token)"]
```

- **Local** — no SSH; the bridge spawns a subprocess (optionally in a fresh
  worktree via the agent's `project`).
- **Remote** — SSH to a machine declared in `machines.yaml` with
  `ssh.ready: true`.
- **CodeSpace** — agent-codespaces resolves `codespace:<name>` (by raw **or**
  friendly/display name; the `codespace:` prefix is optional), auto-starts a
  Shutdown CodeSpace, opens SSH with the relay tunnel, and the bridge spawns
  `copilot --acp` inside it.
- **Container** — agent-containers resolves `container:<name>` to a local
  trust-profiled venue. Trusted development members retain SSH plus host
  credential projection; restricted members use direct `docker exec`, admit no
  host authority, and gate destructive replacement on confirmed-idle liveness
  plus an atomic host-owned rescue of allowlisted session evidence. A trusted
  fleet may run on an external runtime driver instead of Docker
  ([`runtime-drivers.md`](../plugins/agent-containers/docs/runtime-drivers.md));
  the resolver and leases are unchanged and dispatch routes through the driver.

> **Note:** agent-mcp has no `agent-bridge send` path — it is not an inter-agent
> transport. It is wrapped directly by an agent's `mcp-servers` config to expose
> an authenticated upstream MCP server over local stdio.

## Agent-dispatch queue + supervisors

`agent-dispatch` supplies the portable queue/lease authority agents coordinate
through: a per-host loopback coordinator (`agent-dispatch serve`), a CLI and MCP
surface, SSE events, and optional always-on supervisors that turn queued,
label-gated tasks into autonomous bodies. The coordinator owns queue state;
the separate supervisor daemon merges stored registrations and discovered
declarations with operator overrides, then manages producer and worker-lane
subprocesses. Each worker lane performs its own eligibility/capacity sweep and
records reservations before invoking a backend. Coordinator garbage collection
is not that allocation sweep, and an alive supervisor process does not prove
its lane is advancing. Legacy env-profile launchers remain a separate
configuration path. The
[spawn supervisor guide](../plugins/agent-dispatch/docs/spawn-supervisor.md#coordinator-supervisor-daemon-and-worker-lanes)
owns the process, routing and observability details.

Current spawn reservation is separate from the embodied worker's task claim.
The [current-versus-target assignment model](../plugins/agent-dispatch/docs/spawn-supervisor.md#assignment-lifecycle-current-versus-target)
distinguishes that implementation from the intended pool-owned `CLAIMED`
startup transaction and links its reviewed-repair proposal; the target is not
an installed behavior claim.

Producer creation can be fenced by a coordinator-owned, durable generation over
one permanent canonical repo-lane + source scope. An optional immutable required
label binds a protected pool back to that source: carrying the label through an
alternate or omitted source is rejected, while omitting the label leaves
otherwise unrelated sources outside the protected pool. Duplicate label
ownership anywhere on one coordinator is rejected: a managed label has exactly
one owning repo+source scope. Handoff first refuses nonterminal pre-fence or
mismatched label rows with bounded `scope_not_quiescent` diagnostics, and claim
revalidates persisted generation and accepted-request provenance before
protected work can run. Rejected claim candidates emit a one-shot,
fingerprinted `producer.claim_rejected` event instead of disappearing silently.
Compare-and-swap handoffs require a coordinator-only control bearer, retire
generation N permanently, activate N+1, mint a one-time high-entropy creation
capability, and retain only its hash. The control bearer is also accepted as a
superset queue credential. Managed creates prove their named generation's
capability and carry a separate request id recorded in a durable ledger; exact
retries return the accepted task after terminal completion or generation
retirement, while new request ids retain ordinary repo-scoped `dedup_key`
terminal release; a managed dedup collision against an ordinary or differently
fenced row is rejected before request-ledger insertion. Producer identity is
metadata rather than authority. Normal claim surfaces require an explicit or
resolved repo lane; coordinator-wide supervisors opt into a distinct
`all_repos=true` administrative mode. CLI,
REST, stdio MCP, and
coordinator-hosted MCP expose the same status/handoff primitive and structured
rejections; bounded content-free events make transitions and rejected creates
observable without exposing task content, capabilities, or control credentials.

Its nine-state lifecycle includes explicit owner-preserving **suspended** work:
`started → suspended` parks a dormant, non-claimable task without losing its
owner/session or durable context; `resume` wakes that same owner, while `release`
clears ownership and requeues it for replacement embodiment. Suspended tasks are
outside liveness GC and supervisor capacity/retry accounting.

Steer and explicit-resume wakeups use a SQLite transactional outbox. The task
transition, steer payload, and deterministic wake operation commit together;
the coordinator loop drains that outbox with restart recovery and exponential
backoff. A generation/owner-session/status fence retires stale work, while the
stable operation id is propagated as the bridge delivery idempotency key. Wake
claims are restricted to the active routed coordinator and carry a delivery
lease, so cutover promotion recovers interrupted work without allowing a
passive candidate to steal an in-flight delivery. The bridge atomically
rechecks the captured owner-session identity when it enqueues the wake.

Local ordinary headless workers use Bridge keyed create without a prompt,
store/read back the exact returned identities, then send the initial task under
its native-conversation fence. Bridge internally allocates or resolves the
workspace before native startup. The explicit acquisition/CLI path instead
records a prepared workspace before asking Bridge to acquire its session.
These remain distinct paths; Bridge's separate venue `create --cli --detach`
interface is not a keyed-creation substitute. Workspace allocation and terminal
reclamation remain ground-layer responsibilities. The task's queue lane and
worker's execution project are separate identities; allocation and acquisition
must retain the same execution workspace. See the
[shared workspace contract](patterns/workspace-allocation-and-session-acquisition.md)
and [local session acquisition guide](../plugins/agent-dispatch/docs/session-acquisition.md).
Ground `create --creation-key` retains allocation intent and its original
owner-qualified result. Local worktree-backed bridge creation composes that
same boundary with durable native embodiment and first-turn admission;
unsupported keyed venues refuse explicitly. Dispatch binds the execution
project before effects and derives its allocation key from durable logical
task identity plus an explicit revision, never the reservation attempt or
ordinary claim generation. In fleet mode,
`agent-dispatch supervise --pool host-a,host-b [--origin <alias>]` keeps the
reservation and task lease on the origin coordinator while spawning only the body
on the first live pool host; the default fleet body is still CLI/mux, and
`--headless` switches the whole fleet to headless agent-bridge ACP sessions on
the pool host (`agent-bridge create <agent> "<fleet seed>" --no-wait`). Headless
fleet bodies record no worktree handle; bounded sweeps settle their reservation
when the task reaches a terminal state. Details live in
[agent-dispatch spawn supervisor](../plugins/agent-dispatch/docs/spawn-supervisor.md).

## Resource obligations & accountability

A worktree **answers for every resource it allocated before it may finalize**.
Anything a worker brings into being on the harness's behalf — a cross-repo
worktree, a borrowed CodeSpace or container, a bridge session — is an
**obligation** it carries until that resource is **closed out**. `finalize` is
the join point where those obligations are asserted clear, so finalizing never
silently orphans a half-finished CodeSpace, an un-merged cross-repo branch, or a
bridge session left mid-flight. (Effort: `resource-obligation-settlement`;
umbrella dotfiles#1081; parent `git-ref-resource-leases`.)

### Coordination readiness — identity before ownership

Before a worktree or provider creates an outbound claim, lease, owner-linked
child, or externally hosted resource, agent-worktrees resolves the qualified
owner project's durable coordination identity. `coordination-readiness` emits a
version-1 JSON result with `ready`, a stable `code`, bounded `state_root`
metadata, and actionable `error` text. A project that requires external state
returns `knowledge_binding_required` when no knowledge repository is bound and
`state_root_resolution_failed` when the bound/owner project cannot be resolved.
Normal self-hosted projects remain ready.

The check precedes claim-ledger writes, handoff reservations, pending `run`
claims, child subprocesses, source preparation, Git worktree creation, Git-ref
lease I/O, and CodeSpace claim/transport work. A lease-origin override cannot
bypass required binding: new acquisition accepts it only when it identifies the
bound state repository, whose checkout continues to provide account-scoped Git
authentication.

The boundary is acquisition-only. Claim/lease inspection and teardown remain
available, and an existing lease can renew or release through its original
explicit/carried origin during a later binding outage. agent-codespaces consumes
the preflight only when an agent-worktrees owner reference participates;
agent-bridge forwards that reference for Session-Host dispatch. Missing, older,
malformed, unversioned, or incompatible optional peers preserve standalone
provider behavior; only a compatible explicit rejection blocks. Direct
agent-containers fleet admission remains provider-local and independent.
An embedding lease acquisition reports the versioned rejection on exit `5`;
agent-codespaces carries a compatible provider rejection as exit `78`, which
agent-bridge turns into a distinct `codespace_coordination_rejected`
failed-session event before establishing the Session-Host transport.

The reusable contract is documented in
[`state-root-bound coordination`](patterns/state-root-coordination.md).

### Disposition — the lien on each outbound claim
Every outbound resource in a worktree's claim ledger
(`agent_worktrees.tracking.ResourceClaim`) carries a **disposition** — the three
values live in `agent_worktrees.obligations`:

- **`active`** — the resource still carries live/unsettled work. **Blocks
  finalize.** A missing/unknown value normalizes to `active` (adoption-safe: an
  un-annotated obligation stays conservatively blocking).
- **`at-rest`** — the *work* is safe (merged / off-box / itself finalized); the
  resource may persist. **Does not block.**
- **`released`** — the *claim* is torn down (its lease tombstoned).

The key decoupling: **`at-rest` is a property of the _resource_; `released` is a
property of the _claim_.** They separate — a CodeSpace can go `at-rest` (work
safe) and have its claim `released` (freeing it for the next borrower) **without
being deleted**. For a leaseable resource the disposition also rides the lease
record's `context` map under the `disposition` key (the store already round-trips
`context`), so it is **cross-machine visible with no store schema change** — the
local ledger is the owner's authority, the lease is the cross-machine mirror.

### The finalize gate (enforcing by default)
`finalize.validate_and_finalize` runs an obligation gate **before any destructive
step** (so a blocked finalize leaves the worktree intact). It reads the **local
ledger** (`record.resources`) for `is_unsettled` (active) claims — a cheap,
local, **no-traversal** balance check. `obligations.gate_mode()` resolves
`AGENT_WORKTREES_OBLIGATION_GATE ∈ {off, warn, block}`, default **block**:

- **`block`** (default) — refuse (return False) while any obligation is
  unsettled, unless `--abandon`, which proceeds and **re-homes** the obligations
  via the `release_all_resources` cascade (never silently drops).
- **`warn`** — surface unsettled obligations but proceed (the pre-Phase-4
  behavior; an operator can opt back into it). A value the operator *set* but we
  don't recognize also degrades here, so a typo never enforces.
- **`off`** — skip.

### Incremental settlement — the recursion collapse
The cost of proving a footprint safe is paid **continuously**, at each resource's
own close-out, not in a recursive walk at finalize. Each resource flips its
**own** disposition when it reaches its close-out; finalize then trusts the
recorded verdict. This is reference counting on a cross-resource scale — the
recursion **collapses into local checks**.

- **cross-repo worktree:** the child's `finalize`
  (`finalize._settle_parent_obligation`) flips the claim its **parent** holds on
  it to `at-rest` (same-machine parent resolved via the child's
  `owner_claim_ref` → `project_dir(project)/worktrees/…`; a cross-machine parent
  defers to the lease mirror / reclaim sweep). The parent's own finalize gate
  then stops treating the child as unsettled **without re-deriving its state**.
- **CodeSpace / container:** cleanliness is stamped on ssh disconnect / heartbeat
  (see below); finalize reads the stamp. On a clean disconnect agent-codespaces
  also **mirrors the disposition onto the CodeSpace's exclusion lease**
  (`coordination.mirror_disposition` → `lease renew codespace <name> --token …
  --disposition at-rest`), so the settled verdict is visible **cross-machine** on
  the shared lease — the source of truth the reclaim sweep reads to settle a
  stale claim on *another* machine (or one a missed-settle left `active` locally).
- **bridge:** flips when the bridge worktree is driven to final.

`tracking.settle_resource_claim(record, ref, disposition)` is the primitive every
hook calls; `agent-worktrees claims {add,settle,release}` is the operator/hook
CLI over the ledger CRUD. `claims add --owner-ref <machine/project/worktree_id>`
journals onto a **cross-project** owner resolved by qualified ref (not the
caller's cwd) — required for a call-site (e.g. agent-codespaces on CodeSpace
borrow) whose cwd is the daemon's, not the borrowing worktree's.

### CodeSpace at-rest — the cleanliness predicate & probe
A CodeSpace reaches `at-rest` when its *work is safe* (merged or off-box), **not**
when it is deleted. `agent_codespaces.cleanliness` decides this: a **read-only**
`probe_command()` runs inside the CodeSpace over the existing SSH channel and
emits `OBLIGATION_PROBE`/`DIRTY`/`AHEAD`/`UNPUSHED_BRANCHES` markers;
`parse_probe` → `at_rest(gc, in_flight=…)` combines git-cleanliness with
host-side in-flight knowledge. **Conservative by construction:** anything
un-probeable reads as **not** at-rest (never settled blind).

**Spike-corrected behaviors (validated against a real CodeSpace, 2026-08-08):**
the probe scans **every** repo under `/workspaces/*` (a borrowed CodeSpace holds
both the scaffold and the actual work repo — unpushed work in *any* keeps it
unsafe), and detects unpushed work with **`git rev-list --count HEAD --not
--remotes`** (commits reachable from HEAD that exist on **no remote**) rather than
`@{u}..HEAD`, which reads 0 on a no-upstream branch (a common CodeSpace state)
and would falsely read clean. The workspace glob must **not** be `shlex.quote`d,
or the shell treats `*` literally and the probe finds no repo.

### Never-wedge safety net
A crashed holder that never settles must not freeze its parent forever. The
**reclaim sweep** (`agent_worktrees.sweep`) may flip an `active` obligation to
**`abandoned`** when the holder is provably gone **and** the resource provably
safe — GC as the complement to refcounting. It may **only** flip to `abandoned`;
it never fabricates `at-rest` (that is strictly the resource's own verdict), and
every unknown is spare (an unconfirmed holder or unproven-safe resource is never
reclaimed). Its verdicts are per-kind:

- **worktree** — same-machine: the child's record is gone/terminal (**gone**) and
  its work already landed upstream (**safe**), via `claimant` liveness + a
  squash-aware branch-merged check.
- **leaseable (codespace / container)** — read the **disposition mirror** off the
  shared exclusion lease (`obligations.from_context`): a settled disposition
  (`at-rest`/`released`/`abandoned`) proves the obligation dischargeable. This is
  the **cross-machine** path *and* the missed-settle path (a bridge-driven box
  that never ran `agent-codespaces ssh`, or a crash after a clean disconnect) —
  the shared lease is the single source of truth, so any machine's sweep reclaims
  its own stale claim.

The sweep runs three ways: **automatically at finalize** (`sweep.self_heal` — the
gate self-heals a provably-gone+safe blocking claim before it can wedge), on
demand via **`agent-worktrees claims sweep [--apply]`** (dry-run by default), and
implicitly whenever finalize re-evaluates the gate.

**`--abandon` re-homes, never drops.** A `finalize --abandon` releases the
worktree's still-unsettled obligations, but each is first written to a durable
per-project **orphanage** (`~/.<project>/orphaned-obligations.yaml`) with
provenance, so the resource it named (an orphaned CodeSpace, a cross-repo
worktree) is recorded rather than lost. **`agent-worktrees claims orphans`** lists
it; **`agent-worktrees claims cleanup [--apply]`** is the acting consumer that
reclaims the orphaned resource (deletes the CodeSpace via `agent-codespaces
delete`, finalizes the cross-repo worktree) and drops the settled entry —
same-machine only, dry-run by default, best-effort (a failed reclaim is retained
for a retry). *(Phase 4–6 complete — the gate default is `block`, enforcing
accountability; `warn`/`off` relax it. Effort `resource-obligation-settlement`
closed; umbrella dotfiles#1081.)*

## Where to go next

- **Troubleshooting across entities (worktree, session, task, bridge,
  machine, ...)?** Start with
  [patterns/entity-relationship-model.md](patterns/entity-relationship-model.md)
  — the diagnostic playbook mapping each cross-entity question to its current
  CLI command, before writing an ad-hoc script.
- [Rollout readiness plan](plans/rollout-readiness.md) · [Fresh dev box validation](plans/fresh-devbox-validation.md)
- agent-worktrees [architecture](../plugins/agent-worktrees/docs/architecture.md) · [CLI reference](../plugins/agent-worktrees/docs/cli-reference.md)
- agent-bridge [architecture](../plugins/agent-bridge/docs/architecture.md) · [machine-config](../plugins/agent-bridge/docs/machine-config.md)
- agent-codespaces [README](../plugins/agent-codespaces/README.md) · [lifecycle skill](../plugins/agent-codespaces/skills/codespaces-lifecycle/SKILL.md)
- agent-containers [README](../plugins/agent-containers/README.md) · [containers-fleet skill](../plugins/agent-containers/skills/containers-fleet/SKILL.md)
- agent-mcp [README](../plugins/agent-mcp/README.md) · [agent-mcp skill](../plugins/agent-mcp/skills/agent-mcp/SKILL.md)
- agent-logger [README](../plugins/agent-logger/README.md) · [session-sync-setup skill](../plugins/agent-logger/skills/session-sync-setup/SKILL.md)
- efforts [README](../plugins/efforts/README.md) · [planning-efforts skill](../plugins/efforts/skills/planning-efforts/SKILL.md)
- context-handoff [README](../plugins/context-handoff/README.md) · [context-handoff skill](../plugins/context-handoff/skills/context-handoff/SKILL.md)
- customizing-copilot [README](../plugins/customizing-copilot/README.md) · [authoring-skills](../plugins/customizing-copilot/skills/authoring-skills/SKILL.md) · [defining-subagents](../plugins/customizing-copilot/skills/defining-subagents/SKILL.md) · [registering-mcp-servers](../plugins/customizing-copilot/skills/registering-mcp-servers/SKILL.md) · [installing-plugins](../plugins/customizing-copilot/skills/installing-plugins/SKILL.md) · [building-harnesses](../plugins/customizing-copilot/skills/building-harnesses/SKILL.md) · [reviewing-customizations](../plugins/customizing-copilot/skills/reviewing-customizations/SKILL.md) · [authoring-harness-plugins](../plugins/customizing-copilot/skills/authoring-harness-plugins/SKILL.md) · [diagnosing-copilot-cli-startup](../plugins/customizing-copilot/skills/diagnosing-copilot-cli-startup/SKILL.md) · [hoisting-plugin-agents](../plugins/customizing-copilot/skills/hoisting-plugin-agents/SKILL.md) · [componentizing-modules](../plugins/customizing-copilot/skills/componentizing-modules/SKILL.md) · [evaluating-guidance-changes](../plugins/customizing-copilot/skills/evaluating-guidance-changes/SKILL.md)
- ai-attribution [README](../plugins/ai-attribution/README.md) · [configuration](../plugins/ai-attribution/docs/configuration.md) · [setup](../plugins/ai-attribution/skills/ai-attribution-setup/SKILL.md) · [publication workflow](../plugins/ai-attribution/skills/ai-attribution/SKILL.md)
- agent-conduct-guidance [README](../plugins/agent-conduct-guidance/README.md) · [spawning-headless-processes skill](../plugins/agent-conduct-guidance/skills/spawning-headless-processes/SKILL.md) · [delegating-work skill](../plugins/agent-conduct-guidance/skills/delegating-work/SKILL.md) · [using-scratch-space skill](../plugins/agent-conduct-guidance/skills/using-scratch-space/SKILL.md) · [reviewing-blockers-skeptically skill](../plugins/agent-conduct-guidance/skills/reviewing-blockers-skeptically/SKILL.md)
- agent-roles [README](../plugins/agent-roles/README.md) · [monitor-agent-fleet skill](../plugins/agent-roles/skills/monitor-agent-fleet/SKILL.md) · [review-pull-requests skill](../plugins/agent-roles/skills/review-pull-requests/SKILL.md) · [triage-issue-backlog skill](../plugins/agent-roles/skills/triage-issue-backlog/SKILL.md)
- agent-remote-driver [README](../plugins/agent-remote-driver/README.md)
