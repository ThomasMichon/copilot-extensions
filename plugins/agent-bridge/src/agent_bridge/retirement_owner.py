"""Attribute exact-end custody before signaling a different central generation."""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import TYPE_CHECKING

from agent_procutil import _daemon_instance_identity

from .core_v2.end_retirement import REGISTRY_RETIREMENT_ROWS, _decode, end_stop_scope
from .db_end_retirement import _HOLD_PATH, exact_end_operation_db, retirement_held_sql
from .retirement_store import same_retirement_store

if TYPE_CHECKING:
    from zdd.routing import Endpoint

log = logging.getLogger(__name__)

def _preparer_is_owner(preparer: object, pid: int, native_birth: str) -> bool:
    parts = native_birth.split(":")
    if len(parts) != 4:
        return False
    platform, boot, namespace, ticks = parts
    return (
        platform == "linux" and ticks.isdecimal() and namespace.isdecimal()
        and type(preparer) is dict and preparer.keys() == {"pid", "ticks", "boot", "pidns"}
        and type(preparer["pid"]) is int and preparer["pid"] == pid
        and type(preparer["ticks"]) is int and preparer["ticks"] == int(ticks)
        and preparer["boot"] == boot and preparer["pidns"] == f"pid:[{namespace}]"
    )


def holds_belong_to_successor(legacy: sqlite3.Connection, path: Path, successor: Endpoint) -> bool:
    """Prove every hold is backed by the pinned successor's exact preparation.

    Called only while the caller owns the legacy writer slot and routing lock.
    Orphaned guards, malformed rows and unqualified process domains all block.
    """
    pid = successor.pid
    if pid is None or not same_retirement_store(path, successor):
        log.debug("Successor retirement ownership has no matching store")
        return False
    try:
        native_birth = _daemon_instance_identity.birth_identity(pid)
        held = dict(legacy.execute(
            f"SELECT s.id,json_extract(s.config_json,?) FROM sessions s WHERE {retirement_held_sql()}",
            (_HOLD_PATH,),
        ))
        if legacy.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='exact_end_legacy_guard'",
        ).fetchone() is not None and any(
            sid not in held for sid, in legacy.execute("SELECT session_id FROM exact_end_legacy_guard")
        ):
            log.debug("Successor retirement ownership has an unpaired legacy guard")
            return False
        uri = exact_end_operation_db(path).absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=.05)) as core:
            core.execute("BEGIN")
            if any(sid not in held for sid, in core.execute(f"SELECT session_id {REGISTRY_RETIREMENT_ROWS}")):
                log.debug("Successor retirement ownership has an unpaired registry fence")
                return False
            pending: set[tuple[str, str]] = set()
            for scope, key, payload in core.execute(
                "SELECT scope,dedup_key,result_json FROM v2_operations "
                "WHERE kind='end-stop' AND status='pending' AND result_json IS NOT NULL",
            ):
                value = json.loads(payload)
                if type(value) is not dict or not _preparer_is_owner(value.get("preparer"), pid, native_birth):
                    log.debug("Successor retirement ownership has an unqualified pending preparer")
                    return False
                pending.add((scope, key))
            matched: set[tuple[str, str]] = set()
            for sid, revision in held.items():
                row = core.execute("SELECT metadata_json FROM v2_sessions WHERE session_id=?", (sid,)).fetchone()
                if row is None:
                    log.debug("Successor retirement ownership has a missing registry row")
                    return False
                _, fence = _decode(row[0])
                if (
                    fence is None or fence.revision != revision or fence.receipt is None
                    or fence.receipt not in pending or fence.receipt in matched or fence.receipt[0] not in (
                        end_stop_scope(sid, internal=False), end_stop_scope(sid, internal=True),
                    )
                ):
                    log.debug("Successor retirement ownership has an unpaired registry fence")
                    return False
                matched.add(fence.receipt)
            if not matched or matched != pending:
                log.debug("Successor retirement ownership has an unpaired pending preparation")
                return False
        return _daemon_instance_identity.birth_identity(pid) == native_birth
    except (OSError, sqlite3.Error, ValueError, RuntimeError, TypeError) as exc:
        log.debug("Successor retirement ownership deferred (%s)", type(exc).__name__)
        return False
