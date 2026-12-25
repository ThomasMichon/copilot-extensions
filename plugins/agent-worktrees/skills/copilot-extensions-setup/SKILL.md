---
name: copilot-extensions-setup
description: >
  Install and adopt for the copilot-extensions plugins (agent-worktrees,
  agent-bridge, agent-codespaces, agent-containers, and agent-mcp) -- runtime
  bootstrap, repo adoption, topology wiring, and service registration. One
  skill for all setup flows. Trigger phrases include:
  - 'install agent-worktrees'
  - 'install agent-bridge'
  - 'set up copilot extensions'
  - 'set up agent-worktrees'
  - 'bootstrap agent-bridge'
  - 'agent-bridge not installed'
  - 'agent-mcp not found'
  - 'runtime not installed'
  - 'adopt this repo'
  - 'register project'
  - 'agent-bridge config adopt'
  - 'wire agent-bridge topology'
  - 'bootstrap this machine'
---

# Copilot Extensions Setup

Invoke `agent-bridge`, `agent-codespaces`, `agent-containers`, `agent-mcp`, `agent-worktrees` directly on `PATH` (`~/.local/bin`, with `.local/bin/` in the session folder available as a compatibility forwarder when `PATH` was not inherited).

Install and adopt flows for the **core runtime** copilot-extensions plugins
(the bridge **mesh** plus standalone `agent-mcp`). The full suite is larger — see
the [README](../../../../README.md) for the canonical plugin list; the other
plugins (`agent-logger`, `agent-dispatch`, and payload-only skill plugins) set up
via their own skills.

## Primary path: new application footprint (`~/.copilot-extensions/apps/<app>/`)

Managed hosts deploy onto the **new application footprint** (selected by
`~/.copilot-extensions/install-footprint` containing `new`) strictly from a
**promoted footprint** — never from a raw `dev` or PR source checkout:

- **Fresh machine** (requires **Git** and **`uv`** already on `PATH`): run
  `install/new-footprint/bootstrap.{sh,ps1}` with `--force-new-footprint` /
  `-ForceNewFootprint` **and** `--repo <owner/harness>` / `-Repo <owner/harness>`
  selecting a harness repository whose `.github/copilot/settings.json` enables
  the desired plugins (omitting `--repo` / `-Repo` on a fresh machine installs
  Worktree Manager alone; see
  [`docs/new-footprint-bootstrap.md`](../../../../docs/new-footprint-bootstrap.md)
  for authentication, SSH automation, and `--promoted-footprint` /
  `-PromotedFootprint` local-override options).
- **Existing legacy (`~/.<app>/`) machine**: migrate in place without stopping
  SSH or active Copilot sessions using `worktree-manager footprint migrate`
  (see [`docs/footprint-migration.md`](../../../../docs/footprint-migration.md);
  supports `--rollback`).
- **Local promoted footprint (optional)**: build a constant-target local root
  via `python3 tools/local_promoted_footprint.py`, select it with
  `COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT` or
  `~/.copilot-extensions/promoted-footprint-override.json` (never under
  `~/.copilot/`), and run `agent-worktrees refresh-promoted-overlays` to stamp
  or retire pure-schema git-excluded `<checkout>/.github/copilot/settings.local.json`
  overlays.
- **Verify** from a local `copilot-extensions` checkout root:
  `python3 tools/runtime_smoke_test.py [--project <name>] [--json]`.

**Installed layout (new footprint):** applications under
`~/.copilot-extensions/apps/<app>/` (`versions/<slot>/.venv/`, `current-version`,
durable `state/` outside slots), suite registry under
`~/.copilot-extensions/registry/` (`config.yaml`, `repos.yaml`, `projects.yaml`),
shared in-place `~/.agent-worktrees/control-plane-providers.d/` & `accounts.yaml`,
and public `PATH` binstubs in `~/.local/bin/`. Zero non-Copilot files live under
`~/.copilot/`.

**Legacy/standalone compatibility:** the legacy Worktree Manager bootstrap
(`worktree-manager/bootstrap.{sh,ps1}`) and the per-plugin `init.{sh,ps1}` /
`install.{sh,ps1}` flows below remain supported for unmigrated legacy-footprint
(`~/.<app>/`) hosts or standalone single-plugin installs.

| Plugin | Type | What It Does |
|--------|------|-------------|
| **agent-worktrees** | Session tool | Worktree isolation, launch sessions, finalize |
| **agent-bridge** | Persistent service | Inter-agent sessions, machine mesh (dynamic port discovered via `agent-bridge status`) |
| **agent-codespaces** | CLI + relay | CodeSpace lifecycle, `codespace:` provider (`references/bridge-provider.json`), credential relay |
| **agent-containers** | CLI + fleet | Local Docker dev-container fleet, lease broker, `container:` provider (`references/bridge-provider.json`) |
| **agent-mcp** | MCP bridge (standalone) | Wrap an upstream MCP server + inject host creds; invoked from an agent's `mcp-servers` config — **not** part of the bridge mesh |

`agent-bridge` discovers `agent-codespaces` and `agent-containers` providers
on demand via their static `references/bridge-provider.json` manifests (no
mandatory sibling venv-import order). `agent-mcp` is standalone and optional.

---

## 0. Install the plugins (marketplace)

Two ways to register the plugins. **Repo-scoped registration is preferred** --
it pins the plugin set to the control repo and keeps machines consistent.

### Recommended: register at repo scope

1. Declare the marketplace + enable the plugins in the **control repo's**
   `.github/copilot/settings.json` (committed, shared across every machine;
   ordinary plugin payload loading does **not** require `experimental: true` —
   only user-level session extensions require user-global enablement and
   `"experimental": true` in `~/.copilot/settings.json` per
   `docs/installation.md`):

   ```json
   {
     "extraKnownMarketplaces": {
       "copilot-extensions": {
         "source": { "source": "github", "repo": "ThomasMichon/copilot-extensions" }
       }
     },
     "enabledPlugins": {
       "agent-worktrees@copilot-extensions": true,
       "agent-bridge@copilot-extensions": true,
       "agent-codespaces@copilot-extensions": true,
       "agent-containers@copilot-extensions": true,
       "agent-mcp@copilot-extensions": true
     }
   }
   ```

   Copilot vendors the enabled plugin **payloads** when a session runs in that
   trusted repo. **Restart the session** after enabling plugins so skills and
   hooks take effect.

2. Deploy/reconcile the **runtimes** using the new-footprint bootstrap
   (`install/new-footprint/bootstrap.{sh,ps1}`), `<repo> update`, or (for
   legacy/standalone hosts) sections 1–8 below.

### Alternative: global install

Install into the user profile instead (handy for a machine with no single
control repo or for user-level session-extension enablement):

```bash
copilot plugin marketplace add ThomasMichon/copilot-extensions
copilot plugin install agent-worktrees@copilot-extensions
copilot plugin install agent-codespaces@copilot-extensions
copilot plugin install agent-containers@copilot-extensions
copilot plugin install agent-bridge@copilot-extensions
copilot plugin install agent-mcp@copilot-extensions          # optional, standalone
```

Verify all vendored:

```powershell
Get-ChildItem "$env:USERPROFILE\.copilot\installed-plugins\copilot-extensions"
```

---

## Per-plugin runtime install (legacy/standalone) and adoption/wiring (all hosts)

On a machine bootstrapped with `--repo <owner/harness>` / `-Repo <owner/harness>`
through `install/new-footprint/bootstrap.{sh,ps1}` or kept current via
`<repo> update`, runtimes for the harness's enabled plugins under
`~/.copilot-extensions/apps/<app>/` are deployed and updated together — skip
only the redundant per-plugin runtime installers (sections 1, 3, 5, 7, and
section 8's init script). **Still run the adoption, topology, authentication,
and capability-wiring steps** in sections 2 (repo adopt), 4 (bridge topology
adopt), 6 (nonstandard Codespaces config adopt, when needed), and section 8's
MCP bridge definition / agent wiring (when using `agent-mcp`). Use the
per-plugin runtime installers only for legacy-footprint (`~/.agent-*`) hosts or
standalone single-plugin recovery.

### Finding Plugin Directories

Both install scripts live in their respective plugin directories:

```powershell
# Windows (PowerShell 5+ or pwsh)
$awDir = Get-ChildItem -Recurse -Path "$env:USERPROFILE\.copilot\installed-plugins" -Filter "plugin.json" |
    Where-Object { (Get-Content $_.FullName -Raw) -match '"agent-worktrees"' } |
    Select-Object -First 1 -ExpandProperty DirectoryName

$abDir = Get-ChildItem -Recurse -Path "$env:USERPROFILE\.copilot\installed-plugins" -Filter "plugin.json" |
    Where-Object { (Get-Content $_.FullName -Raw) -match '"agent-bridge"' } |
    Select-Object -First 1 -ExpandProperty DirectoryName

$acDir = Get-ChildItem -Recurse -Path "$env:USERPROFILE\.copilot\installed-plugins" -Filter "plugin.json" |
    Where-Object { (Get-Content $_.FullName -Raw) -match '"agent-codespaces"' } |
    Select-Object -First 1 -ExpandProperty DirectoryName

$anDir = Get-ChildItem -Recurse -Path "$env:USERPROFILE\.copilot\installed-plugins" -Filter "plugin.json" |
    Where-Object { (Get-Content $_.FullName -Raw) -match '"agent-containers"' } |
    Select-Object -First 1 -ExpandProperty DirectoryName

$amDir = Get-ChildItem -Recurse -Path "$env:USERPROFILE\.copilot\installed-plugins" -Filter "plugin.json" |
    Where-Object { (Get-Content $_.FullName -Raw) -match '"agent-mcp"' } |
    Select-Object -First 1 -ExpandProperty DirectoryName
```

```bash
# Linux/macOS
aw_dir=$(find ~/.copilot/installed-plugins -name plugin.json -exec grep -l agent-worktrees {} \; | head -1 | xargs dirname)
ab_dir=$(find ~/.copilot/installed-plugins -name plugin.json -exec grep -l agent-bridge {} \; | head -1 | xargs dirname)
ac_dir=$(find ~/.copilot/installed-plugins -name plugin.json -exec grep -l agent-codespaces {} \; | head -1 | xargs dirname)
an_dir=$(find ~/.copilot/installed-plugins -name plugin.json -exec grep -l agent-containers {} \; | head -1 | xargs dirname)
am_dir=$(find ~/.copilot/installed-plugins -name plugin.json -exec grep -l agent-mcp {} \; | head -1 | xargs dirname)
```

---

## 1. Agent-Worktrees Init

Install the worktree runtime. Run **once per machine**. This is a standalone
runtime; the optional mesh plugins below are not required for local worktree
isolation.

```powershell
# Windows
pwsh -NoProfile -ExecutionPolicy Bypass -File "$awDir\scripts\init.ps1"
```

```bash
# Linux
bash "$aw_dir/scripts/init.sh"
```

### What It Creates

```
~/.agent-worktrees/  # marketplace-isolation: allow deployed-runtime-diagnostics
  versions/<version>/       immutable Python venv slot with agent_worktrees
  current-version           marker naming the active slot
  payload-dir               installed payload pointer used for self-provisioning
  bin/                      launchers, hook shims, guard scripts
  pivots/                   cross-plugin picker pivot manifests
  deploy-manifest.json

~/.local/bin/
  agent-worktrees[.cmd]     Binstub
```

### Verify

```bash
agent-worktrees --version # marketplace-isolation: allow install-verification
```

If not found, ensure `~/.local/bin` is on PATH. The init script adds
it to the user's persistent PATH, but the current shell may need:

```powershell
$env:PATH = "$env:USERPROFILE\.local\bin;$env:PATH"   # Windows
```
```bash
export PATH="$HOME/.local/bin:$PATH"                   # Linux
```

### Update / self-provisioning

The global `agent-worktrees` binstub resolves the runtime through the
`current-version` marker (falling back to the newest installed slot). If no slot
exists but the payload is discoverable, it runs the lean `install.{ps1,sh}
provision` path on first use. For normal updates, run the harness project's
`<repo> update` (for example `my-project update`; bare `agent-worktrees update` <!-- marketplace-isolation: allow deployment-management -->
only when no project binstub exists):
it refreshes payloads, reconciles runtimes, and fast-forwards managed anchors.

---

## 2. Agent-Worktrees Adopt

Register a repo for worktree-managed sessions. Run **from inside the repo**.

### Flow

1. **Detect repo** -- `git rev-parse --show-toplevel`, identify default branch
2. **Resolve machines.yaml if present** -- prefer
   `{repo}/.agent-worktrees/machines.yaml`, falling back to legacy <!-- marketplace-isolation: allow deployed-runtime-diagnostics -->
   `{repo}/machines.yaml`.
   If found, ask user which machine this is. If not, auto-detect from hostname.
3. **Sweep for services** -- look for `services/*/service.yaml`
4. **Detect launch command** -- check for `tools/setup/setup.ps1` or `.sh`
5. **Choose worktree root** -- default: `<anchor>.worktrees` (a sibling folder,
   matching the Copilot CLI `/worktree` layout)
6. **Generate config** -- write `~/.{repo-name}/config.yaml`
7. **Create project binstub** -- `~/.local/bin/{repo-name}[.cmd]` <!-- marketplace-isolation: allow deployed-runtime-diagnostics -->

### Binstub Format

The binstub names its project via `--project` (context otherwise resolves from
CWD, git-like) and routes through the Python CLI, which dispatches subcommands
and launches sessions. It falls back to `launch-session` only when the runtime is
missing (recovery), preserving the same explicit project argument.

The generated project binstub routes to the versioned runtime slot named by
`~/.agent-worktrees/current-version` and invokes: <!-- marketplace-isolation: allow deployed-runtime-diagnostics -->

```text
python -m agent_worktrees --project {repo-name} ...
```

On Windows both `{repo}.ps1` and `{repo}.cmd` are emitted; on POSIX a bare
`{repo}` shell stub is emitted. The fallback path is only for a missing runtime:
it hands `--project {repo-name}` to `launch-session.{cmd,sh}` so the launcher
can still recover without ambient identity state.

### WSL Support (Windows)

When adopting on Windows, ask about WSL support. If yes, record in
`projects.yaml`:

```yaml
wsl:
  state: adopted
  distro: Ubuntu
  path: ~/src/my-project
```

The next install/update generates the `(WSL)` terminal profile.

### Terminal Profiles (Optional)

Windows Terminal profiles are generated from the project registry, machine
rosters, and `terminal_profiles` selection in config. They are written to
`%LOCALAPPDATA%\Microsoft\Windows Terminal\Fragments\AgentWorktrees\`.

### Verify

```bash
{repo-name}              # launches worktree picker
agent-worktrees status   # shows adopted repo
```

---

## 3. Agent-Bridge Init

Install the bridge service. Run **once per machine** (after agent-worktrees).

```powershell
# Windows
pwsh -NoProfile -ExecutionPolicy Bypass -File "$abDir\scripts\install.ps1" install
```

```bash
# Linux
bash "$ab_dir/scripts/install.sh" install
```

### Windows: run the daemon whether you are logged on or not (opt-in)

By default the Windows daemon runs from an **at-logon** scheduled task -- it
only runs while a user is **interactively signed in**. On an always-on
workstation that you reach over **SSH/RDP with no persistent interactive
session** (so the at-logon task never fires, and any SSH-spawned daemon dies
with the session), install it **non-interactively** instead:

```powershell
# Headless: a boot-triggered S4U task ("run whether the user is logged on or
# not", no stored password). Outbound SSH still works (it authenticates with
# key files, not the Windows token).
pwsh -NoProfile -ExecutionPolicy Bypass -File "$abDir\scripts\install.ps1" install -NonInteractive
# or, for an automated/over-SSH install:
$env:AGENT_BRIDGE_NONINTERACTIVE = '1'
pwsh -NoProfile -ExecutionPolicy Bypass -File "$abDir\scripts\install.ps1" install
```

This is **opt-in and never forced**: a plain `install` keeps the at-logon task,
a genuine interactive desktop install **prompts** for the choice, and an
existing non-interactive task is **preserved across updates**. `-NonInteractive`
is accepted on `install` and `update`. Linux/WSL is unaffected (the systemd
user unit is unrelated to interactive logon).

### What It Creates

```
~/.agent-bridge/  # marketplace-isolation: allow deployed-runtime-diagnostics
  venv/                    Python venv (fastapi, uvicorn, etc.)
  config.yaml              Runtime config (port, bind, topology profiles)
  auth.yaml                Bearer auth token (generated on first run)
  sessions.db              SQLite session database (on first start)
  deploy-manifest.json

~/.local/bin/
  agent-bridge[.cmd]       Binstub

Windows: "Agent Bridge" scheduled task (at-logon, 15s delay; or boot-start
         S4U with `-NonInteractive`)
Linux:   ~/.config/systemd/user/agent-bridge.service (enabled)  # marketplace-isolation: allow deployed-runtime-diagnostics
```

### Migration

If the machine previously used a project binstub to install agent-bridge
(e.g. `<project> services agent-bridge update`),
the plugin installer detects this automatically: stops the old service,
preserves config/auth/DB, replaces the scheduled task/systemd unit with
plugin-owned versions.

### Verify

```bash
agent-bridge version
agent-bridge status
```

### Other Actions

```bash
install.ps1 update       # reinstall package, restart if running
install.ps1 start        # start the service
install.ps1 stop         # stop the service
install.ps1 status       # show status
install.ps1 uninstall    # remove (preserves config by default)
```

---

## 4. Agent-Bridge Adopt (Topology Wiring)

Wire agent-bridge to a repo's machine mesh. This creates a **topology
profile** in `~/.agent-bridge/config.yaml` pointing to the same <!-- marketplace-isolation: allow deployed-runtime-diagnostics -->
`machines.yaml` used by Windows Terminal fragments.

> **Detailed machine config guide:** For `machines.yaml` format, the derived
> agent roster (machines × repos × environments), creating these files from
> scratch, and troubleshooting topology issues, read
> `plugins/agent-bridge/docs/machine-config.md` in the installed plugin
> directory before proceeding. That doc is the canonical reference for
> topology setup.

```bash
# Auto-discovers machines.yaml (the roster is derived from it)
agent-bridge config adopt --repo /path/to/repo --profile multi-machine system

# Verify
agent-bridge config show
agent-bridge config validate
```

### Auto-Discovery Paths

| File | Locations checked |
|------|-------------------|
| machines.yaml | canonical `{repo}/.agent-worktrees/machines.yaml`, with legacy `{repo}/machines.yaml` fallback where supported | <!-- marketplace-isolation: allow deployed-runtime-diagnostics -->

> `acp-agents.json` is **retired** — the roster is derived from `machines.yaml`
> (+ `.copilot-extensions/agent-worktrees/related.yaml`, with legacy
> `.agent-worktrees/related.yaml` fallback). An explicit `--agents-config` is still
> honored as a deprecated override but is no longer auto-discovered.

### If the repo has no machines.yaml

The user may need to create `machines.yaml` from
scratch. Read `plugins/agent-bridge/docs/machine-config.md` (section
"Creating machines.yaml from Scratch") for templates and examples, then
guide the user interactively through:

1. Identifying their machines (hostname, platform, SSH alias)
2. Defining agents (name, host, type)
3. Writing both files to the repo
4. Running the payload-local `config adopt` operation

### Explicit Paths

```bash
agent-bridge config adopt \
  --repo /path/to/repo --profile multi-machine system \
  --machines-yaml /custom/machines.yaml \
  --agents-config /custom/agents.json
```

### Multiple Repos

```bash
agent-bridge config adopt --repo ~/src/my-project --profile my-project
agent-bridge config adopt --repo ~/src/dotfiles --profile dotfiles
```

### After Adopt

Restart agent-bridge to load new topology:

```bash
# Any platform
agent-bridge service restart # marketplace-isolation: allow service-management

# Linux equivalent
systemctl --user restart agent-bridge.service  # marketplace-isolation: allow deployed-runtime-diagnostics

# Then verify
agent-bridge machines
agent-bridge agents
```

### Remove a Profile

```bash
agent-bridge config remove my-profile
```

---

## 5-8. Optional plugins -- Codespaces, Containers, MCP

Setup for the optional / standalone plugins lives in
[references/optional-plugins-setup.md](references/optional-plugins-setup.md):

- **agent-codespaces** -- init (`~/.agent-codespaces` + binstub), adopt, credential relay + bridge integration
- **agent-containers** -- init (`~/.agent-containers` + binstub), fleet / lease config, `container:` resolver
- **agent-mcp** -- standalone init (optional; not part of the mesh)

---

## Full Machine Bootstrap

To set up a fresh machine with the four **mesh** plugins (add agent-mcp
separately if needed — see [references/optional-plugins-setup.md](references/optional-plugins-setup.md)):

```bash
# 0. Install the mesh plugins from the marketplace (see section 0)
copilot plugin marketplace add ThomasMichon/copilot-extensions
copilot plugin install agent-worktrees@copilot-extensions
copilot plugin install agent-codespaces@copilot-extensions
copilot plugin install agent-containers@copilot-extensions
copilot plugin install agent-bridge@copilot-extensions
# optional: copilot plugin install agent-mcp@copilot-extensions

# 1. Install agent-worktrees runtime      (section 1)
# 2. Adopt the repo for worktree sessions  (section 2)
# 3. Install agent-bridge service          (section 3)
#    -> pulls in agent-codespaces + agent-containers for the
#       codespace: / container: resolvers
# 4. Wire topology
agent-bridge config adopt --repo /path/to/repo --profile my-control-harness

# 5. Install agent-codespaces runtime      (optional-plugins-setup.md §5)
# 6. Adopt the repo for codespaces         (optional-plugins-setup.md §6)
cs='agent-codespaces'
cd /path/to/repo && "$cs" config adopt

# 7. Install agent-containers runtime      (optional-plugins-setup.md §7)
# 8. (optional) Install agent-mcp runtime  (optional-plugins-setup.md §8)

# 9. Start the service
agent-bridge start  # marketplace-isolation: allow service-management

# 10. Verify everything
agent-worktrees --version && agent-worktrees status
agent-bridge version && agent-bridge machines && agent-bridge agents
agent-codespaces version && agent-codespaces status
agent-containers version && agent-containers fleet
# agent-mcp status   # if installed
```

### WSL notes

The bootstrap above works unchanged **from inside a WSL distro** — run the
`init.sh` installers and the `config adopt` / `update` steps in the Linux shell.
Two WSL-specific facts:

- **`~/.local/bin` is already on `PATH`** via the stock `~/.profile` snippet
  (+ `~/.local/bin/env` from uv), so the binstubs the installers deploy there are <!-- marketplace-isolation: allow deployed-runtime-diagnostics -->
  picked up without editing PATH.
- **Don't install (or symlink) the Copilot CLI.** The Windows Copilot CLI's WSL
  stub auto-installs the Linux binary on first run, and agent-worktrees
  *resolves* it from known locations even when it isn't on `PATH` — so
  `<repo> update` and session-start provisioning just work. See the **`wsl-setup`**
  plugin's `wsl-setup:setting-up-wsl` skill (§ "Copilot CLI in WSL") for the details, and
  its `wsl-setup:setting-up-wsl` / `wsl-setup:troubleshooting-wsl-networking` skills for the distro,
  networking, and keepalive setup that this bootstrap assumes is already done.

## Keep the harness current

Keep each machine current with the full repository update (`<repo> update --auto`
for unattended runs and retries),
and prefer it to per-component updates; repair failures through each
component's owner. See [references/keep-current.md](references/keep-current.md).
