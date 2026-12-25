<!--
  EFFORT TEMPLATE — copy this file to the active effort folder (for example,
  efforts/active/<slug>/README.md, or the grouped path from your repo's addendum)
  and fill it in. Delete the guidance comments (like this one) as you go. Keep
  the section headings stable; agents and humans navigate by them. Your repo's
  addendum may rename or add sections (e.g. Participants -> Machines, + Rollout
  Notes) — follow the addendum where it differs from this default.

  An effort README is a SHARED CONTRACT: the host agent, any dispatched agents,
  and you all read and write THIS file. Keep it current — it is the source of
  truth for the effort, not the conversation history.
-->

# <Effort Name>

## Goal

<!-- The operator's current goal/mission/objective, verbatim where possible.
     Update immediately when amended; preserve earlier words in Request or its
     sidecar with chronology, supersession, approval limits and current holds.
     This is the canonical objective read by agendas and continuity, not a phase
     label or a summary of the last completed PR. -->

- **Slug:** `<kebab-case-slug>`
- **Repo:** <repo this effort lives in / coordinates>
- **Branch(es):** `<working-branch>`
- **Created:** <YYYY-MM-DD>
- **Status:** Draft <!-- Draft | Active | Blocked | Done -->
- **Umbrella issue:** #NN <!-- optional; link to your tracker -->
- **Sub-issues:** #NN · #NN <!-- optional -->

## Guiding Intent

<!-- The north star. One or two paragraphs: what this effort is ultimately
     trying to achieve and why it matters. Stable across the effort's life. -->

## Participants

<!-- Who or what does the dispatched work — the executor seam. Your repo's
     addendum names the concrete binding (machines / CodeSpaces / containers /
     branches) and how each is reached. Omit for a single, local effort. -->

| Participant | Role in this effort | Reached via |
|-------------|---------------------|-------------|
| <name> | <what it does here> | <ssh alias / codespace / container / branch> |

## Coordination

<!-- OPTIONAL — multi-agent efforts only. Omit for solo/local efforts. When more
     than one agent collaborates on this effort, record the branch topology and
     who owns what, so a fresh agent (or a recovering host) can pick up the
     coordination from the file alone. This is the "branches" participant binding
     — in an agent-worktrees repo, its mechanics live in the `agent-worktrees:git-collaboration`
     skill (the turn-key `git sync` / `feature-branch` / `merge-to-feature`
     helpers); keep only the plan here.

     Two topologies:
       - Shared feature branch: delegates ff-push slices to one branch; the HOST
         owns the PR(s). Use when slices are interdependent.
       - Independent worktrees + per-slice PRs: only when each PR leaves the
         default branch green on its own; the host watches remote PR state.
-->

- **Topology:** <shared feature branch `feature/<name>` | independent per-slice PRs>
- **Host (owns PRs):** <agent/machine>
- **Delegates:** <agent/machine — assigned section(s)>
- **Handoff:** delegates use the `git merge-to-feature` operation from the
  `agent-worktrees:git-collaboration` skill; the host syncs forward with that
  skill's `git feature-branch <name> --sync` operation. Only the host opens PRs.

## Context

<!-- Background a fresh agent needs: which issue/plan/idea this effort started
     from, prior decisions, external references, API shapes, policy semantics.
     Link the sources this effort absorbs. -->

## Request

<!-- The operator's ask, VERBATIM where possible. Don't paraphrase the premise
     away — capture it as stated, including any links or code references. -->

## Scope Approvals

<!-- OPTIONAL -- omit when no additional scope approval is needed. Otherwise
     use one canonical record or link a sidecar. Capture upfront instructions
     and one-time answers immediately: original operator/charter reference and
     exact applicable wording; objective/destinations; operations and target/
     resource owners; effects/accepted blast radius; exclusions and limits;
     retry/revision policy, validity and later holds/narrowing/revocation.
     Keep agent interpretation separate. A plan or receipt is not permission.
     Carry the reference and current limits/changes in checkpoints/handoffs. -->

## Plan

<!-- The implementation plan, in phases. Use checklists so progress is visible
     and a fresh agent can resume. Exploration items are fine ("- [ ] Locate X").

     DECOMPOSE LIBERALLY: agents re-enter this README after every new context
     window, resumption and merge, so keep it a lean map (target <= 150 lines)
     with one-line items: state, summary, link to detail. When a phase or slice grows a big self-contained
     body (a detailed sub-plan, deep design notes, its own validation matrix),
     extract it to a sibling sub-doc (<effort-folder>/<phase>.md) and leave
     a checklist item here with a one-line summary and a link. Link back from the
     sub-doc; no orphans. The agent then reads a phase's detail only when working
     it, keeping upfront context small.
-->

### Phase 1 — <name>
- [ ] ...

### Phase 2 — <name>
- [ ] ...

## Validation Plan

<!-- How we'll KNOW it works. Efforts are validation-driven: pair the plan with
     a test/validation plan, and feel free to START an effort as a pure
     reproduction (a failing validation with the fix to follow). Name concrete
     checks, target surfaces, and who/what runs them. -->

- [ ] ...

## Proposal

<!-- Optional. Detailed findings from research/exploration (file paths, line
     numbers, design decisions) once the plan firms up. -->

_Pending._

## Journal

<!-- Dated, append-only running log. The record of what actually happened:
     decisions, blockers, dispatches to participants, milestones, and the
     closing archive entry. Pick newest-first or oldest-first and stay
     consistent.

     WHEN THIS GROWS: the Journal is append-only, so it is the section most
     likely to bloat the README. Once it passes ~30 lines, move entries to
     dated files under
     <effort-folder>/journal/<YYYY>/MM.DD <title>.md (one per day/entry) and
     leave this section (or journal.md) as a thin index linking them newest-first. -->

### <YYYY-MM-DD> — Kickoff
- Effort created, premise captured.
