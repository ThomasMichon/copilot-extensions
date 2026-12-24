# New-footprint machine onboarding

This is the primary onboarding entry for **fresh** machines onto the unified
application footprint (`~/.copilot-extensions/apps/<app>/`).

- To migrate an **existing** legacy (`~/.<app>/`) machine or fleet without
  stopping active Copilot sessions or SSH, follow
  [Migrating an existing machine to the new application footprint](footprint-migration.md).
- To keep an unmigrated machine on the **legacy** footprint (`~/.<app>/`), the
  legacy Worktree Manager bootstrap (`worktree-manager/bootstrap.{sh,ps1}`)
  remains intact and functional whenever `~/.copilot-extensions/install-footprint`
  is unset or `legacy`.

**Prerequisites:** **Git** and **`uv`** must already be installed and available
on `PATH` before invoking the streamed bootstrap (unlike the legacy bootstrap,
`install/new-footprint/bootstrap.{sh,ps1}` does not install Git or `uv`).

**Linux / macOS / WSL (Bash):**

```bash
curl -fsSL https://raw.githubusercontent.com/ThomasMichon/copilot-extensions/main/install/new-footprint/bootstrap.sh | bash -s -- --force-new-footprint
```

**Windows (PowerShell):**

```powershell
& ([scriptblock]::Create((Invoke-RestMethod 'https://raw.githubusercontent.com/ThomasMichon/copilot-extensions/main/install/new-footprint/bootstrap.ps1'))) -ForceNewFootprint
```

When run interactively without `--repo` / `-Repo` or `--srcroot` / `-SrcRoot`,
the bootstrap prompts for a target harness repository (press Enter for Worktree
Manager alone) and reuses an already-configured `srcroot` (from
`registry/footprint.json`, `registry/config.yaml`, or
`~/.agent-worktrees/config.yaml`) or prompts to confirm one (default `~/src`,
or the parent directory of a local checkout).

For scripted or non-interactive runs, pass explicit flags:
- `--repo <target>` / `-Repo <target>` (or `HARNESS_REPO`) — GitHub `owner/repo`, HTTPS clone URL, or local checkout path (including `.`).
- `--srcroot <dir>` / `-SrcRoot <dir>` — directory for cloning repositories.
- `--knowledge-repo <target>` / `-KnowledgeRepo <target>` (or `KNOWLEDGE_REPO`) — optional private knowledge repository.
- `--feed-proxy <https-url>` / `-FeedProxy <https-url>` (or `COPILOT_EXTENSIONS_FEED_PROXY`) — governed Python package feed proxy URL; sets `UV_DEFAULT_INDEX` / `PIP_INDEX_URL` for bootstrap and persists native `uv.toml` and `pip` configuration safely.
- `--toolchain-config <path>` / `-ToolchainConfig <path>` (or `COPILOT_EXTENSIONS_TOOLCHAIN_CONFIG`) — data-only `toolchain.conf` file; automatically discovered at `<repo>/.copilot-extensions/toolchain.conf` when `--repo` / `-Repo` points to a local checkout.

`bash -s` reads the complete script from standard input before executing `main`,
and reads interactive prompt answers from `/dev/tty`. To pass the harness by
environment instead of `--repo`, put the assignment on the `bash` side
(`curl -fsSL ... | HARNESS_REPO=... bash -s -- --force-new-footprint`), not on
the `curl` side.

## Installed layout under `~/.copilot-extensions/`

```text
~/.copilot-extensions/
  install-footprint                       # "new" (or "legacy")
  registry/                               # suite registry (config.yaml, repos.yaml, projects.yaml, footprint.json)
  apps/<app>/
    versions/<slot>/.venv/                # immutable uv-managed application slot
    current-version                       # active slot pointer
    state/                                # durable application state (outside slots)
  promoted-footprint-override.json        # optional local promoted-footprint override
  main-marketplace/                       # Manager-owned local promoted main checkout/mirror (direct main sourcing)
  main-marketplace-state.json             # provenance for main-marketplace (commit, tree, dev_head)
  agent-worktrees/
    promoted-footprint-overlays.json      # external ownership ledger for settings.local.json
  maintenance.json                        # standby / maintenance notice
  footprint-migration/                    # migration journals & rollback evidence
  killswitches.yaml                       # <1s subsystem / GUID revert table
```

Shared Worktrees discovery files (`~/.agent-worktrees/control-plane-providers.d/`
and `~/.agent-worktrees/accounts.yaml`) stay in place across both footprints.
Public CLI commands (`worktree-manager`, `agent-*`, and per-project `<repo>`
binstubs) live on `PATH` under `~/.local/bin/`. **Zero** non-Copilot files
are written under `~/.copilot/`.

**User footprint selection.** The shared selector is
`~/.copilot-extensions/install-footprint`, relative to the user profile
(`USERPROFILE` on Windows, `HOME` on POSIX), **not** to the working repository,
`--root` or source root. Its complete content is the case-sensitive ASCII
word `legacy` or `new`, with an optional final LF or CRLF. Missing means
`legacy`. It is independent of the existing `installation-mode.json` policy
for marketplace cells and of the suite's `registry/footprint.json` receipt.
Neither of those is permission to use this new bootstrap.

On ordinary invocation, including `--stage`, a missing selector or `legacy`
stops the bootstrap before repository access, tool acquisition, registration
or installation. It writes nothing. To opt in explicitly, pass
`--force-new-footprint` (Bash) or `-ForceNewFootprint` (PowerShell).
The bootstrap creates or atomically updates the selector to `new` **before**
continuing normally. Omit the flag on later runs. An already-enabled selector
is not rewritten; an invalid, unreadable or linked selector is an error, not
implicit opt-in. A later install failure does not undo the operator's choice.
`-ForceNewFootprint` on `invoke-ssh.ps1` selects this behavior **on the target**.
The flag does not force any install check, start a service, migrate data, or
set a marketplace shim.

This change gates the **new bootstrap**. Individual legacy tools and active
services are not automatically switched by creating the file. The intended
app contract is to resolve this same selector at a new invocation/start;
selecting a different footprint is not a request to kill or migrate an
already-running process.

On a fresh machine, omitting the harness selects Manager alone from current
remote `main`. With a harness, bootstrap first discovers existing new-footprint
registrations and pairings. It reuses matching checkouts or clones under the
selected source root (default `~/src`); an existing local checkout is also
a valid input. It must not replace a checkout with a different origin.

**Repository authentication:** Supply either `owner/repo` (GitHub) or the
HTTPS clone URL for each repository independently. For example, a GitHub
harness can pair with a knowledge repository at
`https://dev.azure.com/example/project/_git/knowledge`. Use Git with Git
Credential Manager configured. In a local terminal Git can prompt via GCM;
the bootstrap checks read access to each remote with `git ls-remote`. Installing
GCM does not itself grant repository access. A private knowledge repository
is recommended for personal state, but is not required. Bootstrap uses the
selected repository without querying its visibility. Git access and the
checkout's matching origin are still required.
Gitea authentication is not configured by default; advanced users can
provide an independently configured checkout. Downloading and verifying
the suite's GitHub release artifacts is separate from repository authentication.

For SSH automation, preauthorize each provider for the target process; Git
must not prompt. For GitHub a caller can supply a short-lived credential as
`GH_TOKEN` through the authenticated transport before invocation. Setting
`GH_TOKEN` in the local shell does not by itself forward it over SSH. Do not
put it in the SSH command line, repository URL, logs or a remote login store.
The bootstrap uses `gh auth git-credential` for GitHub HTTPS operations for
that invocation; it does not switch accounts or change global Git settings.
An unattended invocation with no usable supplied credential fails before
registration if Git cannot read a requested remote. GitHub credentials do not
authorize Azure Repos; use a separately authorized provider credential there.
Cleanup does not require repository sign-in.

The Windows SSH caller `install/new-footprint/invoke-ssh.ps1` accepts
`-Target`, an exact `-BootstrapRevision`, the bootstrap repository and path
arguments, and `-TokenProvider { ... }`. The provider runs **locally** and
returns one token on standard output. Use a provider scoped to the intended
repositories and the target. The caller sends it on SSH stdin, not in the
remote command, and the receiving process sets `GH_TOKEN` before invoking
the pinned bootstrap. No persistent `gh auth login --with-token` is needed.

The bootstrap script's download branch is not the install version. After
refreshing registered harnesses, bootstrap resolves the configured suite
reference to a commit and installs Manager from that commit. That Manager
handles knowledge pairing, plugin hoisting and staging the union of required
services. Staging is not service activation. Re-running without arguments
must preserve existing registrations, not reset the machine to Manager alone.

## Promoted install-sources and local promoted footprints

Raw source checkouts (`dev`, PR branches, or trees containing unconsumed
`.changefiles/`) are **never** valid install-sources. Bootstrap and
`<repo> update` consume only **promoted footprints**:

1. **Official promoted `main` releases** (default), verified via
   `.github/release-pipeline-state.json` and pre-built GitHub Release wheels.
2. **A machine-local promoted footprint** built from committed Git objects by
   `tools/local_promoted_footprint.py` into a **constant target directory**:

```text
<root>/
  apps/<app>/                  # whole-copy application footprints
  wheels/                      # locally built wheels
  source/                      # promoted source snapshot
  marketplace/                 # constant persistent Copilot marketplace directory
  install-source.json
  promoted-footprint.json      # schema: copilot-extensions.promoted-footprint (v1)
```

Rollback backups live beside `<root>` in `<parent>/.<output>.backups/` and
active readers/installers coordinate through `<parent>/.<output>.rw.lock`.
Legacy `generations/<id>` layouts remain readable during transition.

### Selecting a local promoted footprint

Precedence (highest first):
1. Bootstrap CLI flag (bootstrap scripts only — update commands do not accept
   this flag): `--promoted-footprint <absolute-root>` on `bootstrap.sh`, or
   `-PromotedFootprint <absolute-root>` on `bootstrap.ps1`
2. Environment variable (applies to bootstrap and update commands):
   `COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT=<absolute-root>`
3. Persistent machine-local file (applies to bootstrap and update commands;
   never under `~/.copilot/`):
   `~/.copilot-extensions/promoted-footprint-override.json`:

```json
{
  "schema": "copilot-extensions.promoted-footprint-override",
  "version": 1,
  "path": "/absolute/path/to/local-promoted-footprint"
}
```

Any missing, malformed, linked, or unvalidated override target fails closed.

### Pure-schema marketplace overlay for managed checkouts

On the new footprint (`install-footprint` = `new`), **both** direct `main`
sourcing and locally-produced promotions serve Copilot plugins from a local
promotion footprint through the exact same registration path:

- **Direct `main` sourcing** materializes a verified, clean promoted checkout
  mirror of `main` (without `.git` or `.changefiles`) at
  `~/.copilot-extensions/main-marketplace` (locked by `.main-marketplace.rw.lock`,
  with provenance in `main-marketplace-state.json`), updated automatically on
  fresh onboarding, `footprint migrate`, and `worktree-manager update`.
- **Local promotion overrides / deploy leases** take precedence over
  `main-marketplace` and point to `<root>/marketplace`.

In both cases, `agent-worktrees` stamps pure Copilot schema into
`<checkout>/.github/copilot/settings.local.json` (untracked and git-excluded
via `.git/info/exclude`), pointing `extraKnownMarketplaces.copilot-extensions`
to the active local marketplace directory (`source: "directory"`). **Zero**
non-Copilot keys are written into `settings.local.json`, and ownership
provenance is kept externally in
`~/.copilot-extensions/agent-worktrees/promoted-footprint-overlays.json`.

Existing worktrees repair `.github/copilot/settings.local.json` dynamically on
worktree launch/resume, `knowledge compose-plugins --prepare-projections`,
`worktree_sync`, `bind-session`, background `SessionStart`, fresh onboarding,
`footprint migrate`, and `worktree-manager update`. Run
`agent-worktrees refresh-promoted-overlays --json` at any time to sweep all
registered projects, `worktree`/`knowledge`-class repositories, and live
`git worktree list` checkouts (or cleanly retire overlays after returning to
`legacy` with no override).

### Promoting, rolling back, and pruning local footprints

```bash
# Promote a committed ref (e.g. origin/dev) into a constant target root
python3 tools/local_promoted_footprint.py \
  --source-checkout /path/to/copilot-extensions \
  --commit origin/dev \
  --output /path/to/local-promoted-footprint

# Roll back transactionally to a prior backup under .<output>.backups/
python3 tools/local_promoted_footprint.py \
  --restore /path/to/.local-promoted-footprint.backups/<backup-id> \
  --output /path/to/local-promoted-footprint

# Prune excess rollback backups, retired legacy generations, and orphaned
# staging directories (run on the same schedule as promotion; respects active
# footprint leases and live-session leases)
python3 tools/local_promoted_footprint.py \
  --prune-only \
  --output /path/to/local-promoted-footprint
```

Use `--protect-backup <path>` to pin a last-known-good rollback slot,
`--retain-backups N` to bound unprotected backup retention, and
`--protect-generation <gen>` to pin a legacy retired generation.

## Verify the onboarded machine

From a local `copilot-extensions` checkout root (the streamed bootstrap removes
its temporary toolkit checkout, and `runtime_smoke_test.py` imports sibling
modules under `tools/` so downloading only the single file is insufficient),
run the standalone, zero-install smoke test (`<=5 min`, stdlib-only Python
3.9+; requires no installed `worktree-manager`):

```bash
python3 tools/runtime_smoke_test.py --project <project-name> --json
```

On the new application footprint, a Copilot `agent-ssh` plugin copy alone is
not evidence that the CLI is installed. Smoke still checks the alias when a
legacy or new application runtime is present, or when the command is on `PATH`.

Pass `--ssh <alias>` to stream the script and its sibling probes module over
stdin to verify a remote host over SSH without needing a remote source
checkout.
