"""Recognize durable exact-end states without requiring an outgoing report."""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import ExitStack, closing
from pathlib import Path

from .core_v2.end_retirement import REGISTRY_RETIREMENT_ROWS, _decode, end_stop_scope, recorded_stop_registration
from .core_v2.operations import end_binding_scope, payload_hash
from .core_v2.transports import TransportUnavailableError
from .db_end_retirement import _HOLD_PATH, exact_end_operation_db, retirement_held_sql


def _bound_local_absence(core: sqlite3.Connection, sid: str, scope: str, key: str, target: str) -> bool:
    binding = core.execute(
        "SELECT result_json,payload_hash FROM v2_operations WHERE scope=? AND dedup_key=? "
        "AND kind='end-target' AND status='succeeded'",
        (end_binding_scope(scope), key),
    ).fetchone()
    session = core.execute(
        "SELECT s.created_at,s.launch_id,s.state,s.background_recovery_enabled,l.launch_id "
        "FROM v2_sessions s LEFT JOIN v2_launch_lineage l USING (session_id) WHERE s.session_id=?",
        (sid,),
    ).fetchone()
    if binding is None or session is None:
        return False
    expected = json.loads(binding[0])
    if type(expected) is not dict or set(expected) != {"launch_id", "lineage", "created_at"}:
        return False
    launch = expected["launch_id"]
    return (
        (launch is None or (type(launch) is str and bool(launch)))
        and expected["created_at"] == session[0]
        and expected["lineage"] == session[4]
        and (launch == session[1] or (session[1] is None and session[2] == "stopped" and not session[3]))
        and payload_hash(expected) == binding[1]
        and payload_hash({"launch_id": launch}) == target
    )


def recoverable_retirement_state(
    database: Path, *, predecessor_exited: bool = True, timeout: float = .15,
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
                    or (not predecessor_exited and fence.phase == "deleting")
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
            for scope, key, target, result in core.execute(
                "SELECT scope,dedup_key,payload_hash,result_json FROM v2_operations INDEXED BY idx_v2_end_stop_witness "
                "WHERE kind='end-stop' AND status='pending' AND result_json IS NOT NULL",
            ):
                payload = json.loads(result)
                kind, _, sid = scope.partition(":")
                if (
                    expired() or kind not in {"session", "unkeyed-end"} or not sid or type(payload) is not dict
                    or ("attempted" in payload and "local_teardown" in payload)
                ):
                    return False
                if "attempted" in payload or "local_teardown" in payload:
                    evidence = payload["attempted"] if "attempted" in payload else payload["local_teardown"]
                    if evidence is None and "local_teardown" in payload:
                        if not _bound_local_absence(core, sid, scope, key, target):
                            return False
                        continue
                    launch_id = evidence.get("launch_id") if isinstance(evidence, dict) else None
                    recorded_stop_registration(evidence, sid, launch_id)
                    if payload_hash({"launch_id": launch_id}) != target:
                        return False
                elif not predecessor_exited or type(preparer := payload.get("preparing")) is not str or not preparer:
                    return False
            return matched == held.keys() and not expired()
        except (OSError, sqlite3.Error, TypeError, ValueError, TransportUnavailableError):
            return False
