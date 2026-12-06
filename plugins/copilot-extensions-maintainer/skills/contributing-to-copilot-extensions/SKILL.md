---
name: contributing-to-copilot-extensions
description: >
  How to make a change to a copilot-extensions plugin and land it correctly --
  repo layout, the PR-required worktree flow, required changefiles,
  the test + install-contract gates, separate rollout authority,
  and the source-of-truth rules. Also covers the design-guidance layers a
  change reconciles to: the repo's visions (intent) and architecture patterns
  (how we build). Use when editing, fixing, or extending any plugin in the
  copilot-extensions suite (agent-worktrees, agent-bridge, agent-mcp,
  agent-logger, agent-dispatch, context-handoff, efforts, visions, harness-*).
  Trigger phrases include:
  - 'change a copilot-extensions plugin'
  - 'fix agent-worktrees'
  - 'edit a plugin'
  - 'plugin architecture pattern'
  - 'reconcile to the vision'
  - 'fix the installer'
  - 'bump the plugin version'
  - 'push a plugin update'
  - 'contribute to copilot-extensions'
---

# Contributing to copilot-extensions

Use this procedure for an operator-assigned contribution to this repository,
not an incidental dependency failure during another product's task. Maintainer
access and plugin activation do not assign work. An explicit source-change
request includes normal testing, rebasing and required fork/PR delivery without
repeated generic approval. An out-of-scope prerequisite still needs separate
authority. This source procedure is usable without activating this plugin.

For an explicitly adopted infrastructure-maintainer source-repair charter whose
assigned responsibility is this suite, read
[the maintainer repair extension](references/infrastructure-repair.md) before
handling an installation failure. Generic maintenance remains approved-strategy
repair plus blocker reporting; this extension is not activated by package enablement.

The authoritative, versioned rules live in the repo's own **`CONTRIBUTING.md`**,
**`docs/pipelines.md`**, **`AGENTS.md`**, **`TESTING.md`**,
**`docs/install-contract.md`**, and
**`docs/architecture.md`** — read and respect them for the current detail (they
are the repo's own root docs, not carried by this plugin). This skill is the
operator's map: what to touch, in what order, and the gotchas that bite.

Before proposing a capability, read the portable
[`contribution-ground-rules.md`](../../references/contribution-ground-rules.md).
`copilot-extensions` accepts organization-neutral, general-purpose work; it
rejects personal needs and organization-specific policy/process.

**Two guidance layers a change reconciles to** (design work, not just the
mechanical flow):

- **Visions** ([`visions/`](../../../../visions/README.md)) — the *intent*, the standing
  what-should-be. Before an architectural/behavioral change, reconcile it (the
  three kinds): it **closes** a stated vision item (cite it), **extends** the
  vision (revise the vision first), or is **below-altitude** (say so, proceed).
  Never silently contradict or bypass a vision. This binds **every** contributor —
  including an agent driving from a downstream control repo.
- **Patterns** ([`docs/patterns/`](../../../../docs/patterns/README.md)) — *how we build it
  here*: plugin shapes, design principles, binding invariants, and focused pattern
  docs (endpoint discovery, service supervision, à-la-carte independence,
  cross-platform parity). Honor them; extend the library when you establish a new
  reusable convention.

Resolve the local checkout before anything else — its path varies by machine.
Do not hardcode it.

## Repo layout

```
copilot-extensions/
  plugins/<plugin>/           # one dir per plugin
    plugin.json               # manifest (name, version, skills path)
    pyproject.toml            # runtime plugins only (Python package + version)
    src/<pkg>/                # runtime plugins only
    scripts/                  # installers (init.* / install.*) for runtime plugins
    skills/                   # plugin-provided skills
    tests/                    # runtime plugins with a suite
    docs/                     # plugin docs
  libs/<lib>/                 # shared libs vendored into consuming venvs (ssh-manager, credential-relay, zdd)
  .github/plugin/marketplace.json   # the catalog — versions live here too
  tools/                      # repo-level guards (check-install-contract.py, reset.*)
```

**Payload vs runtime.** A *payload-only* plugin ships skills/hooks/extensions
(no venv) — enabling it is the whole install. A *runtime* plugin also ships a
venv + `~/.local/bin` binstub (and sometimes a service), deployed by its own <!-- marketplace-isolation: allow doc-example -->
installer. Know which kind you are changing.

## The flow

0. **Reconcile (architectural/behavioral changes).** Before building, reconcile
   the change to the repo's **visions** (close / extend / below-altitude — see
   above) and check it against the **patterns** (`docs/patterns/`) and their
   binding **invariants**. A below-altitude fix (lint, typo, dependency bump)
   skips this with a word; a design change owes the reconcile. This is a guide,
   not a gate.
1. **Isolate.** This is a worktree-class, **PR-required** repo — never edit the
   anchor checkout and never push directly to `dev` **or** `main`. Create a
   worktree with `copilot-extensions create`, edit and commit there, then land
   through the repo's `pr-self-merge` flow. **`dev` is the contribution
   branch** — every worktree forks from it and every PR targets it (the
   in-repo `default_branch` config). `main` remains the repo's formal GitHub
   default and release branch: `dev` is periodically promoted to `main`
   through the release pipeline, never by an individual contributor's PR. The
   **only** sanctioned exception to landing on `dev` is a direct `main` change
   to unstick a broken release pipeline itself — a deliberate, explicitly
   named operator action, never a routine contribution. The pre-commit hook
   guard blocks direct in-worktree commits to **both** `main` and `dev`
   (`protected_branches` in the in-repo config), so this is enforced the same
   way for every agent regardless of which branch it assumes is "the" default.
2. **Edit in the repo, never the deployed copy.** The repo is the source of
   truth. Do **not** edit `~/.copilot/installed-plugins/...` (overwritten on
   update) or a runtime dir (`~/.agent-*/lib`, service venvs).
3. **Test.** Run `pytest` from the changed runtime plugin's dir
   (`plugins/<plugin>/`). Lint touched Python with `ruff check --select F,E9`.
   Respect the repo's `TESTING.md` for how to run the suites and the opt-in
   e2e smoke tests. **Prefer `tools/run_tests_in_devcontainer.py <plugin>`
   over the bare `tools/run-plugin-tests.py` whenever Docker + the
   devcontainers CLI are available (Linux only)** — any validation, not
   just a bug fix — it runs the identical suite inside a hardened,
   network-disconnected, ephemeral container, adding a real OS-level
   boundary the bare runner's process-level containment alone can't
   guarantee against. Fall back to the bare runner when that tooling isn't
   present. **`git add` any newly created source/test files first** — the
   wrapper snapshots only git-tracked paths by default, so an untracked
   regression test is silently omitted and the run can pass without ever
   exercising it; staging is enough, a commit isn't required. **A container
   marker alone isn't sufficient reason to skip the wrapper** — a generic
   dispatched-development or CI container may not be hardened or
   network-disconnected the way the wrapper's own boundary is; only fall
   back to the bare runner when nested Docker-in-Docker genuinely isn't
   available, or that outer container's isolation is independently
   verified equivalent. See `AGENTS.md` for the full criteria.
   See `AGENTS.md` § *Test Before PR Publication* and `TESTING.md`
   § *Optional devcontainer-based isolation*.

   **Account for every failure in the assigned validation scope.** Do not
   dismiss a failure with a blanket "pre-existing" label. Fix failures caused
   by the change and failures covered by an explicitly assigned harness-focused
   test-maintenance charter, including relevant suites outside the initially
   selected plugin when that charter covers them. This is not standing
   authority to repair another product or every incidental tool problem.
   For a failure outside that scope, preserve its evidence, disposition and
   acceptance impact; report the exact blocker rather than creating an
   unrelated source assignment. Required CI remains a merge gate: do not
   weaken tests, bypass CI or merge through a failure merely because it is
   unrelated. A known flake/gap needs an existing accepted tracking issue and
   the repository's applicable exception policy, not an invented exemption.

   **Clean-room validation (install/bootstrap/provision/behavior changes).** When a
   change affects how a plugin installs, bootstraps, self-provisions, or behaves on
   a fresh machine, **run or extend the relevant clean-room scenario when
   practical** — the disposable fresh-box rig (`tools/clean-room/`) turns those
   flows into a hard PASS/FAIL instead of a field belief. See the
   **`validating-in-clean-room`** skill (run / evaluate / author more) and the
   [clean-room-validation vision](../../../../visions/clean-room-validation/README.md).
   This is a **norm, not a blocking gate** — a below-altitude fix skips it with a
   word; a change to a provisioning hook, installer, binstub, or readiness signal
   owes it.
4. **Install-contract gate (runtime plugins).** Run
   `python tools/check-install-contract.py` — it must report **zero
   violations**.
5. **Add a changefile — mandatory, same commit. Never hand-edit a version
   number.** This is the mistake that silently swallows changes: nothing
   ships until a real version bump lands, and versions are no longer
   hand-picked here — `main` is a wholesale-regenerated release snapshot the
   CI promotion pipeline (dev-branch-release-pipeline effort,
   ThomasMichon/copilot-extensions#3336) bumps and stamps automatically from
   pending changefiles. For every plugin you touched, once per PR:

   ```bash
   python tools/changefile.py add --plugin <name> --type patch --comment "<summary>"
   python tools/changefile.py list   # see what's pending
   ```

   Default to **`patch`** (or `dev` for an iterative fixup within the same
   change); never request `minor`/`major` unless the maintainer asks. Do
   **not** touch `plugin.json`'s `version`, `pyproject.toml`'s
   `[project].version`, or `.github/plugin/marketplace.json` by hand — the
   next promotion consumes your changefile and writes all three in lockstep.
   The exact changefile schema and edge cases (renamed/split plugins, shared
   libs) are in `docs/pipelines.md` § Release & Versioning — follow it; entries
   drift, so trust the repo over this summary.
6. **Open/update the PR.** Use `copilot-extensions create-pr` to squash the
   worktree, push `pr/<slug>`, and open the GitHub PR (the repo config has
   `auto_open: true`). If review feedback requires more commits in the same
   worktree, use `copilot-extensions push-changes` to update the PR head — never
   push a worktree branch or `dev`/`main` by hand. Opening the PR is a progress
   milestone, not a handoff or completion condition.
7. **Steward the PR through self-merge and finalization.** This repo's effective profile is
   **`pr-self-merge`**: the GitHub ruleset blocks direct pushes and requests a
   Copilot review, but the submitter is authorized to merge once that review
   yields a real verdict.
   The submitting agent remains responsible until the PR is merged and its
   worktree is finalized:
   - **Wait for `Approve` on a contributor's PR; `Approve` or a clean
     `Comment` satisfies this repo's owner-authored PR verdict gate.** Copilot code
     review can only ever render `Approve` or `Comment` (no "Request
     changes" capability exists in the product -- see CONTRIBUTING.md §
     "Waiting for a verdict" for the current GitHub-docs citation);
     Approvals are enabled in
     this repo, so a genuinely ready **contributor** PR should come back
     `Approve`. Owner-authored PRs can receive approval too; do not infer
     impossible outcomes from historical service behavior. A `Comment`
     review with zero Medium/High findings open is also a passing owner
     verdict under the repository's policy. On a
     **contributor** PR, actively strive for a genuine `Approve` across up
     to 3 rounds (each open/push/re-request + wait counts as one round)
     before a maintainer may short-circuit on a stubborn/overly-cautious
     reviewer -- that bound exists to cap the loop, not as a target to race
     toward. Use
     `pr-watch wait <owner>/<repo> <PR> --since <cursor> --until
     approved,commented,changes_requested --timeout 600` (a bounded
     ~10-minute window per attempt scoped to actual review transitions only
     -- triggering a review, whether the initial open or an explicit
     re-request, is not instant, so give it real room to land -- `--until
     any` also wakes on unrelated transitions like checks or
     conflicts, which is not itself a review result) to wait for the initial
     review, **capturing a fresh `<cursor>` immediately before each wait**
     (`pr-watch cursor <owner>/<repo> <PR>`, or the cursor a prior wait
     returned) rather than always reusing `r0`, which can report an old
     review instead of waiting for a new one. **Check `events[].review.user`
     before treating a wake as Copilot's verdict** -- this same `--until`
     set also wakes on an `approved` or `changes_requested` review from any
     human maintainer or other collaborator, and that is not Copilot's
     verdict; a human review follows the ordinary contributor-review path
     (address feedback, re-request the maintainer if needed), not this
     loop. **No review landed after that window (a timeout, not a review
     event):** skip straight to explicitly re-requesting a review (`POST
     .../pulls/<PR>/requested_reviewers` with
     `reviewers[]=copilot-pull-request-reviewer[bot]` -- see
     `CONTRIBUTING.md` § "Requesting a fresh review" for the exact call,
     including direct evidence that this call genuinely triggers a fresh
     re-review rather than being a no-op)
     and wait up to 10 minutes again -- there's nothing to address or push yet,
     so don't invent a commit just to have something to push. On a
     PR's `Approve` (either author type), or an owner-authored PR's `Comment`
     with zero Medium/High findings open, merge once required CI and the
     separate Contributor acceptance gate pass. Otherwise: address genuinely
     valuable findings; if that requires a real change, push it and wait
     up to another 10 minutes for the automatic post-push review. **If every
     finding is dismissed/explained with no actual change needed,** skip
     the push (there's nothing new for a re-review to see) and go straight
     to re-requesting. **After the post-push wait, treat a timeout the same
     as a `Comment`** -- neither is a pass by itself, so either way,
     re-request and wait again; do not just push another commit hoping the
     next automatic pass flips on its own. **Narrow bypass, contributor
     PRs only:** after up to 3 rounds genuinely striving for `Approve`
     (not at round 1 just because a first pass came back `Comment`), if
     the maintainer is
     merging and the *current* `Comment` review's remaining findings are
     all Low severity, self-merge is permitted (state what was dismissed
     and why); any Medium/High finding blocks self-merge regardless of who
     authored the PR.
   - **Authorized completion is the expected workflow, not another permission
     ceremony.** After the accepted review, required CI and resolution of
     blocking feedback, use the managed completion path. Its GitHub provider
     tries a normal head-pinned merge first; a configured fallback verifies
     required checks before an administrative attempt. A live-confirmed
     exception to an additional CODEOWNER vote does not require another
     operator prompt, but never permits ignoring a change request or CI.
     Review assessment remains agent responsibility until the complete
     mutation-boundary review contract is implemented; do not mistake
     permission to invoke the command for proof all review obligations passed.
   - Keep the branch current and mergeable. If `dev` moves or conflicts appear,
     reconcile with the supported worktree PR verbs, re-run the required gates,
     and update the PR with `push-changes`.
   - When provider checks are slow, use `pr-watch` or the agent-dispatch
     hibernation waiter. Sleeping the worker is allowed; dropping ownership is
     not.
   - Run `copilot-extensions pr-merge <PR> --now`, verify the provider reports
     the PR merged, then run `copilot-extensions finalize`.

   **Hard completion gate:** an open PR, a posted review, green checks, or a
   conflict-free branch is not completion. Stop only after merged + finalized,
   or after recording a concrete terminal blocker/abandonment in the owning
   task. This repository has no human-review handoff step.
8. **Complete an authorized rollout with `<repo> update` — one unified command.**
   A merge to `dev` only *primes* the change: it is not live until the release
   pipeline promotes it to `main` and an authorized local updater installs
   that promoted release. Running the updater immediately after a `dev` merge
   cannot install an unpromoted change. Manual instruction sync is not required
   after merging or updating; permissionless local rendering delivers guidance
   from the installed payload.
   Respect explicit rollout authorization,
   safety/permission gates and each target's required deployment workflow;
   a merge alone never proves that the running system reflects the change.
   Adopted, consented maintenance may own scheduled rollout after promotion instead
   of a synchronous update in every coding session. Until that authorized
   rollout runs and its running-state proof passes, report merged/pending release
   before promotion, or released/pending rollout after promotion; neither means
   live or deployed. Retain the deployment completion obligation with its
   named owner. Do not create a parallel scheduler or bypass another
   repository's required workflow to finish this step.
   When rollout is authorized, use the repo's update binstub on each target
   (over SSH for remotes): **`<repo> update`** -- the harness project binstub (e.g. `my-project update` <!-- marketplace-isolation: allow deployment-management -->
   or `dotfiles update`); bare `agent-worktrees update` is only the fallback
   when no project binstub exists. This single flow does
   everything: it refreshes the marketplace catalog, updates **every** registered
   plugin's payload — runtime AND payload-only (`efforts`, `visions`,
   `context-handoff`, `customizing-copilot`, `harness-*`) — rebuilds **every**
   runtime (agent-worktrees, agent-bridge, agent-codespaces, …), fast-forwards
   the anchor checkouts, and redeploys binstubs/profiles. **Do NOT hand-run
   `copilot plugin update`, or a per-plugin `scripts/install.* update` /
   `scripts/init.*`** — the unified `update` orchestrates those internally, and
   running them piecemeal is the wrong path (and, if the version wasn't bumped,
   the payload refresh silently no-ops — it *looks* like it worked while your
   change never lands). The per-plugin installers exist only for isolated local
   testing / recovery, not the normal flow.

## The fix-path bridge (a review flagged an external plugin)

If `reviewing-customizations` (the `customizing-copilot` plugin) flags a
trigger collision or other finding on a plugin from **this** suite, it's
outside that consumer repo's control — this skill is the fix path review
points at only for an explicitly assigned source contribution. A finding
does not authorize an issue or PR. Confirm the `[copilot-extensions/<plugin>]`
origin and reproduce against source, not the installed payload. Within that
assignment, use the normal worktree, edit, changefile, tests and PR flow.
Reporting remains separate; see:
[`references/fix-path-bridge.md`](../../references/fix-path-bridge.md).

## What NOT to do

- **Don't open/update a PR without a changefile for every touched plugin.**
  (See step 5. This is the one.)
- **Don't dismiss an assigned validation failure as "pre-existing."** Follow
  step 3's evidence, disposition and acceptance requirements without expanding
  the charter. Required CI still blocks merge when red.
- **Don't hand-edit a plugin's version anywhere** (`plugin.json`,
  `pyproject.toml`, `marketplace.json`) — add a changefile; the promotion
  pipeline stamps every version surface for you.
- **Don't edit installed/deployed copies** to "fix fast" — fix the repo source,
  add a changefile and use the required PR flow only for an assigned source
  change. Rollout needs separate authority.
- **Don't hand-run `copilot plugin update` or a per-plugin `scripts/install.*` /
  `scripts/init.*`** — always deploy with the unified **`<repo> update`**
  (the harness project binstub, e.g. `my-project update`). <!-- marketplace-isolation: allow deployment-management -->
  One flow updates every plugin's payload AND
  rebuilds every runtime; the per-plugin installers are internals / local-test /
  recovery only. Running them by hand is easy to get wrong (wrong plugin, missed
  runtime, a version-unbumped no-op that looks like success).
- **Don't copy source into a runtime dir** — it bypasses versioning and leaves
  other machines stale.

## Coordinating concurrent drivers (public repo)

`copilot-extensions` is **public** and may be driven from **more than one
private control repo at once** (for example a personal control repo and a work
control repo). Everyone lands through the same PR-required `dev`. Coordinate
overlapping work and keep private context off the public face; independent
pull requests do not need a shared merge queue.

### Claim work with a public GitHub issue

Before starting a stretch of work, **file (or find) a GitHub issue on
`ThomasMichon/copilot-extensions`** and note that you're taking it. The issue is
the shared, neutral coordination token every driver — and any outside
contributor — can see; it's how you avoid two agents building the same thing or
racing the same files.

- Search open issues first; if one already covers it, comment/assign rather than
  open a duplicate.
- Write it in **generic-tool language** (see Sanitization below).
- Link the issue from your *private* effort/plan — the public issue coordinates,
  the private effort carries the "why".

#### Use a repository-scoped identity, never a global account switch

A coordinating session may be running under an identity that cannot access this
public repository (for example, an Enterprise Managed User). Resolve and inject
the repository's configured account for each command instead of changing the
machine-global active `gh` account:

```bash
<agent-worktrees catalog argv[0]> repos account-for ThomasMichon/copilot-extensions
<agent-worktrees catalog argv[0]> repos gh ThomasMichon/copilot-extensions -- api user --jq .login
<agent-worktrees catalog argv[0]> repos gh ThomasMichon/copilot-extensions -- issue list \
  --repo ThomasMichon/copilot-extensions --state open --search "<generic subject>"
<agent-worktrees catalog argv[0]> repos gh ThomasMichon/copilot-extensions -- issue create \
  --repo ThomasMichon/copilot-extensions --title "<generic title>" --body "<public-safe body>"
```

The first command names the expected login; the scoped `api user` result must
match it before any mutation. If `repos gh` warns that it could not mint that
account's token, exits non-zero, or reports another login, **do not let its
ambient-auth fallback create/comment/close anything**. Repair the account map
or token when possible; never use `gh auth switch` as a routine workaround on a
shared machine.

#### No authorized public identity: preserve coordination and keep moving

An unavailable public identity must not block local implementation. Until an
authorized repository-scoped identity is available:

1. Use the originating downstream issue's active `agent-issue-claim:v1` marker
   plus its deduplicated `agent-dispatch` task as the temporary coordination
   token. The claim must identify the owning worktree and target this upstream
   repository so other workers in that control plane can detect the reservation.
2. Keep the downstream issue, task ID, private URL, machine/worktree identity,
   and proprietary motivation **only downstream**. Never mention or link them in
   this public repository's issue, commit, PR, tests, or docs.
3. Proceed in an isolated upstream worktree and record private progress beats.
   Re-run the scoped public search before publication. If access becomes
   available, create or claim the generic public issue and link to it from the
   downstream tracker — never link back from public to private.
4. If publication itself still lacks an authorized identity, leave the local
   work and downstream claim resumable rather than switching global auth. This
   fallback coordinates implementation; it does not bypass repository
   authorization or the required PR gate.

If a public issue or conflicting implementation appears when access is restored,
reconcile or yield before publishing. The temporary downstream claim prevents a
blocked identity from duplicating work within its control plane; the required
pre-publication search closes the cross-control-repo gap.

### Independent PR merges

Independent PRs may be reviewed and merged concurrently once each satisfies
its own review, CI and mergeability gates. Do not require a repository-wide
merge slot, single-writer lane or coordinator permission.

- **Changefiles make concurrent merges safe by design** — unlike a hand-picked
  version, a changefile just accumulates; the promotion pipeline computes the
  real version once, at promotion time, from whatever's pending. You do not
  need to detect or react to another merge having "consumed" a version.
- If you pull and find another driver touched the same plugin's *content*,
  reconcile the actual conflict before updating/merging your PR rather than
  force-landing — that's a real collision the changefile mechanism doesn't
  paper over.
- Sequence changes only when they have an actual dependency or content conflict,
  not merely because another driver's PR is in flight.

### Sanitization — keep private context off the public face

Everything that lands here is **world-readable**: commits, issues, code
comments, docs, `AGENTS.md`. Never put downstream-private material in them.

- **No** employer/multi-machine system names, internal service or host names, topology
  details, persona/role-play machinery, private URLs, or the specific downstream
  reason a change is wanted.
- **Do** describe changes in self-contained, general-purpose terms — as if for a
  stranger who has only this repo ("add a `--json` flag to `list`", *not* "so the
  internal dashboard can parse it").
- **Abstract every attached artifact** — examples, traces, repros, and
  references are the easy leaks; anything pasted to illustrate a change tends
  to smuggle consumer-side detail (internal paths/hostnames in error output,
  private setup in repros, real internal values in sample data, non-public
  anchors in references). Worked examples per category:
  [`references/sanitization-examples.md`](../../references/sanitization-examples.md).
- The proprietary "why" lives in the **driver's private effort/plan**, which
  *links to* the public issue. The public artifact stays generic; the private
  artifact stays private.

When in doubt, write the issue/commit as if you were an unaffiliated open-source
contributor — because to a reader, you are.

**Allowed commit provenance:** preserve the standard `Copilot-Session` trailer
when supplied by the runtime or operator. Do not ask to strip it solely because
it contains a session ID. This narrow exception does not allow private session
content, paths, links, other identifiers, or raw source-attribution fields.

## Reference

`CONTRIBUTING.md` (contributor process), `docs/pipelines.md` (CI/CD gating,
versioning + release), `AGENTS.md` (dev guide),
`TESTING.md` (running the suites), `docs/install-contract.md` (the runtime-plugin
contract), `docs/architecture.md` (payload/runtime split, ports), `docs/patterns/`
(how we build — shapes, principles, invariants, focused patterns), `visions/` (the
standing what-should-be). To work the repo as a good citizen from another control
repo, pair this with the `agent-worktrees:working-cross-repo` skill.
