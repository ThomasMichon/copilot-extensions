# Pattern: standalone-service-layout

**Serves:** *Vision installer* §Behaviors/`out-of-plugin-delivery`; the
`agent-dispatch-standalone-container` and `agent-index-standalone-service`
efforts' own convention surveys.
**Exemplars:** `services/dispatch/` (formerly `agent-dispatch-service/`),
`services/index/` (formerly `agent-index-service/`), `worktree-manager/`,
`fleet-manager/` (pre-existing, grandfathered — see Status below).

## Problem

A standalone, out-of-plugin package (one delivered as its own fetch-and-run
payload rather than through the Copilot plugin pipe — see
[`out-of-plugin-delivery`](../../visions/installer/README.md#out-of-plugin-delivery))
needs a top-level repo directory distinct from `plugins/<name>/`. The
convention that emerged organically (`agent-dispatch-service/`,
`agent-index-service/`, now migrated — see Status) stutters: `agent-<topic>` is already the plugin's own
name (`plugins/agent-<topic>/`), so prefixing the standalone twin with the
same `agent-` and suffixing `-service` produces a name that differs from its
plugin sibling only by an easily-missed suffix, while adding no information a
dedicated top-level location wouldn't already convey.

A second, related problem: the **public, durable install entry point** for a
standalone service (the one-line `curl … | bash` / `iex …` a user runs, or
any URL a plugin's own installer hardcodes to fetch it, as
`plugins/agent-dispatch/scripts/install.{ps1,sh}`'s first-use provisioning
does for `services/dispatch/bootstrap.{ps1,sh}`) is easy to
couple directly to the package's current repo path. Once published, that URL
is a compatibility surface future reorganizations must not silently break.

## Standard approach

### Four-tier repository layout and consistent domain naming

Separate Copilot prose/connectors from runtime implementation source across
four top-level directories that share one consistent **domain ID** (`dispatch`,
`pull-requests`, `index`, `chat`, `ssh`, `vault`, `worktrees`, `machines`,
`fleet`, `gateway`, `worker-pool`) without forcing fictitious pairs where only
an app or only a container service exists:

| Tier | Path | Naming convention | Owns |
|---|---|---|---|
| **Shared libraries** | `libs/<lib>/` | `agent-<lib>` | Reusable Python/TS libraries (`pr-filters`, `credential-relay`, `agent-procutil`, `zdd`). No CLIs, daemons, or plugin prose. |
| **User-space apps** | `apps/<domain>/` | CLI & pkg: `agent-<domain>` (and `fleet-manager`) | Host-native CLI, local client, and optional host daemon (e.g., `apps/pull-requests` -> `agent-pull-requests`, `apps/dispatch` -> `agent-dispatch`, `apps/vault` -> `agent-vault`). |
| **Container services** | `services/<domain>/` | Pkg & OCI image: `agent-<domain>-service` | Containerized fleet service (e.g., `services/dispatch`, `services/pull-requests`, `services/index`, `services/chat`, `services/ssh`, `services/gateway`). Ships `Containerfile`, `loadout-template.json`, `service-contract.json`, and `src/agent_<domain>_service/`. |
| **Copilot plugins** | `plugins/<domain>/` | `agent-<domain>` (or `<domain>`) | **Pure prose and thin scripts only:** `plugin.json`, `skills/`, `agents/`, `rules/`, `hooks.json`, and minimal `PATH`-invoking frontdoor scripts. Zero tool/service Python `src/`, zero `pyproject.toml`, zero venv construction. |

**Reserve `agent-<topic>` for user-facing CLI/plugin names, not nested directory
stutter.** Inside `apps/` and `services/`, use the bare domain name
(`apps/pull-requests/`, `services/pull-requests/`) so user-space peer and
containerized service match 1-to-1 by domain ID.

**Migrate source out of `plugins/` last via a dual-layout updater.** Do not
rename directories before updating the materializer (`tools/materialize_main.py`)
and the explicit setup/update driver (`worktree-manager/scripts/update_entry.py`,
plus standalone `install/<domain>/bootstrap.{sh,ps1}` entrypoints) to resolve
both legacy `plugins/*/src` and new `apps/<domain>/` + `services/<domain>/`
layouts. Keep provisioning exclusively in explicit setup/update flows — plugin
connectors resolve an installed runtime on `PATH` or fail fast with setup
guidance rather than self-provisioning on hooks or first use (per
`docs/COMPATIBILITY.md`). Keep distribution names, CLI commands, and Gateway
route IDs stable across the move, and prove clean install, binstub repair,
update, and rollback on Windows and Linux without a sibling checkout before
removing legacy plugin source.

**Decouple the durable public install surface from internal layout.** A
standalone service's actual content directory is free to move as the repo
reorganizes (e.g. the migration this pattern itself motivates) only if
nothing external depends on its exact path. Two candidate mechanisms achieve
that decoupling; the follow-up migration effort (tracked below) picks one
rather than this pattern mandating it up front:

- **A dedicated top-level `install/` proxy directory.** Each service gets a
  thin, stable entry point (e.g. `install/dispatch/bootstrap.ps1`) that does
  nothing but resolve and exec the real
  `services/<topic>/bootstrap.{sh,ps1}`. The published URL
  (`raw.githubusercontent.com/.../install/dispatch/bootstrap.ps1`) never
  changes even if `services/<topic>/` itself is later renamed or
  restructured, because the proxy is the only thing a human or another
  plugin's installer ever hardcodes.
- **A unified dispatcher command** (e.g. `copilot-extensions install
  <name>`), potentially hosted by `worktree-manager` — already the one
  durable, self-updating, out-of-plugin app this repo ships (see the
  [installer vision](../../visions/installer/README.md)) — that resolves
  `<name>` to its current service location and execs its bootstrap script.
  This folds service discovery into the one app users already reach for
  turnkey setup, at the cost of depending on that app being installed first
  (a tradeoff the dedicated-`install/`-directory option avoids).

Either mechanism satisfies the same invariant: **the published, durable
install command never encodes a path a future reorganization would need to
keep stable.**

## Status

**Migrated (2026-10-12).** `agent-dispatch-service/` and `agent-index-service/`
now live at `services/dispatch/` and `services/index/` respectively --
distribution names, console-script entry points, and Python package/module
names are unchanged (only the top-level directory moved); every path
reference across CI workflows, `tools/standalone_consumers.py`,
Dockerfiles, docs, and the hardcoded upstream-installer URL
`plugins/agent-dispatch/scripts/install.{ps1,sh}` added was updated in the
same change. `worktree-manager/` and `fleet-manager/` predate even the
`agent-*-service` convention this pattern retires and remain a distinct,
unscoped case this pattern does not decide.

**Public-install-surface indirection implemented (2026-10-13).** Picked the
dedicated top-level `install/` proxy directory over a unified
`copilot-extensions install <name>` dispatcher, since it needs no other app
installed first. `install/dispatch/bootstrap.{ps1,sh}` is now the one
durable public URL (`.../main/install/dispatch/bootstrap.{ps1,sh}`);
it does nothing but resolve and exec whatever `services/dispatch/bootstrap.{ps1,sh}`
currently is (local sibling copy when run from a checkout, else fetched over
the network), so only that one proxy file's hardcoded real-path needs
updating on a future move -- no external caller's URL changes.
`plugins/agent-dispatch/scripts/install.{ps1,sh}`'s self-provisioning
binstub was repointed at the new proxy URL accordingly. A future standalone
service gets the same pattern: `install/<topic>/bootstrap.{ps1,sh}` proxying
to `services/<topic>/bootstrap.{ps1,sh}`.

## Rationale

A single top-level `services/` root makes "is this a plugin or a standalone
package" discoverable from the directory listing alone, without parsing a
name for a stutter or a suffix. Decoupling the public install surface from
internal layout means a future repo reorganization is a purely internal
refactor — exactly the property the harness's other installer-engine work
(vendor pointers, versioned runtimes) already optimizes for, applied one
level up at the directory-layout boundary instead of the file-content
boundary.

## See Also

- Intent: [`visions/installer/`](../../visions/installer/README.md)
  (`out-of-plugin-delivery`, the one-line bootstrap, self-update)
- Registry: [`tools/standalone_consumers.py`](../../tools/standalone_consumers.py)
- Related efforts:
  [`agent-dispatch-standalone-container`](../../efforts/active/agent-dispatch-standalone-container/README.md),
  [`agent-index-standalone-service`](../../efforts/active/agent-index-standalone-service/README.md)
