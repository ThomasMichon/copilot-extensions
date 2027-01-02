"""Recognize durable exact-end states without requiring an outgoing report."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import ExitStack, closing
from pathlib import Path

from .core_v2.end_retirement import REGISTRY_RETIREMENT_ROWS, _decode, end_stop_scope
from .db_end_retirement import _HOLD_PATH, exact_end_operation_db, retirement_held_sql


def recoverable_retirement_state(
    database: Path, *, allow_deleting: bool = True, timeout: float = .15,
) -> bool:
    """Validate the retained state without rewriting, resolving, or replaying it."""
    deadline = time.monotonic() + timeout

    def expired() -> int:
        return int(time.monotonic() >= deadline)

    with ExitStack() as stack:
        def reader(path: Path) -> sqlite3.Connection:
            conn = stack.enter_context(closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=.02)))
            conn.set_progress_handler(expired, 256)
            conn.execute("BEGIN")
            return conn

        try:
            legacy = reader(database)
            held = dict(legacy.execute(
                f"SELECT s.id,json_extract(s.config_json,?) FROM sessions s WHERE {retirement_held_sql()}", (_HOLD_PATH,),
            ))
            has_guards = legacy.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='exact_end_legacy_guard'",
            ).fetchone()
            guards = {sid for sid, in legacy.execute("SELECT session_id FROM exact_end_legacy_guard")} if has_guards else set()
            if guards != held.keys():
                return False
            core_path = exact_end_operation_db(database)
            try:
                core_path.lstat()
            except FileNotFoundError:
                return not held and not expired()
            core = reader(core_path)
            matched = set()
            for sid, metadata in core.execute(f"SELECT session_id,metadata_json {REGISTRY_RETIREMENT_ROWS}"):
                _, fence = _decode(metadata)
                if (
                    fence is None or expired() or held.get(sid, fence.revision) != fence.revision
                    or (not allow_deleting and fence.phase == "deleting")
                ):
                    return False
                if sid in held:
                    matched.add(sid)
                if fence.receipt is not None:
                    scope, key = fence.receipt
                    if scope not in {end_stop_scope(sid, internal=False), end_stop_scope(sid, internal=True)}:
                        return False
                    operation = core.execute(
                        "SELECT status FROM v2_operations WHERE scope=? AND dedup_key=? AND kind='end-stop'",
                        (scope, key),
                    ).fetchone()
                    if operation is None or operation[0] not in ("pending", "succeeded"):
                        return False
                elif fence.phase == "stopping":
                    return False
            for scope, result in core.execute(
                "SELECT scope,result_json FROM v2_operations INDEXED BY idx_v2_end_stop_witness "
                "WHERE kind='end-stop' AND status='pending' AND result_json IS NOT NULL",
            ):
                payload = json.loads(result)
                if (
                    expired() or not scope.startswith(("session:", "unkeyed-end:")) or type(payload) is not dict
                    or not (type(payload.get("preparing")) is str
                            or type(payload.get("attempted")) is dict or "local_teardown" in payload)
                ):
                    return False
            return matched == held.keys() and not expired()
        except (OSError, sqlite3.Error, TypeError, ValueError):
            return False
