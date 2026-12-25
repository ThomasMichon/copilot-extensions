"""Worktree dependency graph, graceful non-FINAL cycle-out, and critical-path solver."""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from fleet_steward_schema import (
    VALID_DEP_KINDS,
    VALID_DEP_STATUSES,
    LedgerError,
    canonicalize_worktree_ref,
    resolve_worktree_row,
    row_to_worktree,
    utc_now,
    validate_choice,
)
from fleet_steward_store import upsert_worktree

_NON_QUEUE_TRIAGE = frozenset({"parked-superseded", "parked-closeout"})


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def parse_dep_spec(raw: str) -> tuple[str, str]:
    """Parse ``<kind>:<ref>`` into ``(dep_kind, dep_ref)``."""
    text = raw.strip()
    if ":" not in text:
        raise LedgerError(
            f"Invalid dependency spec {raw!r}; expected '<kind>:<ref>' "
            f"(kinds: {', '.join(VALID_DEP_KINDS)})",
            exit_code=2,
        )
    kind, ref = text.split(":", 1)
    kind = kind.strip().lower()
    ref = ref.strip()
    validate_choice("dep_kind", kind, VALID_DEP_KINDS)
    if not ref:
        raise LedgerError(f"Empty dependency reference in {raw!r}", exit_code=2)
    return kind, ref


def _normalize_pr_key(ref: str) -> str:
    return ref.strip().lower().lstrip("#")


def add_dependency(
    conn: sqlite3.Connection,
    worktree_ref: str,
    *,
    dep_kind: str,
    dep_ref: str,
    description: str = "",
    now_iso: str | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Add or reopen a directed dependency edge for *worktree_ref*."""
    validate_choice("dep_kind", dep_kind, VALID_DEP_KINDS)
    ref_clean = dep_ref.strip()
    if not ref_clean:
        raise LedgerError("dep_ref must be non-empty", exit_code=2)

    wt_row = resolve_worktree_row(conn, worktree_ref)
    wid = str(wt_row["worktree_id"])
    if dep_kind == "worktree":
        ref_clean = canonicalize_worktree_ref(conn, ref_clean)
        if ref_clean == wid:
            raise LedgerError(f"Self-dependency refused for worktree {wid!r}", exit_code=2)
        exists = conn.execute(
            "SELECT 1 FROM worktrees WHERE worktree_id = ?", (ref_clean,)
        ).fetchone()
        if exists is None and len(ref_clean) == 4 and all(c in "0123456789abcdefABCDEF" for c in ref_clean):
            raise LedgerError(
                f"Unregistered worktree dependency {ref_clean!r} must use a full canonical worktree_id, "
                "not a bare 4-char short_id",
                exit_code=2,
            )
    elif dep_kind == "time":
        if _parse_iso_utc(ref_clean) is None:
            raise LedgerError(
                f"Invalid ISO-8601 timestamp for time dependency: {ref_clean!r}",
                exit_code=2,
            )

    now = now_iso or utc_now()
    conn.execute(
        """
        INSERT INTO worktree_dependencies (
            worktree_id, dep_kind, dep_ref, description, status, created_at, resolved_at, resolution_note
        ) VALUES (?, ?, ?, ?, 'open', ?, NULL, '')
        ON CONFLICT(worktree_id, dep_kind, dep_ref) DO UPDATE SET
            description = CASE WHEN excluded.description != '' THEN excluded.description ELSE worktree_dependencies.description END,
            status = 'open',
            resolved_at = NULL,
            resolution_note = ''
        """,
        (wid, dep_kind, ref_clean, description.strip(), now),
    )
    if commit:
        conn.commit()
    row = conn.execute(
        "SELECT * FROM worktree_dependencies WHERE worktree_id = ? AND dep_kind = ? AND dep_ref = ?",
        (wid, dep_kind, ref_clean),
    ).fetchone()
    assert row is not None
    return dict(row)


def resolve_dependency(
    conn: sqlite3.Connection,
    *,
    dep_id: int | None = None,
    worktree_ref: str | None = None,
    dep_kind: str | None = None,
    dep_ref: str | None = None,
    status: str = "satisfied",
    note: str = "",
    now_iso: str | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """Mark matching open dependency edge(s) satisfied or waived."""
    if status not in ("satisfied", "waived"):
        raise LedgerError(f"Resolution status must be 'satisfied' or 'waived', got {status!r}", exit_code=2)
    if dep_id is None and dep_ref is None and worktree_ref is None:
        raise LedgerError("Provide --id, --ref, or --worktree to resolve dependencies", exit_code=2)

    clauses = ["status = 'open'"]
    params: list[Any] = []
    if dep_id is not None:
        clauses.append("id = ?")
        params.append(dep_id)
    if worktree_ref is not None:
        wid = canonicalize_worktree_ref(conn, worktree_ref)
        clauses.append("worktree_id = ?")
        params.append(wid)
    if dep_kind is not None:
        validate_choice("dep_kind", dep_kind, VALID_DEP_KINDS)
        clauses.append("dep_kind = ?")
        params.append(dep_kind)
    if dep_ref is not None:
        ref_clean = dep_ref.strip()
        if dep_kind == "worktree":
            ref_clean = canonicalize_worktree_ref(conn, ref_clean)
        clauses.append("lower(dep_ref) = lower(?)")
        params.append(ref_clean)

    now = now_iso or utc_now()
    manage_tx = commit and not conn.in_transaction
    if manage_tx:
        conn.execute("BEGIN IMMEDIATE")
    requeued: list[str] = []
    try:
        rows = conn.execute(
            f"SELECT * FROM worktree_dependencies WHERE {' AND '.join(clauses)} ORDER BY id ASC",
            params,
        ).fetchall()
        resolved_ids = [int(r["id"]) for r in rows]
        affected_worktrees = sorted({str(r["worktree_id"]) for r in rows})
        if resolved_ids:
            placeholders = ",".join("?" for _ in resolved_ids)
            conn.execute(
                f"""
                UPDATE worktree_dependencies
                SET status = ?, resolved_at = ?, resolution_note = ?
                WHERE id IN ({placeholders})
                """,
                [status, now, note.strip(), *resolved_ids],
            )
            for wid in affected_worktrees:
                rem = conn.execute(
                    "SELECT COUNT(*) FROM worktree_dependencies WHERE worktree_id = ? AND status = 'open'",
                    (wid,),
                ).fetchone()[0]
                if rem == 0:
                    wt = conn.execute(
                        "SELECT disposition, wait_class FROM worktrees WHERE worktree_id = ?", (wid,)
                    ).fetchone()
                    if wt is not None and str(wt["disposition"]) == "required_wait":
                        upsert_worktree(
                            conn,
                            wid,
                            disposition="dormant",
                            wait_class="",
                            blocker="",
                            last_delta_at=now,
                            updated_at=now,
                            commit=False,
                        )
                        requeued.append(wid)
                    elif wt is not None and str(wt["disposition"]) == "running":
                        wc_tokens = [t.strip() for t in str(wt["wait_class"] or "").split(",") if t.strip()]
                        if wc_tokens and all(t in VALID_DEP_KINDS for t in wc_tokens):
                            upsert_worktree(
                                conn,
                                wid,
                                wait_class="",
                                blocker="",
                                last_delta_at=now,
                                updated_at=now,
                                commit=False,
                            )
        if manage_tx or commit:
            conn.commit()
    except Exception:
        if manage_tx and conn.in_transaction:
            conn.rollback()
        raise
    return {
        "resolved_count": len(resolved_ids),
        "resolved_ids": resolved_ids,
        "affected_worktrees": affected_worktrees,
        "requeued_worktrees": requeued,
        "status": status,
    }


def list_dependencies(
    conn: sqlite3.Connection,
    *,
    worktree_ref: str | None = None,
    dep_kind: str | None = None,
    status: str = "open",
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if worktree_ref is not None:
        wid = canonicalize_worktree_ref(conn, worktree_ref)
        clauses.append("worktree_id = ?")
        params.append(wid)
    if dep_kind is not None:
        validate_choice("dep_kind", dep_kind, VALID_DEP_KINDS)
        clauses.append("dep_kind = ?")
        params.append(dep_kind)
    if status != "all":
        validate_choice("status", status, VALID_DEP_STATUSES)
        clauses.append("status = ?")
        params.append(status)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = conn.execute(
        f"SELECT * FROM worktree_dependencies {where} ORDER BY worktree_id ASC, dep_kind ASC, id ASC",
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def cycle_out_worktree(
    conn: sqlite3.Connection,
    worktree_ref: str,
    *,
    brief: str | None = None,
    deps: list[str] | None = None,
    dep_desc: str = "",
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Record a clean non-FINAL exit: return to dormant queue OR record explicit dependencies.

    Enforces the core round-robin rule: exiting a non-FINAL agent never silently
    strands it in ``required_wait`` with no tracked dependency. Without an active
    dependency it transitions directly to ``dormant`` (preserving ``triage_status``)
    so it re-enters the rotation queue; with one or more dependencies it records
    structured edges in ``worktree_dependencies`` and sets ``required_wait``.
    """
    now = now_iso or utc_now()
    parsed_deps = [parse_dep_spec(spec) for spec in (deps or [])]

    conn.execute("BEGIN IMMEDIATE")
    try:
        wt_row = resolve_worktree_row(conn, worktree_ref)
        wid = str(wt_row["worktree_id"])
        if str(wt_row["disposition"]) == "finalized":
            raise LedgerError(f"Cannot cycle out already-finalized worktree {wid!r}", exit_code=2)
        recorded_deps: list[dict[str, Any]] = []
        for kind, ref in parsed_deps:
            recorded_deps.append(
                add_dependency(
                    conn,
                    wid,
                    dep_kind=kind,
                    dep_ref=ref,
                    description=dep_desc,
                    now_iso=now,
                    commit=False,
                )
            )
        open_deps = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM worktree_dependencies WHERE worktree_id = ? AND status = 'open' ORDER BY id ASC",
                (wid,),
            ).fetchall()
        ]
        if open_deps:
            wait_class = ",".join(sorted({str(d["dep_kind"]) for d in open_deps}))
            blocker_parts = [
                f"{d['dep_kind']}:{d['dep_ref']}" + (f" ({d['description']})" if d["description"] else "")
                for d in open_deps
            ]
            updated = upsert_worktree(
                conn,
                wid,
                disposition="required_wait",
                wait_class=wait_class,
                blocker="; ".join(blocker_parts),
                brief=brief,
                last_delta_at=now,
                updated_at=now,
                commit=False,
            )
            outcome = "parked_with_dependencies"
        else:
            updated = upsert_worktree(
                conn,
                wid,
                disposition="dormant",
                wait_class="",
                blocker="",
                brief=brief,
                last_delta_at=now,
                updated_at=now,
                commit=False,
            )
            outcome = "requeued"
        conn.commit()
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise

    return {
        "outcome": outcome,
        "worktree": updated,
        "open_dependencies": open_deps,
        "recorded_dependencies": recorded_deps,
    }


def _find_cycles(graph: dict[str, set[str]]) -> list[list[str]]:
    """Return canonicalized elementary cycles found via deterministic DFS."""
    state: dict[str, int] = {}  # 0/unvisited, 1=visiting, 2=done
    stack: list[str] = []
    seen_keys: set[tuple[str, ...]] = set()
    cycles: list[list[str]] = []

    def dfs(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for nxt in sorted(graph.get(node, ())):
            st = state.get(nxt, 0)
            if st == 1:
                idx = stack.index(nxt)
                cyc = stack[idx:]
                min_pos = min(range(len(cyc)), key=lambda i: cyc[i])
                canon = tuple(cyc[min_pos:] + cyc[:min_pos])
                if canon not in seen_keys:
                    seen_keys.add(canon)
                    cycles.append(list(canon))
            elif st == 0 and nxt in graph:
                dfs(nxt)
        stack.pop()
        state[node] = 2

    for node in sorted(graph):
        if state.get(node, 0) == 0:
            dfs(node)
    return cycles


def _compute_transitive_dependents(reverse_graph: dict[str, set[str]], nodes: set[str]) -> dict[str, list[str]]:
    """For each node U, compute sorted transitive set of non-finalized worktrees depending on U."""
    result: dict[str, list[str]] = {}
    for start in nodes:
        visited: set[str] = set()
        frontier = list(reverse_graph.get(start, ()))
        while frontier:
            cur = frontier.pop()
            if cur == start or cur in visited:
                continue
            visited.add(cur)
            frontier.extend(reverse_graph.get(cur, ()))
        result[start] = sorted(visited)
    return result


def solve_dependency_graph(
    conn: sqlite3.Connection,
    *,
    now_iso: str | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Evaluate open dependencies, detect cycles, and compute critical-path resumption order.

    Deterministic auto-resolutions:
    - ``time`` edge whose ISO-8601 UTC deadline ``<= now`` -> satisfied.
    - ``worktree`` edge targeting a ``finalized`` worktree -> satisfied.
    - ``pr`` edge whose PR appears ``merged``/``closed`` in tracked ``active_prs`` -> satisfied.
    - ``operator`` edge referencing a grant/hold with status ``lifted``/``expired`` -> satisfied (``superseded`` holds stay open for explicit lineage resolution).

    When ``apply=True``, persists auto-satisfied edges and promotes newly unblocked
    ``required_wait`` worktrees back into ``disposition='dormant'`` (ready queue).
    """
    now = now_iso or utc_now()
    now_dt = _parse_iso_utc(now) or datetime.now(timezone.utc)

    manage_tx = apply and not conn.in_transaction
    if manage_tx:
        conn.execute("BEGIN IMMEDIATE")
    try:
        all_wt_rows = [row_to_worktree(r) for r in conn.execute("SELECT * FROM worktrees").fetchall()]
        wt_by_id = {w["worktree_id"]: w for w in all_wt_rows}
        active_wts = {wid: w for wid, w in wt_by_id.items() if w["disposition"] != "finalized"}

        # Index tracked PR states and owners; only index bare PR numbers when unambiguous across repos.
        pr_states: dict[str, str] = {}
        pr_owners: dict[str, str] = {}
        bare_pr_repos: dict[str, set[str]] = defaultdict(set)
        bare_pr_candidates: dict[str, tuple[str, str | None]] = {}
        for w in all_wt_rows:
            for pr in w.get("active_prs") or []:
                if not isinstance(pr, dict):
                    continue
                num = pr.get("number")
                if num is None:
                    continue
                repo = str(pr.get("repo") or "").strip()
                st = str(pr.get("state") or "").strip().lower()
                owner_wid = w["worktree_id"] if w["disposition"] != "finalized" else None
                if repo:
                    qkey = _normalize_pr_key(f"{repo}#{num}")
                    if st:
                        pr_states[qkey] = st
                    if owner_wid:
                        pr_owners.setdefault(qkey, owner_wid)
                bkey = _normalize_pr_key(str(num))
                bare_pr_repos[bkey].add(repo.lower())
                bare_pr_candidates[bkey] = (st, owner_wid)

        for bkey, repos in bare_pr_repos.items():
            if len(repos) == 1:
                st, owner_wid = bare_pr_candidates[bkey]
                if st:
                    pr_states[bkey] = st
                if owner_wid:
                    pr_owners.setdefault(bkey, owner_wid)

        grant_status = {
            str(r["id"]).lower(): str(r["status"]).lower()
            for r in conn.execute("SELECT id, status FROM grants_holds").fetchall()
        }

        open_dep_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM worktree_dependencies WHERE status = 'open' ORDER BY id ASC"
            ).fetchall()
        ]

        auto_satisfied: list[dict[str, Any]] = []
        remaining_open_by_wt: dict[str, list[dict[str, Any]]] = defaultdict(list)
        had_dep_wt_ids: set[str] = set()

        for dep in open_dep_rows:
            wid = str(dep["worktree_id"])
            if wid not in active_wts:
                continue
            had_dep_wt_ids.add(wid)
            kind = str(dep["dep_kind"])
            ref = str(dep["dep_ref"])
            reason: str | None = None

            if kind == "time":
                target_dt = _parse_iso_utc(ref)
                if target_dt is not None and target_dt <= now_dt:
                    reason = f"time deadline {ref} reached"
            elif kind == "worktree":
                target_wt = wt_by_id.get(ref)
                if target_wt is not None and target_wt["disposition"] == "finalized":
                    reason = f"upstream worktree {ref} finalized"
            elif kind == "pr":
                pr_state = pr_states.get(_normalize_pr_key(ref))
                if pr_state in ("merged", "closed"):
                    reason = f"upstream PR {ref} is {pr_state}"
            elif kind == "operator":
                gst = grant_status.get(ref.lower())
                if gst in ("lifted", "expired"):
                    reason = f"operator hold/grant {ref} is {gst}"

            if reason is not None:
                auto_satisfied.append({**dep, "resolution_note": reason})
            else:
                remaining_open_by_wt[wid].append(dep)

        unblocked_worktrees: list[dict[str, Any]] = []
        for wid in sorted(had_dep_wt_ids):
            wt = active_wts[wid]
            if not remaining_open_by_wt.get(wid) and wt["disposition"] == "required_wait":
                unblocked_worktrees.append(wt)

        if apply and (auto_satisfied or unblocked_worktrees):
            for dep in auto_satisfied:
                conn.execute(
                    """
                    UPDATE worktree_dependencies
                    SET status = 'satisfied', resolved_at = ?, resolution_note = ?
                    WHERE id = ?
                    """,
                    (now, dep["resolution_note"], dep["id"]),
                )
            for wt in unblocked_worktrees:
                upsert_worktree(
                    conn,
                    wt["worktree_id"],
                    disposition="dormant",
                    wait_class="",
                    blocker="",
                    last_delta_at=now,
                    updated_at=now,
                    commit=False,
                )
                active_wts[wt["worktree_id"]]["disposition"] = "dormant"
                active_wts[wt["worktree_id"]]["wait_class"] = ""
                active_wts[wt["worktree_id"]]["blocker"] = ""
        if manage_tx:
            conn.commit()
    except Exception:
        if manage_tx and conn.in_transaction:
            conn.rollback()
        raise

    # Build directed dependency graph: dependent -> upstream worktree(s).
    dep_graph: dict[str, set[str]] = {wid: set() for wid in active_wts}
    rev_graph: dict[str, set[str]] = defaultdict(set)
    external_fanout: dict[tuple[str, str], list[str]] = defaultdict(list)

    for wid, deps in remaining_open_by_wt.items():
        for dep in deps:
            kind = str(dep["dep_kind"])
            ref = str(dep["dep_ref"])
            upstream_wid: str | None = None
            if kind == "worktree" and ref in active_wts:
                upstream_wid = ref
            elif kind == "pr":
                owner = pr_owners.get(_normalize_pr_key(ref))
                if owner and owner != wid and owner in active_wts:
                    upstream_wid = owner
            if upstream_wid is not None:
                dep_graph[wid].add(upstream_wid)
                rev_graph[upstream_wid].add(wid)
            else:
                external_fanout[(kind, ref)].append(wid)

    cycles = _find_cycles(dep_graph)
    transitive_unlocks = _compute_transitive_dependents(rev_graph, set(active_wts))

    unblocked_ids = {w["worktree_id"] for w in unblocked_worktrees}
    ready_queue: list[dict[str, Any]] = []
    unstructured_waits: list[dict[str, Any]] = []

    for wid, wt in active_wts.items():
        disp = wt["disposition"]
        triage = wt.get("triage_status", "unreviewed")
        open_for_wt = remaining_open_by_wt.get(wid, [])
        blocker_text = (wt.get("blocker") or "").strip()

        if disp == "required_wait" and not open_for_wt and blocker_text and wid not in unblocked_ids:
            unstructured_waits.append(
                {
                    "worktree_id": wid,
                    "short_id": wt["short_id"],
                    "host": wt["host"],
                    "triage_status": triage,
                    "blocker": blocker_text,
                    "blocks_count": len(transitive_unlocks.get(wid, [])),
                }
            )

        is_inactive_ready = (
            (disp == "dormant" and not open_for_wt and not blocker_text)
            or (disp == "required_wait" and not open_for_wt and (not blocker_text or wid in unblocked_ids))
        )
        if is_inactive_ready and triage not in _NON_QUEUE_TRIAGE:
            unlocks = transitive_unlocks.get(wid, [])
            ready_queue.append(
                {
                    "worktree_id": wid,
                    "short_id": wt["short_id"],
                    "host": wt["host"],
                    "disposition": disp,
                    "triage_status": triage,
                    "blocks_count": len(unlocks),
                    "unlocks": unlocks,
                    "newly_unblocked": wid in unblocked_ids,
                    "updated_at": wt.get("updated_at") or "",
                    "brief": wt.get("brief") or "",
                }
            )

    ready_queue.sort(
        key=lambda item: (
            0 if item["triage_status"] == "aligned" else 1,
            -item["blocks_count"],
            item["updated_at"],
            item["host"],
            item["short_id"],
            item["worktree_id"],
        )
    )

    shared_blockers: list[dict[str, Any]] = [
        {
            "dep_kind": kind,
            "dep_ref": ref,
            "blocked_count": len(sorted(set(wids))),
            "blocked_worktrees": sorted(set(wids)),
        }
        for (kind, ref), wids in external_fanout.items()
    ]
    shared_blockers.sort(key=lambda b: (-b["blocked_count"], b["dep_kind"], b["dep_ref"]))

    return {
        "evaluated_at": now,
        "applied": apply,
        "auto_satisfied": auto_satisfied,
        "unblocked_worktrees": [
            {"worktree_id": w["worktree_id"], "short_id": w["short_id"], "host": w["host"]}
            for w in unblocked_worktrees
        ],
        "cycles": cycles,
        "ready_queue": ready_queue,
        "blocks_count_by_worktree": {wid: len(u) for wid, u in transitive_unlocks.items() if u},
        "shared_blockers": shared_blockers,
        "unstructured_waits": unstructured_waits,
        "open_dependencies_count": sum(len(v) for v in remaining_open_by_wt.values()),
    }
