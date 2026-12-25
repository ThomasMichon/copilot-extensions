# Efforts — Vision

- **Subject:** The **efforts** plugin as the lean, goal-pinned planning and
  completion-gate layer (`<=150` lines per effort `README.md`) for multi-PR,
  multi-session engineering work.
- **Scope:** leaf
- **Status:** Active
- **Last revised:** 2026-12-12
- **Reality docs:** [`efforts/README.md`](../../../efforts/README.md) ·
  [`plugins/efforts/README.md`](../../../plugins/efforts/README.md) ·
  [`plugins/efforts/skills/planning-efforts/SKILL.md`](../../../plugins/efforts/skills/planning-efforts/SKILL.md) ·
  [`docs/COMPATIBILITY.md`](../../../docs/COMPATIBILITY.md)

## Purpose & Intent

Substantial multi-PR work needs a durable completion gate that outlives any one
PR, worktree, or context window—without turning into a 600-line append-only diary
or a parallel database. An **Effort** (`efforts/active/<slug>/README.md`) is a
concise (`<=150-line`), git-reviewed contract anchoring the verbatim operator
`Goal`, `Standing Authority`, `Plan`, `Validation Plan`, and latest 3–5 `Journal`
outcomes, paired with native Copilot `session_artifacts` (`checkpoint.md`) for
turn-by-turn scratch state.

## Concepts & Components

- **Goal-bound completion gate:** Merging one PR, consuming a handoff, or
  finalizing a child worktree never closes the parent effort; only resolving (or
  explicitly transferring) every `Plan` and `Validation Plan` item completes it.
- **Strict `<=150-line` budget & rolling journal:** `README.md` keeps only the
  active plan and 3–5 most recent journal bullets; durable architectural lessons
  backport into `visions/` or `docs/`, and older milestones compact on update.
- **Native `checkpoint.md` over `effort-agendas`:** The `driving-effort-agendas`
  SQLite/JSON cursor database and `postToolUse` agenda nudges are retired
  (`docs/COMPATIBILITY.md`). Multi-item sequencing uses plain markdown checklists
  in `README.md` plus in-session `checkpoint.md`.
- **Clean archival:** Completed or superseded efforts move intact from
  `efforts/active/<slug>` to `efforts/YYYY/MM/DD <slug>`.

## Non-Goals / Boundaries

- **Not a second vision doc:** Target-state design belongs in `visions/`; efforts
  link to the vision they close toward rather than restating architecture.
- **No transactional cursor daemons or hook spam:** Effort state is plain
  repository Markdown edited in normal commits.

## See Also

- [Efforts index](../../../efforts/README.md) · [Harness Runbook](../../../docs/harness-runbook.md) · [Harness Guidance](../../harness-guidance/README.md) · [Worktree Data](../agent-worktrees/worktree-data/README.md)
