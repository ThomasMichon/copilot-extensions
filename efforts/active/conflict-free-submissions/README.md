# Conflict-Free Submissions

## Goal

"Ensure that most PR submissions don't conflict unless two agents are trying
to edit the same real source files."

- **Slug:** `conflict-free-submissions`
- **Repo:** copilot-extensions
- **Branch(es):** independent per-slice PRs into `dev`
- **Created:** 2026-12-07
- **Status:** Active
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

Agent recommendations in the Plan are the measured conflict classes and
their proposed replacements; phases 2–6 follow the operator's choice in (6).

## Scope Approvals

- Source changes and reviewed PRs into `dev` for every Plan phase (operator
  choice 6). Merge only through the normal Copilot review and required
  statuses; no ruleset, bypass or administrative merge changes.

## Plan

### Phase 1 — Derived unit packet ([design](unit-packet-derivation.md))
- [ ] 1a. Main's controller derives the template from the run's packet when the checked-in manifest is absent; promote to Main.
- [ ] 1b. Only after 1a is live on Main: runner derives selection, closure, coverage and budget; delete `tools/promotion-unit-manifest.json` and move its readers; update docs and contributor guidance.
- [ ] 1c. Per-directory `.promotionignore` with a path-query reader; JSON scope files kept and checked for agreement until supported Manager readers select it.

### Phase 2 — Footprint producer digests
- [ ] Replace `producers` source digests with a check of the produced footprint.

### Phase 3 — Central lists
- [ ] Workflow path filters, typecheck projects, human-output declarations and installer asset lists use globs or per-directory declarations.

### Phase 4 — Monolithic docs
- [ ] Split `TESTING.md` and `docs/pipelines.md` into per-component documents behind an index.

### Phase 5 — Vendored copies
- [ ] Materialize shared-library copies at build or package time instead of checking them in.

### Phase 6 — Keep it fixed
- [ ] Scheduled conflict-hotspot report using the measurement above.
- [ ] Contribution rule: no checked-in digests of repository files, no minified multi-concern files, no enumerations a directory or glob can express.

## Validation Plan

- [ ] Each phase keeps its derived file's objective: tests prove the same refusals (missing/skipped/extra tests, unadmitted imports, changed bytes during a run, unreleased closure, stale reuse evidence).
- [ ] A PR that edits only production source in the packet's closure needs no other file change and passes required CI.
- [ ] Promotion qualifies and publishes a candidate end to end after Phase 1.
- [ ] Re-run the conflict replay on PRs merged after Phase 1 and after Phase 6; the non-source conflict share falls toward zero.

## Proposal

_Pending._

## Journal

### 2026-12-07 — Kickoff
- Conflict replay measured; effort created with operator-approved full plan.
- Rejected an interim one-entry-per-line manifest layout: it clears only 72 of 146 replayed manifest conflicts and exceeds the 1 MiB file cap.
