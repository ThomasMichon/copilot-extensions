# Conflict-Free Submissions

## Goal

"Ensure that most PR submissions don't conflict unless two agents are trying
to edit the same real source files."

- **Slug:** `conflict-free-submissions`
- **Repo:** copilot-extensions
- **Branch(es):** independent per-slice PRs into `dev`
- **Created:** 2026-12-07
- **Status:** Done; every Plan and Validation item resolved, the Phase 6 measurement continues in #15725
- **Vision:** contributor flow; dev-to-main promotion pipeline
- **Umbrella issue:** #15653

## Guiding Intent

Contributors and agents should only meet in a merge conflict when they really
changed the same source. State that tools can compute (hashes, enumerated
inventories, copies, aggregate lists) belongs in CI artifacts or build
outputs, not in files every PR must regenerate. Each replacement keeps the
objective the derived file served; it moves only where the state is computed.

## Participants

| Participant | Role in this effort | Reached via |
|-------------|---------------------|-------------|
| Driver agent | Owns analysis, plan and every slice PR | Worktree branch per slice |
| Maintainer | Operator; sets goal and approves scope | PR review and issue thread |

## Coordination

- **Topology:** independent per-slice PRs into `dev`, in Plan order.
- **Host (owns PRs):** Driver agent.
- **Delegates:** none.
- **Handoff:** each slice records its merged PR in the Journal before the next starts.

## Context

Measurement (2026-12-07): every PR merged into `dev` from 2026-11-22 to
2026-12-07 (942) was replayed. Its squash diff was three-way merged with
`git merge-tree --write-tree --merge-base=<merge parent> <dev at PR creation> <merge commit>`
against the commits that landed while it was open. 598 PRs had such commits;
156 (16.6%) would have conflicted.

| Conflict source | PRs | Why it conflicts |
|---|---|---|
| `tools/promotion-unit-manifest.json` | 146 (109 on nothing else) | One 778 KB minified line. SHA-256 pins 1,657 files (1,247 production), so any change to a pinned file must rehash and edit it. There is no checked-in generator. |
| `plugins/agent-mcp/scripts/uninstall-profile.json` | 18 | `producers` holds SHA-256 digests of `scripts/` and `src/`. |
| Central lists (workflow path filters, `tools/typecheck-projects.json`, `install.human-output.json`, `installer-source-assets.tsv`) | 12 | One shared list per concern. |
| `TESTING.md`, `docs/pipelines.md` | 8 | Append-heavy monolithic docs. |
| Effort notes | 4 | Shared journal files. |
| Vendored copies (`.pyz` ×20, per-plugin installer scripts) | 2 | Each library change rewrites every copy. |
| Same real source | 26 | Legitimate; out of scope. |

130 of 156 conflicts (83%) involve no real-source collision. Removing these
classes leaves roughly 2.8% of PRs conflicting, all on real source.

The unit manifest came from #7269, which replaced required integration suites
with a positive, in-process unit packet in `tools/promotion_unit_tests/`.
The design and each objective's replacement are in
[unit-packet-derivation.md](unit-packet-derivation.md).

## Request

Operator statements, in order:

1. "Apparently the 'promotion manifest' file requires generation and is
   causing regular merge conflicts. That file needs to be revised; we don't
   want agents to have to check in updates to generated large files for every
   change. Help come up with a durable pattern. Ideally, that file's
   responsibilities are split up and spread out, and we avoid relying on
   hashes and other things which require generation before checkin."
2. "The promotion inclusion/exclusion system needs to be handled more like
   .gitignore: created per-directory, using globs, and doesn't require editing
   that often."
3. "Better to literally move test files into directories based on inclusion
   than to have them mixed and require a manifest to sort them out."
4. "Let's identify why that file exists and what made agents need to generate
   hashes. Come up with a system to achieve the same objectives that won't
   require agents to touch it very often."
5. Charter: "analyzing regular sources of conflicts and come up with solutions
   to ensure that most PR submissions don't conflict unless two agents are
   trying to edit the same real source files."
6. Chose the full plan: start with the unit manifest, then work down the
   conflict table.
7. "Let's avoid anything which requires producing a hash of a current commit.
   Can't promotion itself just do a git diff from last time to see what
   changed?"
8. "We should set it as a strong repo invariant/guidance that we will not
   accept systems where producing a PR requires taking hashes of current
   files and submitting them as part of the same PR. Any system which needs
   to perform "lock-in" of certain hashes will do it via post-checkin
   workflows; these should be used as change-triggers only."

Agent recommendations in the Plan are the measured conflict classes and
their proposed replacements; phases 2–6 follow the operator's choice in (6).

## Scope Approvals

- Source changes and reviewed PRs into `dev` for every Plan phase (operator
  choice 6). Merge only through the normal Copilot review and required
  statuses; no ruleset, bypass or administrative merge changes.

## Plan

### Phase 0 — Invariant
- [x] "No same-PR hash pins" is repository guidance (`CONTRIBUTING.md`, `.github/copilot-instructions.md`, `REVIEW.md`), with the exceptions below tracked here.

### Phase 1 — Derived unit packet ([design](unit-packet-derivation.md))
- [x] 1a. Unit evidence binds to commits, not per-file digests: the qualifier accepts a Dev commit without the manifest, anchors the packet to the Dev SHA and candidate tree, maps each candidate file read to its Dev origin, and recomputes selection from the reviewed test directory. A local probe composes and qualifies a candidate from a manifest-less Dev commit, and the next real promotion still qualifies on the unchanged path. (A digest-based draft was withdrawn.)
- [x] 1b. Only after 1a's probe and promotion: the runner selects every case in the test directory minus in-file exclusions (`PROMOTION_UNIT_EXCLUSIONS`, landed first), records the commit and the files it read, and emits no per-file digests; delete `tools/promotion-unit-manifest.json` and move its readers; PR-CI reuse keys on the commit and the derivation profile; update docs and contributor guidance. (Cross-commit reuse by `git diff` is a separate optimization, parked below.)
- [x] 1c. Per-directory `.promotionignore` with a path-query reader; JSON scope files kept and checked for agreement until supported Manager readers select it.

### Phase 2 — Footprint producer digests
- [x] Remove the `producers` source digests (#15690).
- [x] Check the legacy installer's produced footprint: an isolated install, inventory of what it creates, and uninstall, compared with the declaration. Neither the digests nor any current test did this. Transferred to #15721: it is installer coverage, not a PR-conflict source, and #12905 retires this legacy layout ([journal](<journal/2026/12.07 inline-digest-constants.md>)).

### Phase 3 — Central lists
- [x] Workflow path filters and installer asset lists use globs or per-directory declarations. Dropped ([journal](<journal/2026/12.07 replay-residual-and-validation.md>)): the only such conflicts left in the replay were 2 PRs on a deliberately narrow native-lane path filter. Human-output declarations were hash pins (below). `tools/typecheck-projects.json` stays: it holds per-project settings, not an enumeration, and caused 2 of 942 replayed conflicts.

### Phase 4 — Monolithic docs
- [x] `TESTING.md`: one page per topic under `docs/testing/` behind an index (#15700, #15713).
- [x] `docs/pipelines.md`: dropped ([journal](<journal/2026/12.07 replay-residual-and-validation.md>)); each of its 3 replayed conflicts also collided on real source.

### Phase 5 — Vendored copies
- [x] Materialize shared-library copies at build or package time instead of checking them in. Dropped ([journal](<journal/2026/12.07 replay-residual-and-validation.md>)): no replayed PR conflicted only on a vendored copy.

### Phase 6 — Keep it fixed
- [x] Scheduled conflict-hotspot report using the measurement above: `tools/conflict_hotspots.py`, run weekly by `conflict-hotspots.yml` ([journal](<journal/2026/12.07 conflict-hotspot-report.md>)).
- [x] Contribution rule: no minified multi-concern files, no enumerations a directory or glob can express. (Hash pins: Phase 0.) Added to `CONTRIBUTING.md` as "Shared files that make PRs conflict" ([journal](<journal/2026/12.07 contribution-rule.md>)).

### Same-PR hash pin exceptions
Found by scanning tracked files for the SHA-256 of another tracked file's current bytes, plus the conflict replay. Each is retired, moved to a post-merge workflow, or shown not to require contributor updates.
- [x] `tools/promotion-unit-manifest.json` source digests (1,657) — Phase 1.
- [x] Agent MCP uninstall-profile `producers` digests — Phase 2.
- [x] `# payload-command-catalog-sha256:` headers (41 files) — not a contributor step: Dev CI only source-checks them and release materialization regenerates them.
- [x] `plugins/copilot-extensions-maintainer/python-emitted-inputs.json` digests — retired: the declaration names producer roles and site counts, and the checker derives members and assets from the checkout ([journal](<journal/2026/12.07 emitted-inputs-derived.md>)).
- [x] Agent Bridge wire-contract evidence (`plugins/agent-bridge/contract/`) and captured test fixtures (`plugins/agent-bridge/tests/fixtures/`): classify whether captures are contributor steps. Captures, provenance and test fixtures are commit-bound or frozen; the `registry.json` source-fingerprint refresh for implementation-only changes was a contributor step and moves to the evidence owner as a change trigger ([journal](<journal/2026/12.07 bridge-contract-evidence.md>)).
- [x] Inline digest constants in source (for example `plugins/agent-mcp/scripts/installer_dependency_policy.py`). None is a contributor step: the policy copies pin PyPI's published digest of a vendored wheel, and three tests pin frozen historical fixtures ([journal](<journal/2026/12.07 inline-digest-constants.md>)).
- [x] Installer human-output declarations (`*.human-output.json`: entrypoint and initializer digests, 51 rehash commits in 14 days) — generated at materialization; Dev tracks none.

## Validation Plan

- [x] Each phase keeps its derived file's objective: tests prove the same refusals (missing/skipped/extra tests, unadmitted imports, changed bytes during a run, unreleased closure, stale reuse evidence).
- [x] A PR that edits only production source in the packet's closure needs no other file change and passes required CI (#15711, #15713; [journal](<journal/2026/12.07 replay-residual-and-validation.md>)).
- [x] Promotion qualifies and publishes a candidate end to end after Phase 1.
- [x] Re-run the conflict replay on PRs merged after Phase 1 and after Phase 6; the non-source conflict share falls toward zero. After Phase 1: no PR conflicted on a non-source file. After Phase 6: transferred to #15725, read from the weekly conflict-hotspot report ([journal](<journal/2026/12.07 post-phase-1-replay.md>)).

## Proposal

The plan above was the proposal; it is implemented. The [close-out journal entry](<journal/2026/12.07 close-out.md>) lists the delivered PRs.

## Journal

Entries after 1c are one file each under [`journal/`](journal/), so concurrent PRs do not edit one list.

### 2026-12-07 — Kickoff
- Conflict replay measured; effort created with operator-approved full plan.
- Rejected an interim one-entry-per-line manifest layout: it clears only 72 of 146 replayed manifest conflicts and exceeds the 1 MiB file cap.

### 2026-12-07 — No same-PR hash pins
- Plan landed in #15654.
- Operator steers 7–8: no system may require a PR to commit hashes of its own files; lock-in happens after merge and only triggers refreshes. Added as Phase 0 guidance; scanned and listed existing exceptions.
- Phase 1 redesigned around commit identity and `git diff`. A digest-based 1a draft was withdrawn: it rebuilt the template from per-file digests the runner records, which this rule rules out. Its Copilot review also asked whether packet-provided selection is acceptable; recomputing selection from the reviewed directory answers that.
- The qualifier and publisher run from the promoted Dev commit and Main's workflow only passes the manifest path, so Phase 1 needs no controller change while that argument stays.
- Editing `tools/qualify_promotion_candidate.py` turns on the whole-file strict type check (143 existing errors), so new qualifier logic goes in a new, fully typed module.
- Collecting the test directory finds 82 cases the manifest does not admit (14 of them in `test_candidate_workflow.py` and `test_unittest_lifecycle.py`, which are never collected), so 1b needs in-file exclusions or moves.
- Promotion's full unit run takes about 4 minutes, so promotion keeps running every case on the exact candidate rather than skipping by diff.
- `TESTING.md` has 73 bytes left under the 1 MiB file cap; Phase 4 is also a size problem.

### 2026-12-07 — 1a commit-bound qualification
- `tools/promotion_commit_units.py` (fully typed) selects the reviewed test directory, admits files read by policy (tracked, regular, released), maps candidate reads to Dev origins and verifies a derived packet without per-file digests. The qualifier uses it only when Dev has no unit manifest; the runner gains the matching derived mode for local probes.
- Copilot's review of #15661 noted that promotion rewrites candidate files (version stamps), so 1a binds each side to its own commit or tree instead of comparing Dev and candidate bytes.
- A whole-directory derived run on a scratch commit without the manifest exposed two recording gaps, now fixed: failed or pseudo-path opens counted as reads, and code compiled under synthetic filenames counted as coverage targets. It also found work for 1b: 14 failing cases in 10 files and one inherited case that skips here (correctly refused), all deselected by the manifest today.
- New tests live in `test_promotion_commit_units.py`; editing `test_qualification.py` would put its 121 existing strict-typing errors under the whole-file ratchet.
- Local candidate probe qualified. On a scratch Dev commit without the manifest (1b-scope failures moved out), the promotion tools composed and imported a candidate; the derived runner passed 11,424 cases in 201 s, read 1,629 files and mapped them to Dev origins, and the qualifier's derived path admitted and bound the packet. Earlier rounds fixed two gaps: vendored data files (such as a library's `pyproject.toml`) are rewritten by composition, so only `.py` copies must equal their origin; and whole-closure coverage (205 MB) exceeded the listed packet's 192 MiB file bound, so derived packets carry their own 384 MiB bound. Excluding test-named modules from coverage targets was rejected: 11 cases exercise fixture code in such modules.

### 2026-12-07 — 1a merged
- #15670 merged. Its review rounds added derived hosted-archive bounds, refusal of repository extension modules before they load, refusal of any repository bytecode including descriptor-relative opens, sanitized runner Git, packaged tools that ship `promotion_commit_units.py` (with a closure test), and uv origin routes that follow nested library declarations.
- The PR needed four rebases, each a manifest-only conflict: the class 1b removes.
- 1a's last criterion, a real promotion qualifying on the unchanged path, waits on a repository-wide promotion failure tracked by another owner (#15669); 1b waits for it.

### 2026-12-07 — Phase 2 footprint producers
- Only Agent MCP's `uninstall-profile.json` carried `producers` digests. No runtime path read them: the only consumer was the source guard in `tools/check-install-contract.py`, so every edit under `plugins/agent-mcp/scripts` or `src` had to rerun `tools/refresh-install-footprint.py` and commit new hashes. The file changed in 138 commits in the previous 30 days.
- Serialization version 4 lists producer scopes without digests. Readers accept versions 2–4 and ignore version-3 digests, the guard requires both scopes to exist, and semantic changes still need a revision and assessment. The refresh tool is retired.
- Copilot's review noted that nothing compares the declaration with what the legacy installer actually creates: the uninstall tests use fixed fixtures, and footprint conformance covers the Manager-owned application footprint. The digests never did this either, so removing them loses no coverage; the produced-footprint check is now its own Phase 2 item.
- On Dev, plugin copies of the installer-engine helpers lag the canonical library and promotion materializes canonical over them, so the change touches the canonical helpers plus only Agent MCP's own copies, which its Dev scripts and tests load. Running `tools/sync-installer-engine.py` would have rewritten 341 unrelated lagging files.
- Editing a test file puts all its existing strict-typing errors under the whole-file ratchet; this change typed two Agent MCP test files (79 existing errors) whose fixtures recomputed the digests.

### 2026-12-07 — 1a confirmed; in-file exclusions
- #15690 merged. Its reviews corrected the produced-footprint claim and added the contract-impact note. It conflicted twice on the manifest within 90 minutes, the class 1b removes.
- The first promotion after the repository-wide fix (validate-and-promote on Dev `abd00e8c26`, manifest present) qualified on the unchanged path and landed as #15694. 1a is complete.
- A whole-directory derived run on current Dev failed 13 cases the manifest deselects (subprocesses, worker threads, Git storage, unattributable bytecode), skipped one opt-in case, and could not collect `test_pr_target_probes.py`. That file only imported `worktree_identity` because an earlier module in the manifest's order had put it on the path; it now adds `libs/worktree-identity/src` itself.
- Packet files now name their in-process-ineligible cases in a module-level `PROMOTION_UNIT_EXCLUSIONS` (node name → reason); the derived runner deselects them and refuses stale or unexplained entries. The excluded cases still run in their original suites. With this, the derived run on a manifest-less scratch commit passes 11,761 cases in 210 s; the only failure is the test that reads the manifest, which 1b replaces. That leaves about 90 s of the 300 s budget on this machine, so 1b watches the hosted time.

### 2026-12-07 — 1b manifest retired
- `tools/promotion-unit-manifest.json` is deleted. Without it the runner already took the derived path from 1a, so the change moves its readers:
  - PR-CI reuse (`ci_pr_unit_reuse.py`) keys its identity on the derivation profile instead of the manifest digest, verifies downloaded packets with the commit-bound verifier and the derived archive bounds, and still reuses only evidence for the same commit, PR and toolchain.
  - The checks job's release-controller compatibility step bound Main's active controller helpers to the manifest's sources and coverage targets. A static check cannot know what a run reads, so the unit job now reads Main's controller (a depth-1 fetch into a separate temporary repository, so the checked-out history stays complete) and binds its helpers to the fresh or reused packet; the trusted-CI guard pins the new step.
  - The release-scope check requires the packet's test files to ship; the run itself refuses any other unreleased read. The AST-guard selector and native-lane selector drop their manifest special cases. Tests that read the real manifest now check the packet directory or `BUILD_SOURCE_DATA` instead.
  - `TESTING.md`, `docs/pipelines.md`, `CONTRIBUTING.md` and an Agent Bridge doc no longer describe enrolling cases in the manifest. The promotion workflow keeps passing `--unit-manifest`; the qualifier and publisher accept its absence (1a), so no Main controller change is needed.
- The first complete derived run on this change (11,770 cases passed, 226 s of the 300 s budget locally) failed evidence verification: five construction-inventory cases use unittest `subTest`, whose reports repeat the call phase that evidence admits once per case. The manifest never enrolled them; they are now in-file exclusions and still run in their original suite. Earlier derived census runs stopped at a test failure before reaching this check.
- The next run passed evidence phases but not call coverage: 15 cases never call production code (they read workflow or fixture text). The manifest never admitted them. `test_candidate_workflow.py` and `test_unittest_lifecycle.py`, which the manifest never collected, move out of the packet directory to `tools/test_promotion_candidate_workflow.py` and `tools/test_promotion_unit_lifecycle.py`; the two remaining text-only cases are in-file exclusions. The derived run then qualifies.
- Decided: PR-CI reuse stays exact-commit. Reuse across commits by `git diff` over the files read is an optimization unrelated to conflicts; parked until fresh-run cost shows it is worth it.
- Not changed: the lagging Agent Worktrees copy of `promotion_unit_contract.py` (promotion materializes the canonical file over it; Phase 5) and the legacy manifest readers that explicit `--manifest` runs still use.
- The hosted derived run took 284 s of the 300 s whole-run budget (the listed packet takes 177–230 s). Target selection and the coverage writer each parsed every measured file; the writer now reuses the selection's analyses. Locally, analysis fell from 39 s to 21 s and the writer from 21 s to 2 s; the whole run took 209 s.
- Publication prerequisite: the release publisher read packet files with the listed packet's 192 MiB bound, but a derived `coverage.json` is about 208 MB. Publication runs Main's reviewed helpers, so that fix (#15705, merged to Dev) must reach Main before this change merges. #15705 also had to refresh one manifest digest, the last same-PR pin this change removes.
- Parked: Windows-native qualification of derived evidence. `--windows-native` widens an explicit development inventory to the native profile; commit-bound runs have none, so the runner refuses it without `--manifest`. Revisit if a native lane needs derived packets.
- Review: PR reuse checked Main's controller helpers only for membership, which an import satisfies. Main's controllers now reach `verify_helper_coverage`, so those helpers need positive decision coverage like the checkout's own.

### 2026-12-07 — 1b merged; 1c release scope
- #15703 merged (`b1c3c5282b`). It was rebased twice on manifest modify/delete conflicts from other PRs' digest refreshes (#15705's own and #15701), the class it removes.
- Release scope now lives in per-directory `.promotionignore` files read by a path-query reader in `tools/promotion_release_scope.py` (a gitignore subset: `*`, `?`, whole-segment `**`, `!`, anchoring; no escapes, character classes or trailing `/`). Three files cover today's scope: the root allowlist with the vendored-copy test shapes, `plugins/.promotionignore` (`/*/tests`) and Agent Bridge's contract evidence folders.
- The JSON files stay as a mirror for installed readers. New readers evaluate both on every query and refuse a disagreement; the checker compares the reader with Git and the mirror on every tracked path (18,580 paths, 7,931 excluded, no disagreement). The 22 per-plugin mirror patterns collapse to `plugins/*/tests`, which installed readers accept, so a new plugin needs no release-scope edit.
- Decided: patterns may not end in `/`. Queries name paths that may not exist (generated `apps/` entries), so a directory-only pattern would answer differently for a directory queried as a path; the JSON prefix semantics also match both.
- Under `.github` only the top-level decision applies, as in the JSON reader; the checker reports a `.promotionignore` there or a pattern Git applies there.

### 2026-12-07 — First derived promotion; 1c merged; TESTING.md split
- The first promotion after 1b (Dev `b1c3c5282b`) ran the derived packet (`copilot-extensions.promotion-derived-candidate-units/v1`, 11,829 cases in 226 s hosted), published and read back its evidence, and landed on Main as #15712. Validation Plan item 3 is met.
- #15711 (1c) merged with no review findings. Phase 1 is complete.
- Decided: Phase 4's `TESTING.md` split goes before the rest of Phase 2 and Phase 3. The file was 1,047,829 bytes, under 1 KiB from the 1 MiB `check-large-files` cap (#15700), so the next substantial testing note anywhere would have failed CI.
- Each of the 78 sections is now `docs/testing/<anchor>.md` with headings promoted one level and relative links rebased; the untitled 87 KB preamble, where contributors prepended notes, is `docs/testing/component-notes.md`. `TESTING.md` keeps the plugin test links and an index (16 KB) that keeps all 99 former `TESTING.md#...` fragment IDs as anchors beside direct links to the moved sections. Links to `TESTING.md` anchors in 11 other documents point at the pages; a link checker over the index, the pages and those documents finds no new broken target. The standalone `tools/ci_job_admission.py` selector, which Dev PR CI does not call, classifies the pages like `TESTING.md`.
- The split is generated from Dev's `TESTING.md` by a script kept outside the repository, so a rebase conflict is resolved by regenerating rather than hand-merging.
