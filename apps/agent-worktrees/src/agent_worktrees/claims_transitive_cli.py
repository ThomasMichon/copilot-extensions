"""``agent-worktrees claims transitive`` -- Plan Phase 3 (discovery
ergonomics) of the ``worktree-claims-transitive-finalization`` tracking
effort: a cheap, read-only query answering "what does my whole subtree still
owe?" without manually walking each child worktree's own ``claims`` output.

Pure diagnostic convenience -- the real finalize-safety guarantee (the
bottom-up per-hop settlement proven end-to-end by
``test_transitive_finalize_integration.py``) does not depend on this query
existing; it only reports the SAME local ``worktree``-kind edges the
existing obligation gate already trusts, in one place instead of requiring
a manual child-by-child ``claims`` read.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from typing import TypedDict

from . import config as cfg, output, tracking
from .claims_rank import claim_url


class _Obligation(TypedDict):
    path: tuple[str, ...]
    kind: str
    ref: str
    state: str
    note: str


class _Unresolved(TypedDict):
    path: tuple[str, ...]
    ref: str
    reason: str


def _is_safe_path_component(value: str) -> bool:
    """True when ``value`` is safe to join as a single filesystem path
    segment, including under Windows path normalization. A parsed
    :class:`~agent_worktrees.tracking_claims.ClaimRef`'s
    ``project``/``worktree_id`` fields are **not** validated by
    ``parse_claim_ref`` itself (a three-or-more-component ref is simply
    accepted as qualified), so a corrupted or malicious claim ref must be
    rejected here before it is ever joined into a real path.
    """
    if not value or value != value.rstrip(" .") or "\x00" in value:
        return False
    return not any(char in value for char in "/\\:")


def transitive_obligations(
    worktree_id: str,
    project: str,
    config: cfg.Config | None = None,
    *,
    machine: str | None = None,
    _visited: set[tuple[str, str, str]] | None = None,
    _path: tuple[str, ...] = (),
    _record: tracking.WorktreeRecord | None = None,
    _records: dict[tuple[str, str, str], tracking.WorktreeRecord] | None = None,
    _platform: str | None = None,
    _snapshot_only: bool = False,
    _record_resolver: Callable[[str, str, str], tracking.WorktreeRecord | None] | None = None,
) -> tuple[list[_Obligation], list[_Unresolved]]:
    """Recursively collect every unsettled, non-``session``-kind resource
    claim anywhere in ``worktree_id``'s subtree (itself + every worktree it
    created, transitively via its ``worktree``-kind claims).

    An active ``worktree``-kind claim is itself included in the result (it
    means that child has not finalized yet, which is exactly what still
    blocks the parent's own finalize per the obligation gate) -- descent
    reports what the CHILD additionally owes on top of that, it never
    REPLACES reporting the edge itself. Only ``session``-kind claims are
    excluded, mirroring ``finalize._assert_obligations_settled``'s own
    exclusion (advisory-only; a normally-running worktree always carries an
    active one for its own live session).

    Returns ``(obligations, unresolved)``. Each ``obligations`` entry carries
    ``path`` -- the worktree-id chain from the root (inclusive) to the
    record that actually holds the claim -- so a caller never has to
    re-derive "who holds this" by hand. ``unresolved`` entries are subtree
    edges this machine could not actually check: a cross-machine child (the
    same case ``finalize._settle_parent_obligation`` defers to the lease
    mirror / ``claims sweep``), a vanished/unreadable record, or a cyclic
    edge (never expected from normal creation, but the walk must still
    terminate rather than recurse forever if the ledger is ever hand-edited
    into one). Every ``unresolved`` entry always has a sibling ``obligations``
    entry for the same claim (both come from the same active, unsettled
    ``worktree``-kind claim) -- so an empty ``obligations`` list always
    implies an empty ``unresolved`` list too; there is no path to reporting
    "settled" while something is genuinely still unresolved underneath.

    Producers may supply the snapshot's ``machine`` and root ``_record``
    without loading unrelated configuration. ``_records`` is shared only
    within one publication; subsequent publications reread descendant records.
    """
    machine = config.machine if config is not None else machine
    if not machine:
        raise ValueError("transitive obligations require a machine identity")
    if _visited is None:
        _visited = set()
    key = (machine, project, worktree_id)
    here = _path + (worktree_id,)
    if key in _visited:
        return [], [{"path": here, "ref": "", "reason": "cycle detected"}]
    _visited.add(key)

    if _records is None:
        _records = {}
    try:
        rec = _record or _records.get(key)
        if rec is None:
            if _snapshot_only:
                return [], [{"path": here, "ref": "", "reason": "record outside admitted snapshot"}]
            rec_path = cfg.project_dir(project) / "worktrees" / f"{worktree_id}.yaml"
            if not rec_path.exists():
                return [], [{"path": here, "ref": "", "reason": "record not found"}]
            rec = tracking.load_record(rec_path)
        _records[key] = rec
    except Exception as exc:
        # Covers both an unreadable/corrupt record AND `project_dir` itself
        # raising -- e.g. a same-machine child naming an unavailable/
        # unresolvable project state root under a namespaced install. Either
        # way this is a degraded, reported edge, never a crash.
        return [], [{"path": here, "ref": "", "reason": f"unreadable: {exc}"}]

    if _platform is not None and rec.platform != _platform:
        return [], [{"path": here, "ref": "", "reason": "record belongs to another environment"}]

    found: list[_Obligation] = []
    unresolved: list[_Unresolved] = []
    for c in rec.resources:
        # A `session` claim is advisory-only -- `finalize`'s own obligation
        # gate explicitly never counts it as unsettled
        # (`_assert_obligations_settled`'s `kind != "session"` filter),
        # since a normally-running worktree always carries one for its own
        # live session. Mirroring that exclusion here keeps a
        # resource-clean subtree reporting as clean in real use instead of
        # always "owing" its own invoking session.
        if c.kind == "session":
            continue
        if c.is_unsettled:
            # An active `worktree`-kind claim IS itself a real, reportable
            # obligation -- the child it names has not finalized yet, which
            # is exactly what still blocks this worktree's own finalize
            # (proven end-to-end by `test_transitive_finalize_integration.py`).
            # Omitting it and reporting only its descendants' leaf claims
            # would read as "settled" whenever a child's own ledger is
            # otherwise clean but it has simply not finalized yet -- so the
            # edge itself is surfaced here too, in addition to descending
            # for whatever the child additionally owes beneath it.
            found.append({
                "path": here, "kind": c.kind, "ref": c.ref,
                "state": c.state, "note": c.note,
            })
        if c.kind != "worktree" or not c.is_unsettled:
            # Only an ACTIVE `worktree`-kind claim is a structural edge
            # worth descending; an at-rest/released one means that child
            # already settled (or never needs checking again), so there is
            # nothing further down that branch for THIS query to surface.
            continue
        parsed = tracking.parse_claim_ref(c.ref)
        if parsed is None or not parsed.machine or not parsed.project:
            unresolved.append({
                "path": here, "ref": c.ref, "reason": "unqualified child ref",
            })
            continue
        if not _is_safe_path_component(parsed.worktree_id) or not _is_safe_path_component(
            parsed.project or project
        ):
            # A corrupted/malicious ref (e.g. containing "..", a path
            # separator, or a NUL) could otherwise escape the project's
            # `worktrees` directory once joined into a filesystem path below
            # -- refuse to descend rather than read/report an unrelated file.
            unresolved.append({
                "path": here, "ref": c.ref,
                "reason": "unsafe child ref (rejected, not resolved)",
            })
            continue
        child_record = None
        if _record_resolver is not None:
            child_record = _record_resolver(
                parsed.machine, parsed.project or project, parsed.worktree_id,
            )
            if child_record is None:
                unresolved.append({
                    "path": here, "ref": c.ref, "reason": "child outside admitted snapshot",
                })
                continue
        elif parsed.machine != machine:
            unresolved.append({
                "path": here, "ref": c.ref,
                "reason": "cross-machine child (see lease mirror / claims sweep)",
            })
            continue
        child_found, child_unresolved = transitive_obligations(
            parsed.worktree_id, parsed.project or project, config,
            machine=child_record.execution_machine if child_record is not None else machine,
            _visited=_visited, _path=here, _record=child_record, _records=_records,
            _platform=_platform, _snapshot_only=_snapshot_only,
            _record_resolver=_record_resolver,
        )
        found.extend(child_found)
        unresolved.extend(child_unresolved)
    return found, unresolved


def cmd_claims_transitive(
    args: argparse.Namespace,
    worktree_id: str | None,
    *,
    infer_worktree_id: Callable[[str | None, cfg.Config], str | None],
    json_error: Callable[[str], int],
    json_output: Callable[[dict[str, object]], None],
) -> int:
    """``claims transitive [worktree_id]``: everything a worktree's whole
    subtree still owes, in one read. Never mutates, and never itself a
    finalize precondition (the existing one-hop obligation gate is still
    what actually enforces safety at each worktree's own finalize call).
    """
    config = cfg.load_config()
    wt_id = infer_worktree_id(worktree_id, config)
    if not wt_id or not _is_safe_path_component(wt_id):
        # `_infer_worktree_id` returns an explicit CLI value verbatim -- an
        # empty, path-separator-bearing, or ".."/"."-containing value must
        # never reach the filesystem join below.
        msg = f"invalid worktree id: {wt_id!r}"
        if args.json:
            return json_error(msg)
        output.err(msg)
        return 1
    rec_path = cfg.tracking_dir() / f"{wt_id}.yaml"
    if not rec_path.exists():
        if args.json:
            return json_error(f"worktree not found: {wt_id}")
        output.err(f"worktree not found: {wt_id}")
        return 1

    found, unresolved = transitive_obligations(wt_id, config.repo_name, config)

    if args.json:
        json_output({
            "worktree_id": wt_id,
            "obligations": [
                {**o, "path": list(o["path"]), "url": claim_url(o["kind"], o["ref"])}
                for o in found
            ],
            "unresolved": [{**u, "path": list(u["path"])} for u in unresolved],
        })
        return 0

    print(f"Transitive obligations for {wt_id} (whole subtree, recursive):")
    if not found:
        # Invariant: every `unresolved` entry is only ever produced for an
        # ACTIVE `worktree`-kind claim that was already appended to `found`
        # at the same level, so `found` empty implies `unresolved` empty too
        # -- there is no path left to a false "settled" claim while
        # something is still genuinely unresolved underneath.
        print("  (none -- the whole subtree is settled)")
    else:
        for o in found:
            path = " -> ".join(o["path"])
            note = f"  -- {o['note']}" if o.get("note") else ""
            print(f"  - [{path}] {o['kind']}: {o['ref']} [{o['state']}]{note}")
    if unresolved:
        print("  Subtree edges this machine could not check:")
        for u in unresolved:
            path = " -> ".join(u["path"])
            ref = f" {u['ref']}" if u.get("ref") else ""
            print(f"    - [{path}]{ref} {u['reason']}")
    return 0
