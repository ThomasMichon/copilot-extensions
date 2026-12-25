"""One bounded keyset page supplements saturated supervisor discovery windows."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from .client import DispatchClient
from .client_errors import DispatchError
from .queue import TaskQueue
from .queue_common import _TASK_BULK_SELECT, _TASK_SELECT, Task

PAGE_SIZE = 200


class KeyedBindRequest(BaseModel):
    repo: str = Field(..., min_length=1, max_length=1024)
    dedup_key: str = Field(..., min_length=1, max_length=1024)
    task_id: str = Field(..., min_length=1, max_length=256)
    request_fingerprint: str = Field(default="", max_length=256)


def _attach_bound_fingerprint(
    item: dict[str, Any], bound_task_id: str | None, bound_client_fp: str
) -> dict[str, Any]:
    if not bound_task_id or not bound_client_fp or item.get("id") != bound_task_id:
        return item
    ci = item.get("creation_intent")
    ci_dict = dict(ci) if isinstance(ci, Mapping) else {}
    if not ci_dict.get("request_fingerprint"):
        ci_dict["request_fingerprint"] = bound_client_fp
    return {**item, "creation_intent": ci_dict}


def register(
    app: FastAPI, queue: TaskQueue, bulk: Callable[[Iterable[Task]], list[dict[str, Any]]]
) -> None:
    @app.get("/worker-admission/task-page")
    def page(
        after: str = Query("", max_length=256), repo: str | None = None
    ) -> list[dict[str, Any]]:
        lane = queue._canonical_repo(repo)
        repo_clause = " AND repo=?" if lane is not None else ""
        # Without ANALYZE, SQLite can prefer idx_tasks_status + a full sort.
        index = "idx_queued_finite_repo_id" if lane is not None else "idx_queued_finite_id"
        with queue._connect() as conn:
            rows = conn.execute(
                f"SELECT {_TASK_BULK_SELECT} FROM tasks INDEXED BY {index} WHERE status='queued' AND kind='finite' "
                f"AND id>?{repo_clause} ORDER BY id LIMIT ?",
                (after, lane, PAGE_SIZE) if lane is not None else (after, PAGE_SIZE),
            ).fetchall()
        return bulk(Task._from_row(row) for row in rows)

    @app.get("/tasks/dedup-history")
    def dedup_history(
        repo: str = Query(..., min_length=1, max_length=1024),
        dedup_key: str = Query(..., min_length=1, max_length=1024),
    ) -> list[dict[str, Any]]:
        lane = queue._canonical_repo(repo)
        key = dedup_key.strip()
        if lane is None or not key:
            return []
        with queue._connect() as conn:
            bound = conn.execute(
                "SELECT task_id, client_fingerprint FROM keyed_create_requests "
                "WHERE repo=? AND idem_key=?",
                (lane, key),
            ).fetchone()
            rows = conn.execute(
                f"SELECT {_TASK_BULK_SELECT} FROM tasks WHERE repo=? AND dedup_key=? "  # noqa: S608
                "ORDER BY EXISTS ("
                "SELECT 1 FROM keyed_create_requests kcr "
                "WHERE kcr.repo=tasks.repo AND kcr.idem_key=tasks.dedup_key "
                "AND kcr.task_id=tasks.id"
                ") DESC, created_at DESC LIMIT 20",
                (lane, key),
            ).fetchall()
        bound_id = str(bound["task_id"]) if bound is not None else None
        bound_fp = str(bound["client_fingerprint"] or "") if bound is not None else ""
        return [
            _attach_bound_fingerprint(row, bound_id, bound_fp)
            for row in bulk(Task._from_row(r) for r in rows)
        ]

    @app.post("/tasks/keyed-bind")
    def keyed_bind(body: KeyedBindRequest) -> dict[str, Any]:
        lane = queue._canonical_repo(body.repo)
        key = body.dedup_key.strip()
        if lane is None or not key:
            raise HTTPException(status_code=400, detail={"error": "invalid_repo_or_key"})
        with queue._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                rec = conn.execute(
                    "SELECT coord_fingerprint, client_fingerprint, task_id "
                    "FROM keyed_create_requests WHERE repo=? AND idem_key=?",
                    (lane, key),
                ).fetchone()
                if rec is not None:
                    bound_tid = str(rec["task_id"])
                    stored_fp = str(rec["client_fingerprint"] or "")
                    if bound_tid != body.task_id:
                        conn.execute("ROLLBACK")
                        raise HTTPException(
                            status_code=409,
                            detail={"error": "idempotency_key_conflict", "task_id": bound_tid},
                        )
                    t_row = conn.execute(
                        f"SELECT {_TASK_SELECT} FROM tasks WHERE id=?",  # noqa: S608
                        (bound_tid,),
                    ).fetchone()
                    if t_row is None:
                        conn.execute("ROLLBACK")
                        raise HTTPException(
                            status_code=409,
                            detail={"error": "idempotency_key_conflict", "task_id": bound_tid},
                        )
                    task_obj = Task._from_row(t_row)
                    ci = (
                        task_obj.creation_intent
                        if isinstance(task_obj.creation_intent, Mapping)
                        else {}
                    )
                    task_fp = str(ci.get("request_fingerprint") or "")
                    if stored_fp and task_fp and stored_fp != task_fp:
                        conn.execute("ROLLBACK")
                        raise HTTPException(
                            status_code=409,
                            detail={"error": "idempotency_key_conflict", "task_id": bound_tid},
                        )
                    auth_fp = stored_fp or task_fp
                    if (
                        auth_fp
                        and body.request_fingerprint
                        and auth_fp != body.request_fingerprint
                    ):
                        conn.execute("ROLLBACK")
                        raise HTTPException(
                            status_code=409,
                            detail={"error": "idempotency_key_conflict", "task_id": bound_tid},
                        )
                    eff_fp = auth_fp or body.request_fingerprint
                    if eff_fp and not stored_fp:
                        conn.execute(
                            "UPDATE keyed_create_requests SET client_fingerprint=? "
                            "WHERE repo=? AND idem_key=?",
                            (eff_fp, lane, key),
                        )
                    if eff_fp and not task_fp:
                        updated_ci = {**dict(ci), "request_fingerprint": eff_fp}
                        conn.execute(
                            "UPDATE tasks SET creation_intent=? WHERE id=?",
                            (json.dumps(updated_ci, sort_keys=True), bound_tid),
                        )
                    conn.execute("COMMIT")
                    return _attach_bound_fingerprint(bulk([task_obj])[0], bound_tid, eff_fp)
                t_row = conn.execute(
                    f"SELECT {_TASK_SELECT} FROM tasks WHERE id=? AND repo=? AND dedup_key=?",  # noqa: S608
                    (body.task_id, lane, key),
                ).fetchone()
                if t_row is None:
                    conn.execute("ROLLBACK")
                    raise HTTPException(
                        status_code=409,
                        detail={"error": "idempotency_key_conflict", "task_id": body.task_id},
                    )
                task_obj = Task._from_row(t_row)
                ci = (
                    task_obj.creation_intent
                    if isinstance(task_obj.creation_intent, Mapping)
                    else {}
                )
                ex_fp = str(ci.get("request_fingerprint") or "")
                if ex_fp and body.request_fingerprint and ex_fp != body.request_fingerprint:
                    conn.execute("ROLLBACK")
                    raise HTTPException(
                        status_code=409,
                        detail={"error": "idempotency_key_conflict", "task_id": task_obj.id},
                    )
                coord_fp = str(ci.get("coordinator_fingerprint") or "")
                eff_fp = ex_fp or body.request_fingerprint
                conn.execute(
                    "INSERT INTO keyed_create_requests "
                    "(repo, idem_key, coord_fingerprint, client_fingerprint, "
                    "task_id, accepted_at) VALUES (?,?,?,?,?,?)",
                    (lane, key, coord_fp, eff_fp, task_obj.id, queue._now(None)),
                )
                if eff_fp and not ex_fp:
                    updated_ci = {**dict(ci), "request_fingerprint": eff_fp}
                    conn.execute(
                        "UPDATE tasks SET creation_intent=? WHERE id=?",
                        (json.dumps(updated_ci, sort_keys=True), task_obj.id),
                    )
                conn.execute("COMMIT")
            except HTTPException:
                raise
            except Exception:
                conn.execute("ROLLBACK")
                raise
        return _attach_bound_fingerprint(bulk([task_obj])[0], task_obj.id, eff_fp)


def next_page(
    client: DispatchClient, repo: str | None, after: str
) -> tuple[list[dict[str, Any]], str]:
    result = client._unwrap(
        client._http.get(
            "/worker-admission/task-page",
            params={"after": after, **({"repo": repo} if repo is not None else {})},
        )
    )
    if not isinstance(result, list) or len(result) > PAGE_SIZE:
        raise DispatchError(502, "invalid admission candidate page")
    last = after
    for row in result:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("id"), str)
            or row["id"] <= last
            or (row.get("status") != "queued" or row.get("kind") != "finite")
        ):
            raise DispatchError(502, "invalid admission candidate or nonadvancing cursor")
        last = row["id"]
    return result, last if len(result) == PAGE_SIZE else ""
