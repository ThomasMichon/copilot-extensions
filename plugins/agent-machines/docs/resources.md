# Declarative resources

Resources are typed, identity-bearing declarations of *common* machine state
that `agent-machines` converges itself -- the reviewable-data alternative to
per-repo scripts. They sit between the Copilot **surfaces** (which converge
`~/.copilot/`) and repo-local **modules** (the arbitrary-mutation escape hatch).

A requirement package declares them under a top-level `resources:` list:

```yaml
schema_version: 4
package: your-repo/machine-defaults
authority: 0                  # optional, -1000..1000
gate: ["your-box"]
resources:
  - type: package
    id: marlocarlo.psmux        # identity within (type, manager)
    manager: winget             # winget | apt | pipx | uv-tool | pip
    authority: 10               # optional override of package authority
    version: "3.3.5"           # exact pin (optional)
    state: present              # present (default) | absent
    pin: true                   # hold at version where the manager supports it
    process_guard:              # defer replacement/removal while live
      names: ["psmux.exe"]
  - type: file
    id: psmux-settings          # display id (optional; defaults to path)
    path: "$HOME/.psmux.conf"  # $HOME / $REPO(<name>) anchored, or absolute
    format: text                # text (default) | json
    strategy: ensure-present    # enforce | ensure-present
    content: |
      set -g mouse on
  - type: self-update
    tier: watchdog              # watchdog | sweep
    state: present              # present (default) | absent
  - type: fleet-update
    tier: sweep                 # sweep (the only tier today)
    state: present              # present (default) | absent
```

## Common resource fields

Every resource type supports the same small set of cross-cutting fields:

| Field | Meaning |
| --- | --- |
| `authority` | Optional schema-v4 authority override for deterministic field selection and reporting. |
| `platforms` | Restrict to a subset of `windows` / `linux` / `wsl`. |
| `gate` | Restrict to specific machines (defaults to the package gate). |
| `owner` | Override the collision owner label (defaults to the package name). |
| `maintenance_safe` | Optional boolean, default `false`. Includes the resource in `agent-machines restore --maintenance-safe` unattended restores. When omitted, the resource stays visible in maintenance-safe restores as a skipped result with an explicit reason. |

`maintenance_safe` is an unattended-maintenance opt-in, not the default. The
one built-in exception is a `type: package` resource that declares both
`pin: true` and an explicit `version:`: when that package is **already
installed** but at the wrong version, maintenance-safe restore treats
realignment back to the declared pinned version as safe drift correction even
without `maintenance_safe: true`. First install, removal, pin-only metadata
changes, and package declarations without explicit `pin` + `version` still
require `maintenance_safe: true` to participate in unattended runs.
Read-only `gh-account` prerequisites also participate without that mutation
opt-in, so an unsatisfied required account cannot become a successful skip.

## Resource types

### `health-job`

```yaml
resources:
  - type: health-job
    state: present
    platforms: [windows, linux]
    maintenance_safe: true
```

Converge an already adopted **local** Windows or Linux health job through its installed
runtime owner. An absent local opt-in is a no-op, not enrollment. This resource
accepts only common resource fields and `state`; store/policy, account,
enabled intent and execution fields cannot be supplied by a package.
`state: absent` settles/removes the owned task or service/timer pair and withdraws
local adoption, preserving health history and unrelated native jobs.
Use [`health job configure`](health-report.md#installed-windows-enrollment)
for local preview/confirmation, and that page for replacement, rollback,
unknown-outcome custody and status. This job is not the self-update watchdog.

Ordinary `file` resources cannot write the reserved
`agent-machines.health.enrollment.json` local consent/recovery filename,
regardless of installation location, including custom roots, resolved aliases
and Win32 trailing-dot/space or default-stream filename aliases.
This applies to JSON, text and managed-block strategies;
use the dedicated lifecycle rather than manufacturing opt-in with a package.
Unrelated file resources are unchanged. This restriction is not a sandbox for
arbitrary scripts or a replacement for filesystem permissions and trusted
requirement-package admission.

### `git-config`

Converge explicitly declared keys in the current user's `.gitconfig`, using one
resolved transaction for the whole file. Identity is `(git-config, global)`;
authority is selected independently per normalized Git key. Equal-highest
disagreement is a validation error, not an arbitrary winner. A declaration owns
the complete ordered value list of each named key, not just one list element.
Section and variable names are case-insensitive; subsection spelling is retained.

```yaml
schema_version: 4
package: example/git-policy
resources:
  - type: git-config
    scope: global
    entries:
      - key: credential.https://github.example.com.helper
        values: ["", "!example-helper"]
      - key: fetch.prune
        values: ["true"]
      - key: user.obsolete
        state: absent
```

`entries` is required. A present entry requires a nonempty list of strings;
an empty string is significant, including Git's credential-helper reset.
An absent entry omits `values`. Custom paths, system/repository-local scope,
credential-bearing keys (`password`, `token`, `secret`, `extraHeader`), unknown
fields and `maintenance_safe: true` are rejected. Never put a credential in a
helper command or any other declared value. No account, helper or host defaults
are supplied.

File resources cannot own the same file, a hardlink to it, or a portable case
alias such as `.GitConfig`, even before either target exists. Case aliases are
reserved conservatively on case-sensitive hosts too, without probing by writes.
On Windows, differing `HOME` and `USERPROFILE` selections are refused before
preview unless `GIT_CONFIG_GLOBAL` explicitly names this resource's target.

Preview and apply through the existing restore owner:

```text
agent-machines restore --only git-config --json
agent-machines restore --only git-config --apply --git-config-plan-sha <preview-digest> --json
```

Consumers that must execute **only this resource type**, not another resource
or module coincidentally named `git-config`, use the same restore owner through
its strict adapter:

```text
agent-machines git-config restore --json
agent-machines git-config restore --apply --git-config-plan-sha <preview-digest> --json
```

`--repo` selects one declared repository; by default the existing adopted-CWD
and required-supplemental-repositories discovery applies. This adapter excludes
all surfaces, modules and other resource types before execution, while retaining
the same union validation, file-conflict checks, transaction and receipts.

The resource's `change_plan` has schema
`agent-machines.git-config-plan/v1`: target, existence flags, before/after
SHA-256 hashes, a declared-key value diff and `plan_sha256`. The diff shows only
changed owned keys; it never includes retained undeclared lines or uses
whole-file alignment heuristics. Valueless entries are displayed distinctly
from explicit empty strings. The digest
also binds the resolved declaration and observed file identity. `--apply`
without the exact current digest is blocked. An already-converged file needs
no mutation consent. Maintenance-safe restoration always skips this resource;
a maintenance opt-in cannot manufacture interactive consent.

Planning uses Git's parser/editor against a disposable candidate, never the
live target. Its Git commands share a five-second execution budget. Apply
holds the standard `.gitconfig.lock`, checks the original snapshot again,
verifies a unique backup before replacement and verifies the resulting bytes.
It preserves unrelated file content rather than rendering a managed block.
Competing `file` declarations, read-only targets, links/reparse points and linked
parent directories are refused. A different `GIT_CONFIG_GLOBAL` is blocked
rather than editing a file Git is not using. The standard lock serializes
cooperating Git writers; arbitrary programs that ignore that lock are not
serialized, although observed intervening changes are refused before commit.

`backup_path` names a receipt under
`~/.agent-machines/backups/git-config/<unique-id>/receipt.json`. Backups use
restrictive POSIX modes; Windows files inherit the user-home directory ACL.
Rollback is also preview-bound and refuses changed applied content or an
invalid or checksum-inconsistent receipt or backup. Its preview shows byte
hashes, not the saved file's potentially undeclared values:

```text
agent-machines git-config rollback --receipt <receipt-path> --json
agent-machines git-config rollback --receipt <receipt-path> --apply --plan-sha <rollback-preview-digest> --json
```

Rollback restores the original bytes, including line endings, or the original
absence. It does not claim to restore file identity or metadata. A post-write
verification or unconfirmed-cleanup failure is an error with `changed: true`
and the retained receipt, not an unchanged/success-shaped result.
Both text and JSON errors disclose the mutation and recovery backup. A failed
rollback can itself have changed the file; use its newly retained receipt,
not the original rollback request's receipt, for recovery.

This contract owns **declared file entries only**. Included files, system and
repository configuration remain untouched; an included or higher-precedence
setting may still affect Git's effective behavior. Account authentication,
per-source routing, effective helper/URL verification and a complete shared
updater policy remain separate. File convergence is not authentication health.

**Compatibility:** this is a provider-first resource/CLI addition. Older
engines reject the unknown resource/flags; consumers must not strip them or
fall back to an unconsented writer. Future consumers can use the selected
engine's existing restore operation and require the versioned `change_plan`
schema before sending its digest. Legacy resources retain their JSON shape
(no `change_plan` when absent), commands, defaults and effects. This addition
does not enable a new updater consumer or deploy a runtime.

### `gh-account`

Assert an explicitly declared GitHub CLI account prerequisite. Identity is
`(host, login)`, case-insensitive. This resource is **check-only**, including
under `restore --apply`: it never logs in, refreshes credentials, switches the
active account, writes configuration, stores tokens or backs up a credential.

```yaml
schema_version: 4
package: example/auth-prerequisites
resources:
  - type: gh-account
    host: github.example.com
    login: example-user
    credential_source: stored
```

`host`, `login` and `credential_source` are required. There is no inferred
account or credential-source default. `stored` accepts the CLI's keyring or
absolute `hosts.yml` source; `environment` accepts its named `GH_TOKEN`,
`GITHUB_TOKEN`, `GH_ENTERPRISE_TOKEN` or `GITHUB_ENTERPRISE_TOKEN` source.
An environment token does not satisfy a stored-account declaration. Unknown
source formats fail closed. The declaration contains names and expectations,
never credential values. Mutation selectors such as `state` and `strategy`,
and credential-bearing or unknown fields, are rejected.

Planning lists the normalized prerequisite without probing accounts. Restore,
including dry-run and maintenance-safe restore, invokes only
`gh auth status --hostname <host> --json hosts --no-refresh`. A healthy
**inactive** matching account satisfies the prerequisite without switching it.
Missing, unhealthy, ambiguous or malformed evidence produces `status: blocked`,
`changed: false` and unsuccessful overall convergence. An unrelated account's
failure does not hide a healthy declared account.

The native probe owns its child process scope, has a five-second execution
deadline and separate 64 KiB/8 KiB stdout/stderr limits. It disables prompts and
API debug output. Results retain only safe reason codes, the declaration and
the read-only command, not raw CLI output, token sources, scopes or credentials.
CLI versions without `--no-refresh` support are visibly blocked; there is no
fallback to a potentially refreshing command.

This is a typed prerequisite in the existing resource pipeline, not a generic
implementation of the `manage` disposition `prerequisite-check`. Authentication
setup and configuration changes remain separate, explicitly authorized work.

### `package`

Converge a package-manager package. Identity is `(manager, id)`, so the same
`id` under two managers is two distinct resources.

| Field | Required | Meaning |
| --- | --- | --- |
| `type` | yes | `package` |
| `id` | yes | Manager-native package id (e.g. a winget `--id`). |
| `manager` | yes | `winget`, `apt`, `pipx`, `uv-tool`, `pip`, or `versioned-python-tool`. |
| `version` | no | Exact version pin. |
| `minimum_version` | no | Schema 5 numeric compatibility floor; preserves any acceptable installed version. Cannot share a declaration with `version` or `pin: true`. |
| `blocked_versions` | no | Schema 5 known-bad numeric release prefixes; requires `minimum_version`. |
| `state` | no | `present` (default) or `absent`. |
| `source` | no | `uv-tool`/`pipx`: install from `{path: <dir>}` or `{git: <url>, ref: <optional ref>}` instead of the index. See [Installing from a source](#installing-from-a-source). `versioned-python-tool` requires `{path: <dir>}` (a local Python project). |
| `entry_points` | `versioned-python-tool` | Explicit list of console-script names to publish as launchers. |
| `install_root` | no | `versioned-python-tool`: where slots live (default `~/.agent-machines/tools/<id>`). |
| `bin_dir` | no | `versioned-python-tool`: the shared launcher directory (default `$UV_TOOL_BIN_DIR`, `$XDG_BIN_HOME`, else `~/.local/bin`; a relative environment value is resolved against the working directory of the restore). |
| `python` | no | `versioned-python-tool`: the uv-managed interpreter request (version or specifier). Defaults to the project's `[project] requires-python`; one of the two is required. |
| `pin` | no | Hold at `version` where supported. With a schema-5 compatibility declaration, explicit `false` removes a WinGet pin; omission preserves pin metadata. |
| `process_guard.names` | no | Exact process image names that defer replacement/removal while running. Windows process probing is supported now; an unavailable/unsupported probe defers safely. |
| `platforms` | no | Restrict to a subset of `windows` / `linux` / `wsl`. |
| `gate` | no | Restrict to specific machines (defaults to the package gate). |
| `owner` | no | Override the collision owner label (defaults to the package name). |

Manager support matrix:

| Manager | Platforms | Pin |
| --- | --- | --- |
| `winget` | windows | yes (`winget pin add`) |
| `apt` | linux, wsl | yes (`apt-mark hold`) |
| `pipx` | windows, linux, wsl | no |
| `uv-tool` | windows, linux, wsl | no |
| `pip` | windows, linux, wsl | no |
| `versioned-python-tool` | windows, linux, wsl | no (see [Versioned Python tool](#versioned-python-tool)) |

Apply detects current state first. An absent package uses the manager's install
operation; a present package at the wrong version uses its native update/upgrade
operation; both verify the exact desired postcondition where supported. Pinning
is reconciled separately. A `process_guard` applies only to replacement/removal,
not first install or pin metadata. A matching process, failed probe, unsupported
probe platform, or missing probe binary returns `status: deferred` without
mutation, and reports the reason plus the command that remains pending. If
installed package state cannot be established, guarded mutation also defers
instead of assuming that the package is absent.

#### Installing from a source

A `uv-tool` or `pipx` package may declare exactly one `source`, for a
third-party tool that is not published to an index (or must come from a fork
or a pinned commit). This is the ordinary `uv tool install` / `pipx install`
of a source tree; it is not a deployment channel for framework-owned runtimes
(plugin runtimes keep their own installers, version slots and binstubs), and
it does not schedule or run the installed tool.

```yaml
resources:
  - type: package
    id: acme-tool              # the installed tool name: detection + uninstall
    manager: uv-tool
    source: { path: ../../../tools/acme-tool }
  - type: package
    id: other-tool
    manager: pipx
    source: { git: https://github.com/acme/other-tool.git, ref: v1.2.0 }
```

A relative `path` (after `~` expansion) is anchored at the directory of the
requirement-package file that declares it; `git` installs
`git+<url>[@<ref>]`. Any other manager rejects `source` at validation (except
`versioned-python-tool`, which accepts only a local `path`), as do
values starting with `-` and whitespace or `@` in `git`/`ref`. Packages that
declare different sources for the same identity are a `resource-conflict`
error.

Installs and updates run `uv tool install --force <spec>` /
`pipx install --force <spec>`; `id` still names the installed tool, so
detection and `state: absent` uninstall are unchanged. An installed tool with
no declared `version` is left as is: declare `version` (or `minimum_version`)
to force a reinstall from the source when the installed version differs,
including after moving `ref`.

#### Versioned Python tool

`manager: versioned-python-tool` is an explicit opt-in for a local Python
project that must be replaced safely while an earlier version may still be
running (for example a scheduled job on Windows, where `uv tool install --force`
fails on a running launcher). `uv-tool` behavior is unchanged; a tool installed
this way is managed by agent-machines and is not listed or upgraded by
`uv tool list` / `uv tool upgrade`. The first version supports only a local
project `source: {path: ...}` and explicit `entry_points`; it takes the version
from the project's static `[project]` metadata (so `version`, `minimum_version`,
`pin`, `process_guard` and `state: absent` are rejected at validation).

```yaml
resources:
  - type: package
    id: acme-tool
    manager: versioned-python-tool
    source: { path: ../../../tools/acme-tool }
    entry_points: [acme-hub, acme-sync]
```

The install root holds immutable generations (`versions/<generation>`), a
plain-text `current-version` selector, an ownership record
(`.agent-machines-tool.json`), a `staging/` directory for in-progress builds and
a `launchers/<content-id>/` directory per launcher generation; each entry point gets a launcher in the shared
`bin_dir`. The runtime helpers are the plugin's shipped `versioned_runtime`
family, and children run through `installer_engine_process.run_owned`.

- **One owner at a time.** A reconcile takes an exclusive kernel lease on the
  normalized install root and re-checks under it, so a second reconcile waits
  (and reports `blocked` after the timeout). The lock file is never deleted and
  the OS releases it when its holder dies; there is no PID or timestamp
  staleness logic.
- **One tool per install root.** The root records its owner (manager and `id`,
  plus the launcher paths it has published) under that lease. A root that is non-empty without the record, or that records
  another `id`, is reported `blocked` with no changes (also for `--dry-run`), so
  two tools never flip each other's `current-version` or collect each other's
  generations. Give each tool its own `install_root`.
- **Build, verify, then switch.** The source is copied into `staging/<generation>/`
  inside the root and built into a wheel there (the project is never written to),
  installed into a new private generation, and its version and every declared entry
  point are verified. The staged copy is re-fingerprinted and its `[project]`
  name and version re-read first: if the project changed after it was fingerprinted
  nothing is built or published (the run reports an error; rerun it). Only then is the generation marked complete. All launchers
  are published **before** `current-version` is switched atomically; if a launcher
  cannot be published or the switch fails, the previous selection stays and the
  launchers this run created or replaced are put back. Each launcher names the
  immutable, content-addressed `launchers/<content-id>/` directory of its own
  generation; a new one is written beside the old one, never over it, and is removed
  again if the switch fails, so a restored launcher still runs. After a successful
  switch a launcher directory is collected only when no launcher of this install
  (declared or not) names it and it is not the one the replaced launchers named.
  Every launcher path is added to the ownership record, as an absolute path, before
  it is written, so launchers left in a former `bin_dir` (or a relative
  `UV_TOOL_BIN_DIR` resolved from another working directory) still count; if a
  recorded launcher cannot be checked, no launcher directory is collected. An
  ownership record that cannot account for its launchers (written before launcher
  paths were recorded, or holding a relative path) pins every launcher directory
  present at that point; pinned directories are never collected automatically. A
  failed build, install or verification leaves the previous selection untouched and
  discards the candidate together with its stage.
- **What counts as the same install.** A generation is reused only if the source
  fingerprint **and** the declaration (`python`, `entry_points`) match. A source
  change without a version bump, or a changed `python` or `entry_points`, installs a
  new generation (`<version>+repair.<id>`). A generation that is reused (for example
  the rollback generation after reverting the source) is verified like a fresh one
  first; one that no longer verifies is not selected, a new generation is built.
- **Unsupported input.** A symbolic link in the source, or anything else the
  source fingerprint cannot cover, is reported as an `error` for that resource
  before any change; it never aborts the rest of the run.
- **Unconfirmed stops.** If a child's process tree cannot be confirmed stopped (a
  timeout whose teardown failed, or a stop-API error) nothing is switched and the
  candidate and its stage are kept untouched: its construction lease (and, on
  Windows, the guardian's retention lease) stays held while the process runs, cleanup
  skips them, and the next run retries in a new generation. A later run reclaims the
  stage once none of the construction, retention and publication leases is held, the
  same test slot cleanup applies. A process still running from the candidate after install also blocks
  publication.
- **Project-owned managed Python.** The tool's interpreter is the project's, not
  agent-machines': the request is the declaration's `python` option, else the
  project's `requires-python` (a project with neither is an `error`; uv never picks
  a default). The build and the generation's environment are created with
  `--managed-python --python <request>`, and the build children run with the
  interpreter-selection variables (`UV_PYTHON`, `UV_NO_MANAGED_PYTHON`,
  `VIRTUAL_ENV`, ...) removed, so a shell or the agent-machines runtime cannot
  steer them to a system interpreter. On Windows an `X.Y` request is first pinned
  to the exact managed patch the installer engine's `Resolve-UvManagedPatchVersion`
  reports (restore prepares it with `uv python install --no-bin --no-registry X.Y`,
  the bootstrap's form, when none is prepared yet; only after the declaration, the
  install root's owner and the launcher names are validated and the install lock is
  held, so a refused or `--dry-run` reconcile never downloads a Python), and that one selection is used
  for the build, slot identity, admission and both launchers, so RedirectionGuard's
  refusal of the `X.Y` path (`os error 448`) cannot affect any step. The
  environment is then built by the engine's `New-SignedVenv` (a signed uv-managed
  base when one is prepared, else its resilient `uv venv --managed-python`); elsewhere
  by `uv venv --managed-python --python <request>`. The engine runs as the installer
  driver starts it: `-NoProfile -NonInteractive -ExecutionPolicy Bypass` for that
  process only (a Restricted machine or user policy is not changed and does not stop
  it), with native stderr not treated as an error, under Windows PowerShell 5.1 or
  PowerShell 7. A `uv` or engine query that does not answer in time reports `blocked`
  with nothing changed. This is the same boundary as the
  [project-owned managed Python](../../../docs/install-contract.md#project-owned-managed-python)
  contract: install prepares, a launch only finds.
- **Slot admission.** A generation is reused only while its base interpreter
  (`pyvenv.cfg` `home`) lies under uv's managed-Python directory and the shared
  prepared-only resolver (`agent_procutil.managed_python.resolve_runtime_python`)
  admits its interpreter, and every declared entry point is present; a candidate
  that fails this check after construction
  is discarded, never selected. The construction protocol is part of each
  generation's identity, so a generation built before managed-only construction
  (which could rest on a system Python) never matches: it keeps serving the
  launchers until the switch, and restore rebuilds it as `<version>+repair.<id>`
  under a new construction lease. A generation whose base is gone or not
  admitted is rebuilt the same way.
- **Running tools keep their slot.** A launcher resolves the selected generation
  once per start and holds a shared lease on it while the tool runs, so a switch
  never changes a running process and a new start uses the new generation. No
  interpreter is recorded: every start asks `uv` on `PATH` for an already prepared
  managed Python matching the request (`uv python find --system --no-project
  --managed-python --no-python-downloads --offline --no-config`, with the selection
  variables cleared for that lookup only) and runs the stdlib launcher under it
  (`-I -B`). Both shim forms (`.cmd` and POSIX `sh`) do this, and accept the
  lookup only when `uv` exits 0 and prints exactly one existing absolute file path.
  `uv` is resolved once from the absolute `PATH` entries only (on Windows a drive or
  UNC entry written with `/` counts too), never the working
  directory (restore resolves it the same way), and the shim hands that exact path to
  the launcher (`AGENT_MACHINES_TOOL_UV`, not passed on to the tool), so the lookup
  and admission use the same `uv`. This helper lookup is separate from admitting
  the generation: after pinning it, the launcher applies restore's own admission
  predicate, so its base (`pyvenv.cfg` `home`) must lie under `uv python dir` and the
  prepared-only lookup must name the generation's own interpreter. A path that uv
  merely echoes back (a system Python, or a venv on one) is not admitted. A launch never
  downloads or substitutes an interpreter, and each failure has its own exit and
  action, all before anything of the tool starts: `uv` not on `PATH` exits 127
  (install uv or add it to `PATH`); no prepared managed Python for the request
  exits 69 and a broken or unadmitted generation exits 78 (both: run
  `agent-machines restore`, which prepares or rebuilds exactly that); no active
  version exits 70. The tool's own process gets the same environment with the
  interpreter-selection variables (`PYTHONHOME`, `PYTHONPATH`, `UV_PYTHON`, ...)
  removed and every other variable kept. A generation removed
  after the shim read `current-version` cannot take the launcher's interpreter away;
  if it was removed before the lease could be taken, the launcher resolves
  `current-version` again and pins that. This happens before any part of the tool
  has started, so a tool is never run twice.
- **Cleanup.** After a switch, idle generations are removed, except the current
  one, the generation just replaced (kept for rollback) and any generation with
  a live lease or process. A kept generation is reclaimed by a later update once
  its owner has exited. Cleanup output may include the runtime's own
  `gc:` notices.
- **Shared launcher directory.** A launcher is created with an atomic
  no-overwrite publish, so of two installs racing for one name exactly one wins
  and the loser reports `blocked` having changed nothing. An outdated launcher is
  replaced only while it still carries this install's first-line marker (id and
  root). An existing command that is not owned, including a Windows
  `.exe`/`.bat`/`.com` that `PATHEXT` would run first (for example from an earlier
  `uv tool install`), is never overwritten: the resource reports `blocked` until it
  is removed.
- **No-op and dry-run.** A current install takes no lock and writes nothing.
  `--dry-run` reads state without taking a lease and writes nothing.

Constraints: the manager needs `uv` on `PATH` (at install and at every launch) and the plugin payload's `scripts/`
helpers. It finds them through `AGENT_MACHINES_PAYLOAD_ROOT` (which the plugin's own
launchers export for the payload they run from), else through the install record
the PATH binstub itself uses to find its payload (`~/.agent-machines/payload-dir`,
because that binstub runs the runtime without the variable), and only then falls
back to the `scripts/` directory beside the package's own source tree (a checkout
or an editable install). The installed package lives in a separate runtime
environment, so it is never assumed to sit next to the payload.

#### Minimum plus known-bad exclusions

```yaml
schema_version: 5
package: example/windows-tools
gate: ["*"]
resources:
  - type: package
    id: marlocarlo.psmux
    manager: winget
    minimum_version: "3.3.5"
    blocked_versions: ["3.3.6"]
    pin: false
    process_guard:
      names: ["psmux.exe"]
    platforms: [windows]
```

Versions have two to four numeric components, compared numerically with
missing trailing components treated as zero. Each exclusion matches its
declared numeric prefix: `3.3.6` excludes that release and its revision
variants; `3.3.6.1` excludes only that complete four-component version.
There is no speculative upper bound. An installed `3.4.0`, `3.10.0` or later
acceptable version is left unchanged, not upgraded merely because it is old.
Absent or incompatible packages use the manager's ordinary install/upgrade
without an exact target, then verify the resulting compatibility constraint.
Unknown installed state defers; a present package with an unparseable version
blocks rather than being replaced on a guess. A successful manager exit is
not sufficient when the resulting version is still excluded or below the floor.

Explicit `pin: false` is a migration request, not the default: it removes and
verifies only this package's WinGet pin. Other managers report unsupported pin
removal rather than silently claiming it. Omitting `pin` leaves existing
metadata alone. If replacement is needed, process deferral covers the entire
operation, including planned pin removal; compatible-package pin metadata can
be reconciled without stopping sessions. Unattended mutation still requires
the existing maintenance-safe opt-in.

Publish schema-5 engine support before adopting these declarations. An older
engine, including a provider rollback, refuses schema 5 before effects; do not
drop the schema or constraints to work around that refusal. Existing schema
1-4 exact pins and unspecified-presence resources retain their behavior.

### `file`

Converge a canonical config file. Identity is the normalized `path` plus a
`block` id (empty for whole-file strategies), so distinct managed blocks in one
file are separate, compatible resources.

| Field | Required | Meaning |
| --- | --- | --- |
| `type` | yes | `file` |
| `path` | yes | `$HOME/...`, `$REPO(<name>)/...`, or an absolute path. |
| `id` | no | Display id (defaults to the path). |
| `format` | no | `text` (default) or `json` (not valid with `managed-block`). |
| `strategy` | no | `enforce` (default), `ensure-present`, or `managed-block`. |
| `block` | managed-block only | Stable block identity; also derives the markers. |
| `begin` / `end` | no | Explicit marker override (default derived from `block`). |
| `state` | managed-block only | `present` (default) or `absent` (remove the block). |
| `content` | no | The desired content (whole file, or just the block body for `managed-block`). |

Strategy semantics:

- **text / enforce** -- the file content is made exactly `content`.
- **text / ensure-present** -- the file is created with `content` only if it is
  missing; an existing file is left untouched.
- **text / managed-block** -- the engine owns *only* a marked block inside an
  otherwise user-owned file. It refreshes the block to `content` (the block
  body), preserves all other lines verbatim, trims trailing blank lines so
  repeats never accumulate them, and re-appends the block after a single blank
  separator. `state: absent` removes the block and leaves the rest untouched.
- **json / enforce** -- `content` is deep-merged authoritatively over the live
  JSON (declared keys win, siblings preserved).
- **json / ensure-present** -- `content` is applied as a floor (only fills in
  keys that are absent).

The `managed-block` markers default to `# >>> <block> >>>` / `# <<< <block> <<<`
(comment-style `#`), matching the convention used by opt-in keybind blocks. Set
`begin`/`end` explicitly to interoperate with an existing block that uses
different markers.

Writes are atomic and back up any existing file under
`~/.agent-machines/backups/` before mutating. A `$REPO(<name>)` anchor that does
not resolve to a known repo is skipped with a reason rather than guessed.

### `registry`

Converge a single Windows registry **value**. Identity is
`(canonical key, value name)`, folded case-insensitively (hive short names like
`HKCU` expand to `HKEY_CURRENT_USER`). Windows-only; filtered out on other
platforms.

| Field | Required | Meaning |
| --- | --- | --- |
| `type` | yes | `registry` |
| `path` | yes | The key, e.g. `HKCU:\Software\App` or `HKEY_CURRENT_USER\Software\App`. |
| `name` | no | Value name (defaults to `""`, the key's default value). |
| `id` | no | Display id (defaults to the path). |
| `value` | no | Desired data. |
| `value_type` | no | `String` (default), `ExpandString`, `MultiString`, `DWord`, `QWord`, `Binary`. |
| `state` | no | `present` (default) or `absent` (delete the value). |

Apply queries the current value first via `reg.exe`, then writes
(`reg add ... /f`) only when the value or type differs, or deletes
(`reg delete ... /f`) for `state: absent`. If `reg` is not on PATH the resource
is skipped with a reason.

`DWord` and `QWord` data are compared numerically: decimal declarations (including
YAML integers) and `0x`-prefixed hexadecimal strings match equivalent hexadecimal
`reg query` output. Values must fit the unsigned 32-bit or 64-bit type.
Other data retain exact text comparison, and a different registry type still
requires a write even when its data represent the same number.

### `feature`

Converge an OS feature via a named `manager`. Identity is `(manager, id)`.

| Field | Required | Meaning |
| --- | --- | --- |
| `type` | yes | `feature` |
| `manager` | yes | `windows-optional-feature`, `windows-capability`, or `linux-systemd`. |
| `id` | yes | Feature / capability / unit name. |
| `state` | no | `present` (default) or `absent`. |

Manager matrix:

| Manager | Platforms | Backend | present / absent |
| --- | --- | --- | --- |
| `windows-optional-feature` | windows | DISM `/get-featureinfo`, `/enable-feature`, `/disable-feature` | Enabled / Disabled |
| `windows-capability` | windows | DISM `/get-capabilityinfo`, `/add-capability`, `/remove-capability` | Installed / removed |
| `linux-systemd` | linux, wsl | `systemctl is-enabled` / `enable` / `disable` | enabled / disabled |

Apply detects current state first and acts only when it differs. On an
unsupported platform, an unknown manager, or a missing backend binary, the
resource is skipped with a reason (never a hard failure).

### `power-setting`

Converge one setting in a Windows power scheme. Identity is
`(scheme, subgroup, setting)`, case-folded with the documented fixed aliases
(`SCHEME_BALANCED`, `SCHEME_MIN`, `SCHEME_MAX`, `SUB_BUTTONS`, `LIDACTION`, and
`PBUTTONACTION`) canonicalized to GUIDs so alias/GUID declarations collide.
The dynamic `SCHEME_CURRENT` alias remains its own identity because its GUID is
live machine state rather than a manifest constant.

| Field | Required | Meaning |
| --- | --- | --- |
| `type` | yes | `power-setting` |
| `subgroup` | yes | Power subgroup GUID or alias, such as `SUB_BUTTONS`. |
| `setting` | yes | Power-setting GUID or alias, such as `LIDACTION`. |
| `scheme` | no | Scheme GUID or alias; defaults to `SCHEME_CURRENT`. |
| `id` | no | Display id (defaults to `subgroup/setting`). |
| `ac` | one of AC/DC | Desired plugged-in value index. |
| `dc` | one of AC/DC | Desired battery value index. |

Values may be unsigned integers (for arbitrary settings) or the friendly action
names `do-nothing`, `sleep`, `hibernate`, `shut-down`, and
`turn-off-display`. The friendly names map to the standard action indexes 0-4
and should be used only for settings whose documented values are those actions.

Apply reads hidden and visible settings with `powercfg /QH`, changes only the
drifted AC/DC side, reactivates the scheme only when it is active, and queries
again to verify the exact stored postcondition. If a write or activation fails,
the handler restores any indexes it already changed so the next restore still
sees drift and retries. A failed query or post-apply mismatch is an error rather
than a success-shaped fallback. `state` is not supported: power settings are
always declarations of desired AC/DC indexes.

### `self-update`

Declare machine-local opt-in for one unattended `agent-machines self-update`
tier. Identity is `tier`, so `watchdog` and `sweep` are independent resources
with independent authority and locking. The declaring package can live in any
adopted repo -- most commonly your own knowledge/control repo, since this is
never authored in `copilot-extensions` itself -- or, when no such repo is
bound/reachable, in the home-relative user-scoped root
`~/.agent-machines/config/` (`all/` or `machines/<machine>/`), which needs no
adoption or registry at all. See the `agent-machines-setup` skill's *Enable a
regular unattended maintenance schedule* section for the resolution order.

| Field | Required | Meaning |
| --- | --- | --- |
| `type` | yes | `self-update` |
| `tier` | yes | `watchdog` or `sweep`. |
| `state` | no | `present` (opted in; default) or `absent` (opted out). |
| `platforms` | no | Restrict to a subset of `windows` / `linux` / `wsl`. |
| `gate` | no | Restrict to specific machines (defaults to the package gate). |
| `owner` | no | Override the collision owner label (defaults to the package name). |

`watchdog` is the narrow hourly dtssh-launcher liveness tier; `sweep` is the
broader daily pull + repo `update` + **maintenance-safe** restore tier.
Declaring the resource controls both `agent-machines self-update run` and the
machine-local scheduler presence reconciled by `agent-machines self-update
install` and `agent-machines restore --apply` (Windows Scheduled Tasks; Linux /
WSL `systemd --user` timers). The registered command always targets the stable
`agent-machines` management binstub (`~/.local/bin/agent-machines` on POSIX,
`agent-machines.cmd` on Windows), so runtime slot updates do not leave the
scheduler pinned to an old version:

- `run` resolves the selected tier first and is a clean no-op when it is
  opted out.
- `install` resolves the same authority-selected state first and attempts
  Scheduled Task registration only for tiers whose resolved state is `present`.
- `restore --apply` treats Scheduled Task presence as ordinary machine drift:
  a newly opted-in tier is registered (or returns the same explicit
  elevate-and-retry instruction), and a newly opted-out tier is removed without
  a separate install/uninstall step.

The watchdog's local dtssh launcher and host-health checks are Windows-only.
Linux/WSL runs report those two steps as `skipped` without reading Windows
configuration or launching PowerShell. Outbound `agent-ssh refresh-mesh` still
runs on either platform, retaining its existing optional-peer/no-mesh skips
and unreachable-peer failures. A successful watchdog run is not proof of
local SSH service health on Linux/WSL.

### `fleet-update`

Declare machine-local opt-in for the unattended `agent-machines fleet-update`
sweep. Identity is `tier`; today there is a single `sweep` tier.

| Field | Required | Meaning |
| --- | --- | --- |
| `type` | yes | `fleet-update` |
| `tier` | yes | `sweep` (the only tier today). |
| `state` | no | `present` (opted in; default) or `absent` (opted out). |
| `platforms` | no | Restrict to a subset of `windows` / `linux` / `wsl`. |
| `gate` | no | Restrict to specific machines (defaults to the package gate). |
| `owner` | no | Override the collision owner label (defaults to the package name). |

A distinct resource from `self-update` (different scheduler, state directory,
and lock namespace, so a bug in one can never affect the other's already-
deployed mechanism): `sweep` runs `worktree-manager update` once a day,
independent of and in parallel with any `self-update` tiers. Declaring the
resource controls both `agent-machines fleet-update run` and the machine-local
scheduler presence reconciled by `agent-machines fleet-update install` (Windows
Scheduled Tasks; Linux/WSL `systemd --user` timers). The registered command
targets the stable `worktree-manager` binstub (`~/.local/bin/worktree-manager`
on POSIX, `worktree-manager.cmd` on Windows) -- not the `agent-machines`
binstub self-update uses -- so the fleet-wide plugin install/update
orchestration the Worktree Manager already owns runs asynchronously on a
schedule, rather than only inline during an interactive `worktree-manager
update` invocation:

- `run` resolves the selected tier first and is a clean no-op when it is
  opted out.
- `install` resolves the same authority-selected state first and attempts
  Scheduled Task registration only for tiers whose resolved state is `present`.
- `status` / `uninstall` mirror `self-update`'s equivalents.

The created Windows tasks run only when the user is logged on, matching the
interactive credential/token needs of the dtssh watchdog and restore sweep.

### `copilot-cli-update`

Manage the Copilot CLI's own built-in self-updater. Windows only for now
(singleton identity -- there is one Copilot CLI per machine, so unlike
`self-update`/`fleet-update` there is no per-instance key such as `tier`).

| Field | Required | Meaning |
| --- | --- | --- |
| `type` | yes | `copilot-cli-update` |
| `auto_update` | one of `auto_update` / `pinned_version` | `false` disables the CLI's own update check on startup; `true` (or omitted) restores its default (enabled). |
| `pinned_version` | one of `auto_update` / `pinned_version` | Exact `FileVersionInfo.FileVersion` to converge the installed binstub to (e.g. `"1.0.88"`). |
| `platforms` | no | Restrict to a subset of `windows` / `linux` / `wsl` (the handler itself is Windows-only regardless). |
| `gate` | no | Restrict to specific machines (defaults to the package gate). |
| `owner` | no | Override the collision owner label (defaults to the package name). |

The CLI's self-updater hot-swaps the installed binary directly on launch
(rotating the prior binary aside as `copilot.exe.old-<pid>-<unixms>` next to
it under the WinGet Links directory), entirely independent of any package
manager. Once it has touched a winget-installed binary, winget itself can no
longer reconcile it (`winget install` refuses with "Unable to remove Portable
package as it has been modified") -- this is why pinning the CLI needs its own
resource type rather than `type: package`.

- `auto_update: false` persists a `COPILOT_AUTO_UPDATE` user environment
  variable via the registry (`HKCU\Environment`), which the CLI reads to skip
  its own update check. `auto_update: true` removes any override.
- `pinned_version` converges the installed binstub to an exact version by
  restoring a backup the self-updater already rotated aside. It never
  fabricates or downloads a binary: with no matching backup, the resource
  reports **blocked** (a real precondition this run cannot satisfy) rather
  than a false success. If the binstub itself is not found at the resolved
  location (e.g. a non-WinGet install), the resource reports **skipped**.

## Path anchors

| Anchor | Resolves to |
| --- | --- |
| `$HOME/<rest>` | The target user's home directory. |
| `$REPO(<name>)/<rest>` | The checkout root of the contributing repo `<name>`. |
| `/absolute/path` | Used as-is. |

## Collision handling

When two packages target the same resource identity, authority is resolved per
semantic field. A unique highest authority selects that field and emits
structured selected/superseded provenance plus an informational
`authority-supersession` finding. Equal-highest disagreement retains the
existing error (or advisory for differing `ensure-present` file content).
Declarations are not filtered wholesale, so unrelated fields and conservative
compatibility data from lower-authority declarations remain effective:

| Situation | Result |
| --- | --- |
| package `present` + `absent` | highest authority wins; equal-highest disagreement errors |
| package two different `version` pins | highest authority wins; equal-highest disagreement errors |
| package compatibility floors differ | highest numeric minimum across all declarations wins |
| package known-bad exclusions differ | exclusions are unioned across all declarations |
| package exact pin violates a compatibility constraint | error, independent of pin authority |
| package `pin` flags differ | OR'd to pinned (compatible) |
| package `process_guard.names` differ | names are case-folded and unioned (conservative, compatible) |
| resource `maintenance_safe` flags differ | OR'd to maintenance-safe (compatible opt-in) |
| file two `enforce` with different `content` | highest enforce authority wins; equal-highest disagreement errors |
| file conflicting `format` | highest authority wins; equal-highest disagreement errors |
| file `enforce` + `ensure-present` | enforce wins (advisory) |
| file two `ensure-present` with different content | highest authority wins; equal-highest disagreement keeps the deterministic advisory |
| file same `(path, block)` with different state or content | highest field authority wins; equal-highest disagreement errors |
| file same `(path, block)` with different begin/end markers | error regardless of authority; marker migration is not implicit |
| file distinct `block` ids in one file | compatible (coexist) |
| file whole-file owner + managed block on one path | error |
| registry `present` + `absent` | highest authority wins; equal-highest disagreement errors |
| registry conflicting `value` or `value_type` | highest field authority wins; equal-highest disagreement errors |
| feature `present` + `absent` | highest authority wins; equal-highest disagreement errors |
| power setting conflicting `ac` or `dc` value | highest authority for that power source wins; equal-highest disagreement errors |
| self-update `present` + `absent` | highest authority wins; equal-highest disagreement errors |
| fleet-update `present` + `absent` | highest authority wins; equal-highest disagreement errors |
| package conflicting `source` | error |
| copilot-cli-update conflicting `auto_update` or `pinned_version` | highest authority wins; equal-highest disagreement errors |

File `format` and `content` are selected from declarations participating in the
winning strategy (`enforce` when present, otherwise `ensure-present`), so
resolution never synthesizes a format/content pair that no compatible
declaration supplied. Invalid JSON content is an error result, not a successful
skip.

Package `pin` remains an OR across every declaration, and
`process_guard.names` remains a case-folded union across every declaration.
Whole-file and managed-block ownership of the same path remains a hard error
regardless of authority. The deterministic selection is stable regardless of
package order, so plans and drift keys are reproducible. Errors block
`restore`; advisories and authority information do not.

## CLI

Resources appear in every verb:

- `agent-machines plan` lists each resolved resource with a one-word summary
  and contributors, then renders any source-qualified authority decisions.
- `agent-machines validate` reports resource collisions alongside surface and
  bootstrap findings.
- `agent-machines restore` applies resources between surfaces and modules;
  `--dry-run` (the default) previews the exact commands / writes, `--apply`
  performs them, and `--only <id|type|type:id>` restricts the run to a resource
  (and skips modules when nothing else is selected).
- `agent-machines restore --maintenance-safe` still reconciles every `manage:`
  Copilot settings/permissions entry, runs runtime spot checks for installed
  runtime plugins, and applies only resources that explicitly declare
  `maintenance_safe: true` plus the package pinned-version realignment exception
  above. **Repo-local `modules:` default to excluded** (reported as `skipped`,
  not run) unless the individual module declares boolean `maintenance_safe: true`
  or `--only <module>` names it explicitly. Module opt-in is consent to execute
  trusted code, not an inherent safety guarantee or a bypass of normal
  machine/platform, source or dry-run gates. Explicit nonboolean module flags
  are manifest errors. Excluded resources and modules
  remain visible as `skipped` results with a reason; plain restore behavior is
  otherwise unchanged.
- `agent-machines restore --json` includes a `resources` list (each result has
  `status: ok|changed|deferred|skipped|error`), a `plan.resources` list, and
  stable `authority_decisions`. Any resource error makes the top-level `ok`
  false and the command exit nonzero.

## Adopter guide

To move a common fact out of a per-repo restore script and into resources:

1. Identify the fact's *identity* -- a package `(manager, id)`, a config file
   `path`, or a power setting `(scheme, subgroup, setting)`. If two repos already
   manage it, they will now collision-check.
2. Add a `resources:` entry to the requirement package that should own it, gated
   to the right machines.
3. Delete the imperative step from the repo-local module (or leave the module
   for the parts that are genuinely bespoke -- resources and modules coexist).
4. `agent-machines validate` to confirm no cross-package collision, then
   `agent-machines restore` (dry-run) to preview, and `--apply` to converge.

Backward compatibility: a package with no `resources:` key resolves to an empty
list, and existing `manage` / `modules` behavior is unchanged.

### PSMux acceptance case

PSMux (the `psmux` terminal multiplexer) is the canonical first adopter. Its
desired state on a Windows box is exactly two resources: the pinned package, and
a `managed-block` file that owns *only* the opt-in keystroke-passthrough keybind
block inside the user-owned `~/.psmux.conf`.

```yaml
resources:
  - type: package
    id: marlocarlo.psmux
    manager: winget
    version: "3.3.5"           # pinned: a later build regressed session attach
    state: present
    pin: true
    process_guard:
      names: ["psmux.exe"]     # defer version replacement while sessions are live
  - type: file
    id: psmux-keybinds
    path: "$HOME/.psmux.conf"
    strategy: managed-block
    block: "agent-worktrees mux keybinds (opt-in)"
    content: |
      # Only the prefix (Ctrl+B) is intercepted; unbound keys reach the application.
      set -g prefix C-b
      unbind-key -a -T root
      # PSMux handles both wheel directions natively, outside the root key table.
      # Forwarding still depends on the target/application's mouse capabilities.
      set -g mouse on
      set -g scroll-enter-copy-mode off
      # Disable Windows Ctrl+V paste interception.
      set -g paste-detection off
```

This is the exact schema a downstream repo adds to the requirement package that
owns PSMux provisioning. The `managed-block` strategy derives its markers from
`block` as `# >>> agent-worktrees mux keybinds (opt-in) >>>` /
`# <<< agent-worktrees mux keybinds (opt-in) <<<`, which match the block a prior
imperative `apply-mux-keybinds` script wrote by hand -- so adopting the resource
takes over the existing block seamlessly and the custom persistence script can
be deleted. The rest of `~/.psmux.conf` (the user's own status options and
any hand edits) is preserved; only the marked block is engine-owned, and it is
refreshed idempotently on every restore. Setting `state: absent` on the same
resource removes the block cleanly.
