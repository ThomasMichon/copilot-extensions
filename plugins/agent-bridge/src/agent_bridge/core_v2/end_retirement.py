"""Durable V2 retirement fence understood by old and new transport readers."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .session_view import SessionRegistryStore

_FENCE = "exact_end_transport_fence"
_UNSUPPORTED_TARGET = {
    "type": "remote-acp",
    "remote_acp": {"unsupported_contract": "exact_end_retirement"},
}


def end_stop_scope(session_id: str, *, internal: bool) -> str:
    scope = f"session:{session_id}"
    return f"{scope}:unkeyed-end" if internal else scope


def decode_metadata(raw: str) -> tuple[dict[str, Any], str | None]:
    try:
        value = json.loads(raw)
    except ValueError:
        value = {}
    meta = value if isinstance(value, dict) else {}
    fence = meta.pop(_FENCE, None)
    if fence is None:
        return meta, None
    phase = fence["phase"]
    if phase not in ("stopping", "deleting") or meta.get("target") != _UNSUPPORTED_TARGET:
        raise ValueError("Invalid exact-end retirement fence")
    meta["target"] = fence["target"]
    return meta, phase


def persist_fence(store: SessionRegistryStore, session_id: str, phase: str | None) -> None:
    with store._lock:
        conn = store._conn
        previous_sync = int(conn.execute("PRAGMA synchronous").fetchone()[0])
        conn.execute("PRAGMA synchronous=FULL")
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT metadata_json FROM v2_sessions WHERE session_id=?", (session_id,),
            ).fetchone()
            if row is None:
                raise KeyError(session_id)
            meta, existing = decode_metadata(row[0])
            if existing != phase and existing != "deleting":
                if phase is not None:
                    # The prior runtime cannot construct a transport for this target.
                    meta[_FENCE] = {"phase": phase, "target": meta.get("target")}
                    meta["target"] = _UNSUPPORTED_TARGET
                conn.execute(
                    "UPDATE v2_sessions SET metadata_json=? WHERE session_id=?",
                    (json.dumps(meta, separators=(",", ":"), sort_keys=True), session_id),
                )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.execute(f"PRAGMA synchronous={previous_sync:d}")
