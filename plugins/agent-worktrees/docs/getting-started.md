# Getting Started with Agent Worktrees

Agent Worktrees gives each Copilot CLI session its own isolated git
worktree — no branch conflicts, no stale state, no stepping on other
sessions. This guide covers what you need to get started.

This is the **standalone** path. You only need this plugin plus its runtime to
manage local git worktrees. Optional sibling plugins (agent-bridge,
agent-codespaces, agent-containers, agent-dispatch, and others) add pivots,
delegation, or remote/container resolvers when present; missing siblings do not
block local worktree use.

## How It Works

```
Your repo (anchor)          Worktrees (ephemeral)
D:\Src\my-project\          D:\Src\my-project.worktrees\
├── .git/                       ├── feature-abc-20260527\
├── src/                        │   ├── .git  (file → anchor/.git)
└── ...                         │   ├── src/
                                │   └── ...
                                └── bugfix-xyz-20260528\
                                    └── ...
```

Each worktree is a full working copy sharing the same `.git` database.
Worktrees live in a `<anchor>.worktrees` sibling folder next to the repo —
the same layout the Copilot CLI's native `/worktree` command uses, so
worktrees from either tool are mutually discoverable.
Sessions can run in parallel without conflicts. When done, the worktree
is merged and cleaned up automatically.

## Prerequisites

- **Python 3.11+** on PATH
- **Git 2.15+** (worktree support)
- **Copilot CLI** installed (`copilot` or `gh copilot`)

## Quick Start

### 1. Install the plugin

```bash
# Register the marketplace (one-time)
copilot plugin marketplace add ThomasMichon/copilot-extensions

# Install from marketplace
copilot plugin install agent-worktrees@copilot-extensions
```

### 2. Bootstrap the runtime

`copilot plugin install` vendors the plugin **payload** (skills, hooks, and
extensions) into `~/.copilot/installed-plugins/`. `agent-worktrees` is also a
**Python application**:

- **Managed new-footprint onboarding (recommended for fresh machines):** run
  `install/new-footprint/bootstrap.{sh,ps1}` with `--force-new-footprint` /
  `-ForceNewFootprint` and `--repo <owner/harness>` / `-Repo <owner/harness>`
  naming a harness repository that enables `agent-worktrees@copilot-extensions`
  (omitting `--repo` / `-Repo` on a fresh machine installs Worktree Manager
  alone; requires **Git** and **`uv`** on `PATH`; see
  [`docs/new-footprint-bootstrap.md`](../../../docs/new-footprint-bootstrap.md)).
  It installs from a **promoted footprint** (promoted `main` release or an
  opted-in local promoted footprint via `tools/local_promoted_footprint.py`)
  into `~/.copilot-extensions/apps/agent-worktrees/versions/<slot>/.venv/`,
  stores the suite registry under `~/.copilot-extensions/registry/`, and places
  `agent-worktrees` + per-project `<repo>` binstubs on `PATH` in
  `~/.local/bin/`. Existing legacy (`~/.agent-worktrees/`) hosts can migrate
  in place with `worktree-manager footprint migrate`
  ([`docs/footprint-migration.md`](../../../docs/footprint-migration.md)).
- **Standalone / legacy-footprint init (compatibility path):** on unmigrated
  (`legacy`) machines or standalone single-plugin setups, the init script below
  deploys the runtime into `~/.agent-worktrees/versions/<v>/` (published by the
  `current-version` marker) and drops the `agent-worktrees` binstub in
  `~/.local/bin`. (`uv` is bootstrapped automatically if missing; nothing here
  uses `uvx`/`pipx`.)

For normal ongoing updates on either footprint, use your harness project's
`<repo> update` (for example `my-project update`; `worktree-manager update` or
`agent-worktrees update` when no project binstub exists): it refreshes payloads
and reconciles runtimes from the selected promoted footprint rather than
requiring hand-run `copilot plugin update` plus init. Verify afterwards from a
local `copilot-extensions` checkout root with
`python3 tools/runtime_smoke_test.py`.

For an isolated native plugin installation, carry its owning `COPILOT_HOME`
when invoking its payload catalog and commands. Source and context resolution
use an explicit Copilot-home argument first, then the inherited native
`COPILOT_HOME`, then the account's default `.copilot` directory. Missing or
conflicting source declarations remain errors; do not copy provenance records
or move the payload to make it look like a different installation.

On Windows, stamping and first-use provisioning respect the selected update
authority. If the update driver is busy, first use releases its provisioning lock
and retries for up to 120 seconds; an unsettled queue requires recovery instead.
An older selected installer without this nonblocking first-use contract is
refused: use a current payload for explicit install or repair through the
selected authority. A standalone installer cannot override project authority.

Runtime source fingerprints exclude generated `.egg-info` and `.dist-info`
metadata beneath package source roots. Building a wheel therefore does not
make unchanged source appear different on the next update. Real source and
runtime assets, including declared local and external dependencies, remain
fingerprinted. Completed numbered slots remain immutable; genuine content
changes require a new published generation rather than an in-place rebuild.

Explicit `install.{ps1,sh} dev` iterations select an immutable
`versions/dev-<source-sha256>` generation, not a rewritten `versions/dev`.
The source fingerprint covers the declared transitive local package graph.
Unchanged healthy target content is reused without reinstalling into it; the
existing temporary control bootstrap and out-of-slot reconciliation still run.
An edit builds a separate non-editable environment and leaves the previous
one intact.
The worktree claim retains its original release target across iterations.
Installed `dev-status` and `dev-release --owner <worktree>` remain available
after that worktree is removed. A failed restore keeps the claim for retry.
The source hash does not yet bind the complete external dependency/build
assembly; that qualification remains tracked in
[#5472](https://github.com/ThomasMichon/copilot-extensions/issues/5472).

Start a Copilot CLI session and ask: *"set up agent-worktrees"*

Or run the init script directly:

```powershell
# Windows
$pluginDir = (Get-ChildItem -Recurse "$env:USERPROFILE\.copilot\installed-plugins" -Filter plugin.json |
    Where-Object { (Get-Content $_.FullName -Raw) -match 'agent-worktrees' } |
    Select-Object -First 1).DirectoryName
pwsh -NoProfile -ExecutionPolicy Bypass -File "$pluginDir\scripts\init.ps1"
```

```bash
# Linux/macOS
plugin_dir=$(find ~/.copilot/installed-plugins -name plugin.json \
    -exec grep -l agent-worktrees {} \; | head -1 | xargs dirname)
bash "$plugin_dir/scripts/init.sh"
```

### 3. Register your first project

Registration adopts a git repo for worktree management. It does **not** make the
repo a special harness or require agent-bridge/topology; it writes the
per-project config/registry entries and project binstub this plugin needs.

```bash
cd /path/to/your/repo
agent-worktrees register my-project
```

### 4. Launch a session

```bash
my-project    # opens the worktree picker
```

The bare binstub opens **[the Worktree Picker](picker.md)** — select or create a
worktree and it launches the session for you.

## Choosing an Anchor Repo

The **anchor repo** is the main checkout that worktrees branch from.
Any git repo works, but some patterns work better than others.

### Good anchor repos

- **A personal "control" repo** (like a dotfiles repo) — keeps worktree
  config, custom instructions, and session state together. Works well as
  a hub for managing multiple projects.

- **Your main project repo** — the most common case. Clone it once,
  register it, and all sessions branch from the same checkout.

- **A monorepo** — agent-worktrees handles large repos fine. Each
  worktree gets the full tree but shares the `.git` database, so disk
  usage stays reasonable.

### Requirements for anchor repos

- Must be a **git repository** (not a bare clone)
- Should have a **remote** configured (`origin`) for push/pull
- The **default branch** should be up to date — worktrees branch from it
- Avoid repos with **uncommitted changes** in the anchor — worktrees
  inherit the index state at creation time

### Multiple projects

You can register multiple repos on the same machine. Each gets its own
config directory (`~/.{project-name}/`) and binstub. The shared runtime
(`~/.agent-worktrees/`) is installed once.

```bash
agent-worktrees register my-app --repo-dir ~/src/my-app
agent-worktrees register dotfiles --repo-dir ~/src/dotfiles
```

## Setup Scripts

When a worktree session starts, agent-worktrees runs a **setup script**
that prepares the environment and launches Copilot. There are three
levels:

### 1. Built-in default (no setup needed)

If your repo has no setup script, agent-worktrees uses a minimal default
that shows project status and launches Copilot. This works out of the
box for simple repos.

### 2. Repo-specific setup script (recommended)

Create `tools/setup/setup.ps1` (Windows) and/or `tools/setup/setup.sh`
(Linux) in your repo. These run automatically — no config changes needed.

Use a setup script when you want to:
- Install dependencies (`npm ci`, `pip install`, etc.)
- Set environment variables
- Run codegen or build steps
- Display a project-specific welcome banner

Ask Copilot to *"create a setup script"* (see the `create-setup-script`
skill) for guided generation.

### 3. Config-driven launch (advanced)

For full control, add a `launch:` block to your project config
(`~/.{project}/config.yaml`):

```yaml
repos:
  my-project:
    anchor: /path/to/repo
    launch:
      windows: ["pwsh.exe", "-NoProfile", "-File", "path/to/my-setup.ps1"]
      linux: ["bash", "path/to/my-setup.sh"]
```

This overrides both the repo convention and the built-in default.

## Session Lifecycle

> **Full guide:** [Worktree Lifecycle & Change Management](worktree-lifecycle.md)
> is the canonical walkthrough — states, both landing paths (direct-push and
> PR), held/follow-up PRs, and serial-vs-parallel. This section is the short
> version.

```
my-project                      # launch picker
  → Create new worktree         # branch from default branch
  → Run setup script            # install deps, set env
  → Copilot CLI session         # your work happens here
  → Post-exit checks            # detect completion markers
  → Finalize (if pushed)       # validate → clean up worktree
```

### Completion

Worktree completion is a two-step process:

1. **Push changes** — `agent-worktrees push-changes --title "desc"`
   squashes commits, rebases onto the default branch, and pushes to origin.
2. **Finalize** — `agent-worktrees finalize` validates the content is on
   upstream, then removes the worktree directory and branch.

Use the `worktree` skill during a Copilot session for guided sign-off.

> **PR mode:** a repo can require sign-off through a pull request instead of
> direct-push finalization (`pr.enabled` / `pr.required` — settable per machine
> or repo-wide via the in-repo `.agent-worktrees.yaml`). See
> [Configuration Reference](config-reference.md) § PR workflow and the
> `worktree` skill § PR Workflow.

## Next Steps

- **Customize sessions** -- create a setup script for your repo
- **Learn the Picker** -- see [The Worktree Picker](picker.md) for the launcher UI
- **Add custom instructions** -- put an `AGENTS.md` in your repo root
  for Copilot CLI context
- **Manage services** -- if your repo has services with `service.yaml`
  manifests, agent-worktrees can discover and deploy them
- **Multiple machines** -- add a `machines.yaml` to your repo for
  per-machine configuration
- **Registering several repos on one machine** -- see
  [Cross-Repo Setup](cross-repo-project-setup.md) for which of repo class,
  agent exposure, and project registration to set for a given need (e.g. a
  read-only reference repo, a control-plane binstub that should not
  self-launch, or a headless CLI-only project)
- **Architecture** -- see [Architecture](architecture.md) for internals
- **Lifecycle & PRs** -- see [Worktree Lifecycle & Change Management](worktree-lifecycle.md)
  for the full landing flow (direct-push and PR mode)
- **CLI reference** -- see [CLI Reference](cli-reference.md) for commands
- **Configuration** -- see [Configuration Reference](config-reference.md) for
  every config option (per-repo keys, PR workflow, in-repo overlay, profiles)
