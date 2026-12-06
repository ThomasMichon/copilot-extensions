# Copilot Extensions -- Development Guide

Source of truth for the copilot-extensions Copilot CLI plugins. The **canonical
plugin roster** lives in `.github/plugin/marketplace.json` (mirrored, with
descriptions, in `README.md` and `docs/architecture.md`). All ship from this
repo via the Copilot CLI marketplace.

This is a source repository, not an agent-hosting harness. Its repository-owned
`expose_agent: false` preserves source worktrees, editing, tests and PRs under an
external eligible harness while refusing managed authoring sessions and project
adoption. Externally hosted Copilot Code Review is unchanged. The setting lives
in the existing `.agent-worktrees/config.yaml`; see
`plugins/agent-worktrees/docs/repository-agent-policy.md` for enforcement and
state-preserving reconciliation.

Contributor and review entrypoints are also available as thin repository skills
under `.github/skills/`. If a plugin-qualified skill below is unavailable, use
the same unqualified repository skill. Read its linked canonical in-plugin
`SKILL.md` in full, using that canonical directory for scripts and references.
These adapters do not install plugins, enable hooks, or change the source-only
agent-hosting policy.

> **This file is the map, not the manual.** It orients you and links out to the
> homes that hold the substance -- read the waypoint you need instead of crawling
> the tree, which is how a large repo stays navigable. It deliberately uses
> **backtick faux-links** (`` `docs/architecture.md` ``) rather than
> `[text](path)` links: Copilot auto-loads real Markdown links from an always-on
> `AGENTS.md` into *every* session, so faux-links keep this a lean map read on
> demand (see the `customizing-copilot:authoring-skills` skill). Don't "fix" them into clickable
> links.

---

## Finding your way around -- start here

| To... | Go to |
|-------|-------|
| Follow the **adopter reading path** | `docs/README.md` → installation/capabilities/adoption; exact mechanics stay plugin-owned |
| Know **which plugins exist** (+ versions) | `.github/plugin/marketplace.json` (source of truth), rendered in `README.md` and `docs/architecture.md` |
| Understand **how the suite works today** (as-is) | `docs/architecture.md` |
| Maintain **adopter documentation and its reading flow** | `docs/documentation-architecture.md` + `visions/documentation/README.md`; documentation-impact review in `CONTRIBUTING.md` |
| See **how we build plugins here** (reusable design) | `docs/patterns/README.md` |
| Add an **`agent-*` runtime plugin** with commands/services | `docs/patterns/runtime-agent-plugin.md` |
| Change a **CLI or service contract** across independently updated runtimes | `docs/patterns/service-contract-evolution.md` + `CONTRIBUTING.md` (*Contract impact*) |
| See **what a subject should ultimately be** (intent) | `visions/README.md` |
| Plan or resume a **stretch of work** | `efforts/README.md` + the **`efforts:planning-efforts`** skill |
| **Make a change and land it correctly** | the **`copilot-extensions-maintainer:contributing-to-copilot-extensions`** skill (+ *Contribution Rules* below) |
| **Test** a plugin | `TESTING.md` |
| Decide **where config lives** (repo vs machine) | `docs/configuration.md` |
| Turn a repo into an **agent harness** | `docs/harness-runbook.md` + the **`customizing-copilot:building-harnesses`** skill |
| Author a **skill / sub-agent / harness plugin** | the **`authoring-skills`** / **`defining-subagents`** / **`authoring-harness-plugins`** skills |
| **Diagnose** a broken plugin or deploy | the **`copilot-extensions-harness:diagnosing-copilot-extensions`** skill |
| The **deploy / install contract** | `docs/install-contract.md` |
| **Declare or install external dependencies** | Seven-day minimum age; `docs/install-contract.md` (*External dependency seasoning*) and `tools/check-dependency-age.py` |
| **Add or edit a GitHub Actions workflow** | `docs/patterns/github-actions-workflows.md` and `tools/check-workflow-hygiene.py` |

---

## Repository Structure

```
copilot-extensions/
  plugins/<plugin>/            # one dir per plugin — marketplace.json is the roster (see below)
    plugin.json                # manifest (name, version, skills path)
    pyproject.toml             # runtime plugins only: Python package + version
    src/<pkg>/                 # runtime plugins only: Python source
    scripts/                   # runtime plugins only: installers (init.ps1/sh, install.ps1/sh)
    payload-invocation.json    # runtime command declarations
    bin/                       # generated shims (or payload-invocation outputDir)
    skills/                    # plugin-provided skills
    tests/                     # runtime plugins with a suite
    hooks.json | extensions/   # optional: session-start hook / session extension
    docs/                      # plugin docs
  libs/<lib>/                  # shared libs vendored into consuming venvs (ssh-manager, credential-relay, config-migrate, endpoint-rendezvous, versioned-runtime, zdd)
  docs/                        # repo architecture (architecture.md), pipelines.md (CI/CD & versioning), patterns/, plans/
  visions/                     # standing north-star visions (should-be)
  .github/plugin/marketplace.json   # marketplace catalog — the SINGLE SOURCE OF TRUTH for the plugin roster + versions
  CONTRIBUTING.md              # contributor PR flow, code style, commit messages
```

> **The roster is deliberately not enumerated here.** The canonical plugin list
> (and every version) lives in `.github/plugin/marketplace.json`, rendered
> for humans in `docs/architecture.md` and the `README.md` table. Read those for
> *which* plugins exist; this tree shows only the *shape* of a plugin dir.

---

## Plugins and Lifecycles

The suite spans many plugins. The **canonical plugin list, the runtime-vs-
payload split, and the per-plugin lifecycle tables** live in
`docs/architecture.md` (and the `README.md` plugin table) — derived from
`.github/plugin/marketplace.json`, which is the single source of truth.
**Don't re-enumerate the plugin roster here** — that duplicate is exactly what
drifts. Runtime plugins carry generated payload-local agent commands and emit
their exact `argv` through attributable session command glossaries.
`~/.local/bin/agent-*` remains a legacy management compatibility surface during
the installation-cell migration; machine-global command ownership converges on
attributable project binstubs.

> agent-bridge discovers the `codespace:` / `container:` / `dispatch:`
> namespaces and `agent-logger` cold-store providers **on demand** by walking
> active plugin roots (`references/bridge-provider.json`,
> `references/cold-store-provider.json`) behind a TTL + mtime-fingerprint cache
> (with `~/.agent-bridge/providers.d/` retained as a compatibility surface for
> operator-authored or standalone manifests—no `sessionStart` drop-in hook).
> The daemon drives each provider's command **over a process boundary** (it
> does **not** import the `agent_codespaces` / `agent_containers` packages into
> its venv) and does **not** own their runtimes. (The credential relay itself
> is host-side, run in-process by the bridge from the vendored
> `credential-relay` lib.) agent-mcp is standalone: it has no bridge resolver
> and is invoked directly from an agent's `mcp-servers` config.

---

## Visions — the standing north star

This repo carries **visions** under `visions/README.md`: the durable
*what-should-be* for its plugins, services, and shared systems. A vision is
**pure should-be**, **intent-level** (not a spec), and **revised in place** (Git
is the history) — it never lists gaps or status.

The construct chain: a **vision** states the target; **efforts are carved from
its delta vs. reality** (diff the vision against the reality docs/code, file the
misalignments as **GitHub issues** that cite the vision item, group them into an
effort); a **doc** records what actually *is*; an **issue** tracks a discrete
to-do.

- **Route standing intent to a vision.** When you capture the north star for a
  system/service/tool — what it should ultimately be — put it in `visions/…`,
  not in an architecture doc's "goals" prose. Keep "what is" (docs) separate
  from "what should be" (visions).
- **Visions are a source of new work.** The vision→reality delta is a backlog
  generator: diffing a vision is a first-class way to find issues and efforts.
- **Don't edit a vision to record progress.** It changes only when the *intent*
  changes; delta-closure state lives in the issues/efforts.

See `visions/README.md` for the local conventions (organization, issue/effort
linkage), the `visions:envisioning` skill for standing intent, and the
`efforts:planning-efforts` skill for the campaigns carved from it.

### Efforts — active campaigns and coordination

Stretches of planned work live under `efforts/active/<slug>/`, governed by the
`efforts:planning-efforts` skill and the local addendum in `efforts/README.md`.
Start or resume a substantial implementation campaign there rather than creating
a standalone plan document. GitHub issues remain the discrete tracking and
coordination tokens; the effort connects those issues to phased implementation,
participants, validation, and an append-only journal.

### Architecture patterns — how we build it

Between the vision (*what should be*) and the code (*what is*) sits the
**patterns** layer: `docs/patterns/README.md` — the prescriptive, reusable design
conventions for building plugins and plugin services here (plugin shapes,
numbered **design principles**, binding **design invariants**, and focused
pattern docs: endpoint discovery, service supervision, à-la-carte independence,
cross-platform parity). `docs/patterns/` is the **map**; `docs/install-contract.md`
is the established deploy-contract pattern it links.

**Reconcile an architectural change to both layers.** Before adding or altering
architecture/behavior: reconcile to the relevant **vision** (close / extend /
below-altitude) *and* check it against the **patterns** and their invariants. A
below-altitude change (lint, typo, dependency bump) needs neither; a design change
owes both. Guide, not gate.

Installer/update bug fixes, plans and implementation work must cite
[authoritative runtime replacement](visions/installer/README.md#authoritative-runtime-replacement)
and evaluate completion against it: incoming readiness plus all current
selections, no incumbent-recovery/provenance/stale-fence veto, auto-update-only
inhibition, preserved user state and independent central-only retirement.
Record current implementation gaps honestly; existing refusal tests or effort
custody language do not supersede that goal. The
[install contract](docs/install-contract.md#authoritative-replacement-and-completion)
and architecture distinguish target from adoption.

Before opening any PR, complete the documentation-impact review in
`CONTRIBUTING.md` against the final diff, regardless of change classification.
Repeat it after material scope or implementation changes. This requirement also
applies to below-altitude work.

The layered model: **vision** (`visions/`, should-be) → **patterns**
(`docs/patterns/`, how-we-build) → **architecture** (`docs/architecture.md`,
as-is) → **contribution** (this file + the harness skills, how-to-land).

---

## Contribution Rules

> **The full landing procedure is the `contributing-to-copilot-extensions`
> skill** — repo layout, the worktree contribution flow, the mandatory version
> bump, the test + install-contract gates, deploy-after-merge, and the
> source-of-truth rules. This section is the always-on summary; that skill is the
> step-by-step, and `diagnosing-copilot-extensions` covers a broken plugin or
> deploy.

### Coding-Agent / Reviewer Alignment

Both roles work from the **same rubric**, not adversarial, independently-derived
standards — read [`REVIEW.md`](REVIEW.md) and self-check your own diff against
it *before* opening a PR, rather than treating the first review round as your
first exposure to what it checks for. When a finding does arrive, fix the bug
*class* it names everywhere that class recurs in your diff, not only the one
flagged instance — a per-instance fix just spends the next round rediscovering
a sibling.

Both roles also share one **stopping rule for Copilot's own verdict** —
spelled out in full in `CONTRIBUTING.md` § "Waiting for a verdict": `Approve`,
or a `Comment` verdict with zero Medium/High-severity findings open, satisfies
that gate (on a Contributor PR, only under the bounded verdict-shape exception
documented there — a first-round clean `Comment` still needs another attempt). A still-open
Low-severity finding at that point is either genuinely valuable to fix, or
already considered and dismissed — spinning a further review round solely to
make the comment thread read zero is chasing a bar that neither this repo's
contribution flow nor the reviewer's own directives require. Required status
checks are a separate merge gate, independent of this verdict condition.
**Satisfying Copilot's verdict is never merge authorization by itself** — a
Contributor PR still needs a separate Maintainer-approval review before
merging (see "Review" in `CONTRIBUTING.md`); an authorized Maintainer's
review-rule exception skips only that additional vote. If you are driving a PR
toward merge and
unsure whether you've reached the applicable point, re-read that section
before assuming a further round is needed.

A shared rubric is not the same as shared context, though, and the two roles
are asymmetric there: you carry whatever subject-matter context you built up
authoring the change; Copilot's review approaches every PR fresh, with no
access to the conversation that produced it. See `CONTRIBUTING.md` § "Give
the reviewer your context, not just your diff" — state a deliberate design
choice's rationale in the PR description rather than leaving the reviewer to
guess whether an unexplained one was considered or missed. This transfers
context; it does not (and should not) soften the scrutiny applied to it —
REVIEW.md explicitly directs the reviewer to keep applying full independent
judgment regardless of a stated rationale, especially for vision-conformance
and security.

### Test Portfolio

Required pull-request CI must remain a fast, change-scoped contract gate; do not
grow it into the exhaustive portfolio. New subprocess-heavy matrices need a
focused smoke lane, path gating, and an explicit scheduled/manual full lane.
Preserve real process boundaries for concurrency tests. Before adding or editing
any `.github/workflows/*.yml`, apply `docs/patterns/github-actions-workflows.md`
and run `tools/check-workflow-hygiene.py`. `TESTING.md` owns the detailed
portfolio invariants and execution mechanics.

### CLI and Service Contract Evolution

CLI syntax is a service contract: keep unknown-argument rejection strict, but
never assume independently deployed callers and providers upgrade together.
Apply `docs/patterns/service-contract-evolution.md` when changing a boundary:
declare support separately from package versions against the actual runtime,
expand providers before migrating callers, and retire old forms only after
the upgrade/rollback window. Prefer existing-operation config enforcement over
unnecessary prerequisite commands. `CONTRIBUTING.md` owns the required
**Contract impact** assessment; `REVIEW.md` applies the same rule.

### Windows Background Process Launches

Background work must remain invisible when launched from a consoleless parent.
Use the launch-kind matrix in
`docs/patterns/windows-background-process-launch.md`; never rely on the user's
default-terminal setting or combine `CREATE_NEW_CONSOLE` with `SW_HIDE`.
Required CI runs `tools/check-headless-launch.py`. Launch-path regressions use
automated native execution, launch-mechanism and cleanup controls, including two
cycles for periodic work. Desktop observation is opportunistic on an already
active console or RDP session; record unavailable/inconclusive coverage rather
than requiring operator attendance or treating its absence as a publication,
CI or enrollment gate. See the pattern for evidence boundaries.

### Branch and Publication

This repo is **PR-required** and uses the `pr-self-merge` profile. Work in an
isolated worktree, publish with `copilot-extensions create-pr`, then follow
the verdict loop in `CONTRIBUTING.md` before merging with
`copilot-extensions pr-merge <PR> --now` and finalizing. Direct pushes to
`dev` are blocked by tooling and repository policy; `main` accepts no direct
pushes from anyone (including the CI promotion pipeline itself) -- it only
ever lands through that pipeline's own generated PR, or explicit admin
escalation -- see `docs/pipelines.md` for the full gating and promotion
mechanics.

**Wait for a passing review before merging -- contributor and Maintainer PRs
alike.** `Approve` is valid for either author type. On an owner-authored PR,
a clean `Comment` with zero Medium/High findings open is also a passing
Copilot verdict; do not infer that an owner approval is impossible or chase
another review after a passing result. A Contributor's separate
Maintainer-acceptance gate still applies. Outstanding reviewer change requests
and required CI remain independent merge gates.

`CONTRIBUTING.md` § "Waiting for a verdict" owns the full review loop,
re-request timing and bounded Contributor exception; do not substitute an
older copied loop. The managed provider attempts a normal head-pinned merge
first and verifies required checks before an authorized fallback. That does
not assess whether Copilot's findings were addressed: follow the documented
review policy rather than assuming `review_blocking: false` makes an
unreviewed PR ready.

**Never post an `@copilot review` (or any `@copilot` mention) comment to
request a fresh pass.** GitHub's automatic review already fires on every push
with no mention needed. An explicit `@copilot` mention instead risks routing
to the autonomous **Copilot coding agent**, which can push its OWN commit
directly onto your PR branch (observed: a `copilot-swe-agent[bot]`-authored
commit landing mid-session, requiring inspection before trusting it and
creating a real force-push race against the driving agent's own commits). If
a fresh review genuinely helps after a substantive fix, just push the update
(`push-changes`) and let the automatic review re-fire -- never `@`-mention the
bot to ask for one.

### Coordinating Across Control Repos

Supporting tooling/harness source stays frozen during another product's task. A tool
failure does not assign a contribution or authorize an upstream issue/PR.
Report the error and offer a report; local canonical repair has separate
authority. An explicit source assignment can follow `CONTRIBUTING.md` and the
native skill adapters without enabling `copilot-extensions-maintainer`.
Plugin availability and Maintainer access do not expand that assignment.
Products may span repositories, including implementation libraries; required
source changes and fork/PR delivery there do not need another generic prompt.

This repo is public and may be driven from **multiple downstream/control repos**
at once. Two rules keep them from colliding and keep private context off the
public face:

- **Claim work with a GitHub issue** before starting a stretch -- search open
  issues first, then take or comment on one. It's the shared token other drivers
  and outside contributors can see. Run those operations through
  `agent-worktrees repos gh ThomasMichon/copilot-extensions -- ...`; verify the
  scoped login and never switch the global active `gh` account. If no authorized
  public identity is available, continue locally under the downstream issue's
  claim plus its deduplicated dispatch task, keep all downstream context private,
  and repeat the public search before publication. The full fallback is in the
  contribution skill.
- **Keep every public artifact generic.** Commits, issues, and docs are
  world-readable -- write them self-contained, with no downstream-private names,
  systems, or context. The proprietary "why" stays in the driver's own private
  planning, which links to the public issue.
- **PR metadata is public too, including hidden HTML comments.** This repo's
  `pr.source_attribution` must stay in `codename` mode (the default; only the
  worktree's assigned codename, decodes to nothing on its own) or `false`
  (fully anonymous); never publish raw machine, worktree, or session
  identifiers in a PR title, body, commit message, label, or generated marker.
  The standard `Copilot-Session` commit trailer is the narrow provenance
  exception documented in `CONTRIBUTING.md`; preserve it when supplied.
  Closed-circuit repos may opt in to full raw source attribution
  (`pr.source_attribution: true`) in their own config.

Independent PRs may merge to `dev` concurrently once each passes its own review,
CI and mergeability gates; no shared merge slot or coordinator permission is
required. Keep branches current, preserve changefiles and reconcile actual
content conflicts or dependencies when another change touches the same plugin.

<!-- visions:cross-repo-sequencing:start -->
When a vision revision in this review-gated repository also drives a directly
published change in a related repository with no PR review, land the
vision-update PR first. Only completion markers follow the related-repository
implementation; all intent belongs in the earlier reviewed PR.
<!-- visions:cross-repo-sequencing:end -->

### Changefile Required For Every Plugin Change

**PRs target `dev`, not `main`** (dev-branch-release-pipeline effort,
ThomasMichon/copilot-extensions#3336). `main` is regenerated by a CI
promotion pipeline (`.github/workflows/validate-and-promote.yml`); it is
not a place any PR lands directly, and branch protection enforces that.

**Every PR that changes a plugin must include a changefile** for each plugin
changed — never a hand-picked version number. The marketplace detects
updates by comparing versions; skip the changefile and the promotion
pipeline has nothing to bump, so machines report "already at latest" and
silently ignore the change.

```bash
tools/run-python tools/changefile.py add --plugin <name> --type patch --comment "<summary>"
# one PR touching two plugins with one shared reason:
tools/run-python tools/changefile.py add \
  --plugin agent-worktrees --type patch \
  --plugin agent-bridge --type dev \
  --comment "Shared fix for Y"
tools/run-python tools/changefile.py list   # see what's pending
```

Default bump: **`patch`** (or `dev` for an iterative fixup within an
already-in-flight patch). Do not request `minor`/`major` unless the
maintainer explicitly says so. Never hand-edit `plugin.json` /
`pyproject.toml` / `marketplace.json` version fields yourself — the CI
promotion pipeline's `tools/accumulate_bumps.py` consumes every pending
changefile and writes the real version numbers when it promotes `dev` to
`main`. See `docs/pipelines.md` § Release & Versioning for the full scheme,
and § Promotion: dev → main for the wait between merging to `dev` and a
promotion actually shipping to `main`, and how to preview past it. (The
`tools/check-docs-consistency.py` guard keeps the plugin lists/counts in
the docs honest; run it before publishing doc changes.)

### Test Before PR Publication

Required PR/promotion testing is unit-only with coverage; see `TESTING.md` and
the reviewed `efforts/active/dev-branch-release-pipeline/promotion-burndown.md`.
The on-demand integration recipes below are periodic-container development
tools, not an additional required-PR or promotion gate. Do not restore actual
Git, multi-process, native or installer suites as a smoke fallback.

> **Full testing guide: `TESTING.md`** — the runner reference, the
> lint/contract gates, and the **opt-in end-to-end smoke tests** (real-infra,
> caller-supplied targets, skipped by default).

Run a plugin's suite **on demand** with the turn-key runner (builds/reuses a
cached, source-bound dev venv per plugin in external scratch; uses `uv`, so
vendored `[tool.uv.sources]` path deps resolve):

```bash
tools/run-tests agent-worktrees        # one plugin, full suite
tools/run-tests --changed              # plugins changed vs origin/main
tools/run-tests --all                  # every plugin with a suite
tools/run-tests agent-worktrees --guards  # just the fast guards
tools/run-tests agent-worktrees -k picker  # filter
```

Legacy structural/contract checks are marked `@pytest.mark.guard` (marketplace +
picker integrity: overlay-registry, palette, shipped-manifest contract, key
canonicalization, F3 binding invariants). That marker is not unit eligibility:
required PR testing uses the positively admitted packet, not a whole marked
suite. Retain real integration assertions in their periodic container lane.

**Use the devcontainer-isolated runner for periodic integration when
available (Linux, Docker + the devcontainers CLI present)** — not just after
a bug fix; any agent that genuinely has Docker + the devcontainers CLI
should default to it over the bare runner:

```bash
git add <new/changed files>                          # see prerequisite below
tools/run-python tools/run_tests_in_devcontainer.py <plugin>   # same suite, inside a hardened, ephemeral, network-disconnected container
```

**Prerequisite: `git add` any newly created source/test files first.** The
wrapper snapshots only git-tracked (i.e. `git ls-files --cached`) paths by
default — an untracked regression test you just wrote is silently omitted,
so the run can pass without ever exercising it. Staging (`git add`) is
enough; you don't need to commit. `--include-untracked` additionally
sweeps in untracked-but-not-gitignored files, but stays an explicit opt-in
rather than a default — it can scoop up an untracked secret-like file that
isn't gitignored.

It runs the exact suite above inside a hardened, network-disconnected,
ephemeral container — a real OS-level boundary on top of the turn-key
runner's own process-level containment, so a change that *looks* contained
but still reaches outside its redirected roots (an absolute-path write, a raw
socket) can't leave evidence on, or depend on state from, this host. Fall
back to the bare runner above when Docker/the devcontainers CLI isn't
available. See `TESTING.md` § *Optional devcontainer-based isolation* for
the full mechanics.

**A container marker alone is not sufficient reason to skip the wrapper.**
Being inside *some* container (an `agent-containers` dispatched worker, a
generic CI job container, etc. — detectable via `/.dockerenv`,
`/run/.containerenv`, or a `docker`/`kubepods`/`containerd`/`lxc`/`libpod`
tag in `/proc/1/cgroup`, the same markers `agent-dispatch`'s own
`netinfo._in_container()` uses) does **not** prove that container supplies
the wrapper's own test-execution boundary — a generic dev/CI container may
still bind-mount the live host checkout, expose a Docker socket or live
credentials, or allow unrestricted outbound network, all weaker than the
hardened, network-disconnected boundary `.devcontainer/test-isolation/
devcontainer.json` actually provides. Only fall back to the bare runner's
process-level containment when either: nested Docker-in-Docker genuinely
isn't available there (the common case — most dispatched/CI containers
don't expose a working Docker daemon/socket to begin with, so the wrapper
simply can't run), or the outer container's own isolation has been
independently verified equivalent (hardened, no Docker-socket/credential/
live-checkout exposure, network-restricted) to that same bar. Otherwise,
still prefer the wrapper — don't skip it just because you happen to be in
a container.

**Per-plugin coverage** — what each plugin's suite exercises — lives in
`TESTING.md` § *Per-plugin coverage*, not here (that enumeration drifts as
plugins are added). The largest is **agent-worktrees**: a ~1400-test suite
covering worktree lifecycle, the status/tracking model, PR flow, and the Textual
**Picker** (with a real-framework `pilot.press` keyboard harness).

### Deploy After Merge

A merge is not authorization to update a shared host. Wait for promotion to
`main` and the target's explicit rollout authorization, then follow the unified
repository update flow owned by
`copilot-extensions-maintainer:contributing-to-copilot-extensions`. Do not turn
test validation into a host update, per-plugin reinstall or daemon restart.

### Local Testing (Before PR Publication)

Use the contained test runner above, not an installer against the operator's
runtime. Installer, native-terminal and daemon tests must use fixture-owned
state **and** verified private IPC targets. Redirecting `HOME`, `USERPROFILE`,
or a data directory does not isolate a shared mux, service or container engine.
Process containment owns children; it does not authorize commands against
pre-existing resources.

Never use server-wide mux shutdown, name/image/pattern-based process kills,
shared service/WSL shutdown or bulk container pruning as test cleanup. Use
owned process handles or identity-checked, explicitly scoped fixture targets.
Real mux fixtures must use the runner's private namespace helper and preserve
pre-existing process identities. Host-state/explicit-tier flags do not waive
these requirements. Mock destructive commands to test their construction;
use a disposable OS boundary when actual effects cannot be proven private.
Do not rerun an unsafe command to prove an incident's cause.

`TESTING.md`'s **Shared-host command safety** section owns the guard coverage,
limitations and safe validation flow. A host runtime update is a separate,
explicitly authorized rollout, never implicit test preparation.

---

## Code Standards

- **Running Python: use the wrappers, never a system interpreter.** The root
  `.python-version` (`3.11`) is the single development pin. Run repository
  scripts with `tools/run-python <script> [args]` and tests with
  `tools/run-tests <plugin> [args]` (same form in PowerShell, cmd and sh).
  The wrappers launch uv-managed CPython of the pinned version through
  `uv run --no-project --managed-python`, download it on first use, and fail
  with exit code 1 when `uv` is not on `PATH`. Do not call `python`,
  `python3` or `py -3`, and do not choose a Python version yourself. Add
  extra packages with a leading `--with <pkg>`, for example
  `tools/run-python --with pytest -m pytest -q <path>`.
- **Pre-uv tier.** Code that runs before uv exists or on hosts the repository
  does not control (remote `python3` probes over SSH, `docker exec`,
  CodeSpaces' Python 3.9) must stay Python 3.9 compatible. Entry scripts that
  run before setup stay POSIX sh or Windows PowerShell 5.1 compatible and
  install or verify uv before any Python launch. List such Python files in
  `tools/pre-uv-tier.txt`; CI compiles exactly those files with Python 3.9
  (`tools/check-pre-uv-tier`). Do not apply that floor to other code.
- **Package floors.** Package `requires-python` metadata keeps its declared
  floor (`>=3.11` for every package, matching the `.python-version` pin); follow the
  declared MyPy admission level. For Python changes, `tools/run-python tools/typecheck.py --enforced` pre-validates admitted scopes; see `docs/python-typechecking.md` for explicit preparation, per-project checking and visible pending scope. The migration does not yet qualify all Python or activate required CI.
- **uv** for all dependency operations -- never bare `pip`
- Docstrings for public functions
- Commit messages: imperative mood, descriptive
  ("Fix Unicode crash on cp1252 consoles")
- Include `Co-authored-by` trailer for Copilot-assisted commits

---

## What NOT to Do

- **Do not copy source files into the runtime directory**
  (`~/.agent-worktrees/lib/`, `~/.agent-bridge/venv/`). This bypasses
  version tracking, the installer pipeline, and leaves other machines
  on the old version. Always commit, add a changefile, publish through a
  PR targeting `dev`, merge, then wait for promotion.
- **Do not publish a plugin change without a changefile.** With no changefile,
  the promotion pipeline has nothing to bump and machines will silently
  ignore the update.
- **Do not edit installed plugin copies** under
  `~/.copilot/installed-plugins/`. The marketplace overwrites them on
  update. Fix the source here instead.
- **Do not mix up deployment paths.** agent-worktrees deploys via the
  marketplace + its own installer. agent-bridge deploys via its own
  installer (or a project service framework that wraps it). They are
  different pipelines.
- **Do not open a cutover/drain/promotion/process-repair PR without
  self-checking it first.** `docs/patterns/graceful-daemon-cutover.md`'s
  "Common review findings" section lists the small, recurring set of
  concurrency-ordering, PID-identity-safety, and cross-platform gaps that
  cost this repo's own graceful-cutover rollout 6-14 review rounds per PR —
  check your diff against it before opening the PR, not after the first
  review round names them.

---

## Key Files

Global entry points. **Per-plugin files follow the shape shown, for any plugin
`<p>` in the marketplace roster** — that roster is the source of truth, so this
table is deliberately not enumerated per plugin (the enumeration is exactly what
drifted as the suite grew):

| What | Where |
|------|-------|
| Marketplace catalog (roster + versions) | `.github/plugin/marketplace.json` |
| Repo architecture overview | `docs/architecture.md` |
| Design patterns / invariants | `docs/patterns/README.md` |
| Visions (intent) | `visions/README.md` |
| Per-plugin manifest | `plugins/<p>/plugin.json` |
| Per-plugin Python source (runtime plugins) | `plugins/<p>/src/<pkg>/` |
| Per-plugin tests | `plugins/<p>/tests/` |
| Per-plugin skills | `plugins/<p>/skills/` |
| Per-plugin installers | `plugins/<p>/scripts/` (`init.*` and/or `install.*`; payload-only plugins may have none) |
| Session-start hooks | `plugins/<p>/hooks.json` (e.g. `agent-worktrees`); rules in `docs/patterns/hook-architecture.md` |
| Shared libs (vendored into venvs) | `libs/<lib>/` |
