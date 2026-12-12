"""Idempotent update-steering for deduplicated command-emitter tasks."""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..identity import canonicalize_remote

_UPDATE_STEER_KEYS = frozenset({"fields", "idempotency_key", "message", "sender", "wake"})
_STEERABLE_STATUSES = frozenset({"proposed", "queued", "claimed", "started", "suspended"})
_MAX_BASELINES = 2000
_BASELINES_FILENAME = "candidate_baselines.json"


def candidate_baselines_path(emitter_id: str) -> Path:
    """Durable per-emitter JSON map of ``task_id -> accepted logical candidate digest``."""
    from .emitter import receipts_path

    return receipts_path(emitter_id).with_name(_BASELINES_FILENAME)


def validate_update_steer(row: dict[str, Any], *, error_cls: type[ValueError]) -> None:
    """Validate optional ``update_steer`` block on an emitted JSON task spec."""
    steer = row.get("update_steer")
    if steer is None:
        return
    if not isinstance(steer, dict):
        raise error_cls("emitted task 'update_steer' must be a JSON object")
    extra = set(steer) - _UPDATE_STEER_KEYS
    if extra:
        raise error_cls(f"emitted task 'update_steer' has unknown key(s): {sorted(extra)}")
    if not isinstance(row.get("dedup_key"), str) or not row["dedup_key"].strip():
        raise error_cls("emitted task 'update_steer' requires a non-empty 'dedup_key'")
    if not isinstance(steer.get("fields"), dict):
        raise error_cls("emitted task 'update_steer.fields' must be a JSON object")
    idem = steer.get("idempotency_key")
    if not isinstance(idem, str) or not idem.strip():
        raise error_cls("emitted task 'update_steer.idempotency_key' must be a non-empty string")
    msg = steer.get("message")
    if msg is not None and not isinstance(msg, str):
        raise error_cls("emitted task 'update_steer.message' must be a string")
    sender = steer.get("sender")
    if sender is not None and (not isinstance(sender, str) or not sender.strip()):
        raise error_cls("emitted task 'update_steer.sender' must be a non-empty string")
    wake = steer.get("wake", True)
    if not isinstance(wake, bool):
        raise error_cls("emitted task 'update_steer.wake' must be a boolean")


def logical_candidate_digest(fields: Mapping[str, Any]) -> str:
    """Canonical digest of a task spec's logical candidate content (including ``payload_ref``)."""
    canonical = json.dumps(
        {
            "payload_inline": fields.get("payload_inline"),
            "payload_ref": fields.get("payload_ref"),
            "prompt": fields.get("prompt"),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _load_baselines_unlocked(path: Path) -> dict[str, str]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    return {
        str(k): str(v)
        for k, v in raw.items()
        if isinstance(k, str) and k and isinstance(v, str) and v
    }


def read_candidate_baseline(emitter_id: str, task_id: str) -> str | None:
    """Return the last accepted logical candidate digest for ``(emitter_id, task_id)``, if recorded."""
    from .emitter import locked_receipts_path

    with locked_receipts_path(emitter_id, name=_BASELINES_FILENAME) as path:
        return _load_baselines_unlocked(path).get(task_id)


def record_candidate_baseline(
    emitter_id: str,
    task_id: str,
    digest: str,
    *,
    max_entries: int = _MAX_BASELINES,
) -> None:
    """Atomically persist the accepted logical candidate digest for ``(emitter_id, task_id)``."""
    from .emitter import locked_receipts_path

    with locked_receipts_path(emitter_id, name=_BASELINES_FILENAME) as path:
        data = _load_baselines_unlocked(path)
        data.pop(task_id, None)
        data[task_id] = digest
        if len(data) > max_entries:
            overflow = len(data) - max_entries
            for stale_key in list(data)[:overflow]:
                data.pop(stale_key, None)
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".baselines.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(data, sort_keys=False, separators=(",", ":")))
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


def matches_emitter_scope(matched: Mapping[str, Any], fields: Mapping[str, Any]) -> bool:
    """True only when ``matched`` belongs to the emitter's exact ``(repo, source, origin_ref, dedup_key)``."""
    dedup_key = fields.get("dedup_key")
    if not isinstance(dedup_key, str) or not dedup_key or matched.get("dedup_key") != dedup_key:
        return False
    if matched.get("source") != fields["source"] or matched.get("origin_ref") != fields["origin_ref"]:
        return False
    raw_repo = fields.get("repo")
    expected_repo = canonicalize_remote(raw_repo) if isinstance(raw_repo, str) else raw_repo
    matched_repo = matched.get("repo")
    actual_repo = canonicalize_remote(matched_repo) if isinstance(matched_repo, str) else matched_repo
    return bool(actual_repo == expected_repo)


def _client_endpoint_key(client: Any) -> object:
    for attr in ("url", "_url", "base_url"):
        val = getattr(client, attr, None)
        if isinstance(val, str) and val:
            return val
    return id(client)


def _require_update_steer_capability(client: Any, *, error_cls: type[ValueError]) -> None:
    """Verify affirmative coordinator support, cached per active coordinator endpoint."""
    endpoint_key = _client_endpoint_key(client)
    cached = getattr(client, "_emitter_update_steer_cap_cache", None)
    if cached == (endpoint_key, True):
        return
    health_fn = getattr(client, "health", None)
    if not callable(health_fn):
        raise error_cls(
            "emitter task author lacks health() capability probe; "
            "refusing emitter update_steer without explicit steer_idempotency_key support"
        )
    health_data = health_fn()
    if not (
        isinstance(health_data, dict)
        and health_data.get("steer_idempotency_key") is True
        and health_data.get("emitter_update_steer") == 1
    ):
        raise error_cls(
            "coordinator does not advertise steer_idempotency_key and emitter_update_steer; "
            "refusing emitter update_steer"
        )
    try:
        setattr(client, "_emitter_update_steer_cap_cache", (endpoint_key, True))
    except (AttributeError, TypeError):
        pass


def maybe_apply_update_steer(
    client: Any,
    spec: Mapping[str, Any],
    *,
    fields: Mapping[str, Any],
    matched: dict[str, Any],
    update_steer: Mapping[str, Any] | None,
    error_cls: type[ValueError],
) -> dict[str, Any]:
    """Track logical candidate baselines and idempotently steer explicit dedup hits when changed."""
    if update_steer is None:
        return matched
    if spec.get("managed_producer") is not None:
        raise error_cls("update_steer is not supported for managed_producer emitters")
    task_id = matched.get("id")
    if not isinstance(task_id, str) or not task_id:
        return matched
    emitter_id = str(spec["id"])
    digest = logical_candidate_digest(fields)
    disposition = matched.get("create_disposition")
    if disposition == "created":
        record_candidate_baseline(emitter_id, task_id, digest)
        return matched
    if disposition != "deduplicated":
        return matched
    if matched.get("status") not in _STEERABLE_STATUSES:
        return matched
    if matched.get("awaiting_steer"):
        return matched
    if not matches_emitter_scope(matched, fields):
        return matched
    baseline = read_candidate_baseline(emitter_id, task_id)
    if baseline is not None:
        if baseline == digest:
            return matched
    elif logical_candidate_digest(matched) == digest:
        record_candidate_baseline(emitter_id, task_id, digest)
        return matched
    steer_fn = getattr(client, "steer", None)
    if not callable(steer_fn):
        raise error_cls("emitter task author does not support update_steer")
    _require_update_steer_capability(client, error_cls=error_cls)
    steer_kwargs: dict[str, Any] = {
        "fields": update_steer["fields"],
        "sender": update_steer.get("sender") or f"emitter:{emitter_id}",
        "wake": bool(update_steer.get("wake", True)),
        "message": update_steer.get("message"),
        "idempotency_key": str(update_steer["idempotency_key"]).strip(),
    }
    params = inspect.signature(steer_fn).parameters
    if "reject_awaiting_steer" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    ):
        steer_kwargs["reject_awaiting_steer"] = True
    steered = steer_fn(task_id, **steer_kwargs)
    if not isinstance(steered, dict):
        raise error_cls("emitter update_steer returned a non-object task response")
    record_candidate_baseline(emitter_id, task_id, digest)
    return steered
