"""Batched, hold-checked `agent-dispatch` steering for retained reviewer tasks."""

from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent_procutil import no_window_kwargs

from .master_federation import MasterUnavailableError

DispatchRunner = Callable[[list[str], float], subprocess.CompletedProcess[str]]
_LIST_LIMIT = 500


def _digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()


def _extract_last_candidate(
    existing_task: dict[str, Any],
    prior_steers: list[dict[str, Any]] | None,
) -> dict[str, str] | None:
    steers = prior_steers if prior_steers is not None else existing_task.get("steers")
    if isinstance(steers, list):
        for entry in reversed(steers):
            if not isinstance(entry, dict):
                continue
            raw_fields = entry.get("fields")
            if isinstance(raw_fields, str):
                try:
                    raw_fields = json.loads(raw_fields)
                except ValueError:
                    continue
            if not isinstance(raw_fields, dict):
                continue
            head = raw_fields.get("candidate_head")
            base = raw_fields.get("candidate_base")
            if isinstance(head, str) and isinstance(base, str) and head and base:
                return {"head": head, "base": base}
            if isinstance(raw_fields.get("payload_inline"), str):
                try:
                    parsed = json.loads(raw_fields["payload_inline"])
                except ValueError:
                    continue
                cand = parsed.get("candidate") if isinstance(parsed, dict) else None
                if (
                    isinstance(cand, dict)
                    and isinstance(cand.get("head"), str)
                    and isinstance(cand.get("base"), str)
                ):
                    return {"head": cand["head"], "base": cand["base"]}
    old_raw = existing_task.get("payload_inline")
    if isinstance(old_raw, str) and old_raw:
        try:
            old_payload = json.loads(old_raw)
        except ValueError:
            return None
        cand = old_payload.get("candidate") if isinstance(old_payload, dict) else None
        if (
            isinstance(cand, dict)
            and isinstance(cand.get("head"), str)
            and isinstance(cand.get("base"), str)
        ):
            return {"head": cand["head"], "base": cand["base"]}
    return None


def _last_steer_id(
    existing_task: dict[str, Any],
    prior_steers: list[dict[str, Any]] | None,
) -> int | str | None:
    steers = prior_steers if prior_steers is not None else existing_task.get("steers")
    if not isinstance(steers, list) or not steers:
        return None
    for entry in reversed(steers):
        if not isinstance(entry, dict):
            continue
        sid = entry.get("id")
        if (isinstance(sid, int) and not isinstance(sid, bool)) or (
            isinstance(sid, str) and bool(sid.strip())
        ):
            return sid
    return len(steers)


def build_retained_steer_request(
    task_spec: dict[str, Any],
    existing_task: dict[str, Any],
    *,
    prior_steers: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Build a deterministic, hold-checked steer request for a retained/suspended task."""
    if existing_task.get("hold_reason") is not None:
        return None
    revision = existing_task.get("steering_revision")
    if not isinstance(revision, str) or not revision.strip():
        return None
    new_payload = json.loads(str(task_spec.get("payload_inline") or "{}"))
    new_cand = new_payload.get("candidate")
    if not isinstance(new_cand, dict):
        return None
    if new_cand == _extract_last_candidate(existing_task, prior_steers):
        return None
    after_steer_id = _last_steer_id(existing_task, prior_steers)
    cause = new_payload.get("cause") if isinstance(new_payload.get("cause"), dict) else {}
    identity = (
        new_payload.get("identity") if isinstance(new_payload.get("identity"), dict) else {}
    )
    fields = {
        "action": str(new_payload.get("action") or "new_verdict"),
        "candidate_base": str(new_cand.get("base") or ""),
        "candidate_head": str(new_cand.get("head") or ""),
        "cause_event_id": str(cause.get("event_id") or ""),
        "pr_number": str(new_payload.get("pr_number") or ""),
        "reason": str(new_payload.get("reason") or "author_update"),
        "repo": str(identity.get("repo") or ""),
        "reviewer": str(new_payload.get("reviewer") or ""),
    }
    return {
        "task_id": existing_task["id"],
        "expected_revision": revision,
        "expected_status": existing_task.get("status"),
        "idempotency_key": "pr-steer:" + _digest(
            {
                "task_id": existing_task["id"],
                "expected_revision": revision,
                "after_steer_id": after_steer_id,
                "fields": fields,
            }
        ),
        "fields": fields,
        "wake": existing_task.get("status") == "suspended",
        "reason": fields["reason"],
        "candidate": new_cand,
    }


def _run_dispatch(argv: list[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - explicit validated absolute argv
        argv,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=timeout,
        **no_window_kwargs(),
    )


def _invoke_dispatch(
    invoke: DispatchRunner,
    argv: list[str],
    *,
    deadline: float,
    monotonic_clock: Callable[[], float],
) -> subprocess.CompletedProcess[str]:
    remaining = deadline - monotonic_clock()
    if remaining <= 0:
        raise MasterUnavailableError("retained_reviewer_steer_timeout")
    try:
        return invoke(argv, remaining)
    except (subprocess.TimeoutExpired, OSError):
        raise MasterUnavailableError("retained_reviewer_dispatch_timeout") from None


def _parse_json_list(raw: str) -> list[dict[str, Any]]:
    try:
        parsed = json.loads(raw)
    except ValueError:
        raise MasterUnavailableError("retained_reviewer_dispatch_invalid_json") from None
    if not isinstance(parsed, list):
        raise MasterUnavailableError("retained_reviewer_dispatch_invalid_json")
    return [row for row in parsed if isinstance(row, dict)]


def _normalize_updated_at(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return str(value) if math.isfinite(value) else None
    if isinstance(value, str):
        stripped = value.strip()
        return stripped if stripped else None
    return None


def _load_steer_cache(path: Path | None) -> dict[str, dict[str, Any]]:
    if path is None or path.is_symlink() or not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    loaded: dict[str, dict[str, Any]] = {}
    for k, v in raw.items():
        if (
            isinstance(k, str)
            and isinstance(v, dict)
            and isinstance(v.get("steering_revision"), str)
            and isinstance(v.get("candidate"), dict)
        ):
            norm_ts = _normalize_updated_at(v.get("updated_at"))
            if norm_ts is not None:
                loaded[k] = {
                    "steering_revision": v["steering_revision"],
                    "updated_at": norm_ts,
                    "candidate": v["candidate"],
                }
    return loaded


def _save_steer_cache(path: Path | None, cache: dict[str, dict[str, Any]]) -> None:
    if path is None or path.is_symlink():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(cache, sort_keys=True, separators=(",", ":"), allow_nan=False).encode(
        "utf-8"
    )
    fd, tmp_name = tempfile.mkstemp(prefix=".emitter-steer-", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if os.name == "posix":
            os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def steer_retained_tasks(
    tasks: list[dict[str, Any]],
    *,
    dispatch_command: Path,
    total_timeout_seconds: float = 30.0,
    runner: DispatchRunner | None = None,
    freshness_check: Callable[[], None] | None = None,
    monotonic_clock: Callable[[], float] = time.monotonic,
    state_path: Path | None = None,
) -> int:
    """Batch-discover suspended reviewer tasks and steer only changed candidates."""
    if not dispatch_command.is_absolute():
        raise MasterUnavailableError("invalid_dispatch_command")
    if (
        isinstance(total_timeout_seconds, bool)
        or not 0.5 <= float(total_timeout_seconds) <= 120.0
    ):
        raise MasterUnavailableError("invalid_dispatch_timeout")
    if state_path is not None and (not state_path.is_absolute() or state_path.is_symlink()):
        raise MasterUnavailableError("invalid_steer_state_path")
    if not tasks:
        return 0
    invoke = runner if runner is not None else _run_dispatch
    deadline = monotonic_clock() + float(total_timeout_seconds)
    cache = _load_steer_cache(state_path)
    cache_dirty = False

    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for task in tasks:
        dedup_key = str(task.get("dedup_key") or "")
        lane_repo = str(task.get("repo") or "")
        if not dedup_key or not lane_repo:
            continue
        labels = task.get("labels")
        label = str(labels[0]) if isinstance(labels, list) and labels else ""
        groups.setdefault((lane_repo, label), []).append(task)

    steered = 0
    for (lane_repo, label), group_tasks in groups.items():
        list_argv = [
            str(dispatch_command),
            "list",
            "--repo",
            lane_repo,
            "--status",
            "suspended",
            "--limit",
            str(_LIST_LIMIT),
        ]
        if label:
            list_argv.extend(["--label", label])
        list_proc = _invoke_dispatch(
            invoke, list_argv, deadline=deadline, monotonic_clock=monotonic_clock,
        )
        if list_proc.returncode != 0:
            raise MasterUnavailableError("retained_reviewer_dispatch_failed")
        rows = _parse_json_list(list_proc.stdout)
        by_key = {str(r.get("dedup_key")): r for r in rows if r.get("dedup_key")}
        truncated = len(rows) >= _LIST_LIMIT

        for task in group_tasks:
            dedup_key = str(task["dedup_key"])
            existing = by_key.get(dedup_key)
            if existing is None and truncated:
                lookup_proc = _invoke_dispatch(
                    invoke,
                    [
                        str(dispatch_command),
                        "lookup",
                        "--dedup-key",
                        dedup_key,
                        "--repo",
                        lane_repo,
                    ],
                    deadline=deadline,
                    monotonic_clock=monotonic_clock,
                )
                if lookup_proc.returncode != 0:
                    raise MasterUnavailableError("retained_reviewer_dispatch_failed")
                matches = _parse_json_list(lookup_proc.stdout)
                if len(matches) == 1:
                    existing = matches[0]
            if (
                not isinstance(existing, dict)
                or existing.get("status") != "suspended"
                or existing.get("hold_reason") is not None
                or existing.get("awaiting_steer")
            ):
                continue
            task_id = existing.get("id")
            list_revision = existing.get("steering_revision")
            if (
                not isinstance(task_id, str)
                or not task_id
                or not isinstance(list_revision, str)
                or not list_revision.strip()
            ):
                continue

            new_payload = json.loads(str(task.get("payload_inline") or "{}"))
            new_cand = new_payload.get("candidate")
            list_updated_at = _normalize_updated_at(existing.get("updated_at"))
            cached = cache.get(task_id)
            if (
                list_updated_at is not None
                and cached is not None
                and cached.get("steering_revision") == list_revision
                and cached.get("updated_at") == list_updated_at
                and cached.get("candidate") == new_cand
            ):
                continue

            prior_steers: list[dict[str, Any]] | None = None
            if isinstance(existing.get("steers"), list):
                prior_steers = existing["steers"]
            else:
                card_proc = _invoke_dispatch(
                    invoke,
                    [str(dispatch_command), "card", "show", task_id],
                    deadline=deadline,
                    monotonic_clock=monotonic_clock,
                )
                if card_proc.returncode != 0:
                    raise MasterUnavailableError("retained_reviewer_dispatch_failed")
                try:
                    card_doc = json.loads(card_proc.stdout)
                except ValueError:
                    raise MasterUnavailableError(
                        "retained_reviewer_dispatch_invalid_json"
                    ) from None
                if not isinstance(card_doc, dict):
                    raise MasterUnavailableError("retained_reviewer_dispatch_invalid_json")
                # Reject stale list rows if card/hold/owner revision moved between list and card.
                if (
                    card_doc.get("steering_revision") != list_revision
                    or card_doc.get("awaiting_steer")
                ):
                    continue
                if isinstance(card_doc.get("steers"), list):
                    prior_steers = card_doc["steers"]

            last_cand = _extract_last_candidate(existing, prior_steers)
            steer = build_retained_steer_request(task, existing, prior_steers=prior_steers)
            if steer is None:
                if list_updated_at is not None and isinstance(last_cand, dict):
                    cache[task_id] = {
                        "steering_revision": list_revision,
                        "updated_at": list_updated_at,
                        "candidate": last_cand,
                    }
                    cache_dirty = True
                continue
            if freshness_check is not None:
                freshness_check()
            fields: dict[str, str] = steer["fields"]
            head = fields["candidate_head"]
            submit_argv = [
                str(dispatch_command),
                "steer",
                "submit",
                str(steer["task_id"]),
                "--expected-status",
                "suspended",
                "--expected-revision",
                str(steer["expected_revision"]),
                "--idempotency-key",
                str(steer["idempotency_key"]),
            ]
            for fk, fv in sorted(fields.items()):
                submit_argv.extend(["--field", f"{fk}={fv}"])
            submit_argv.extend(
                ["--message", f"Updated PR candidate for re-review ({head[:12]})"]
            )
            submit_proc = _invoke_dispatch(
                invoke, submit_argv, deadline=deadline, monotonic_clock=monotonic_clock,
            )
            if submit_proc.returncode != 0:
                raise MasterUnavailableError("retained_reviewer_steer_failed")
            submitted_updated_at: str | None = None
            try:
                submit_doc = json.loads(submit_proc.stdout)
                if isinstance(submit_doc, dict):
                    task_obj = (
                        submit_doc["task"]
                        if isinstance(submit_doc.get("task"), dict)
                        else submit_doc
                    )
                    submitted_updated_at = _normalize_updated_at(task_obj.get("updated_at"))
            except ValueError:
                submitted_updated_at = None
            if submitted_updated_at is not None:
                cache[task_id] = {
                    "steering_revision": list_revision,
                    "updated_at": submitted_updated_at,
                    "candidate": steer["candidate"],
                }
                cache_dirty = True
            elif task_id in cache:
                del cache[task_id]
                cache_dirty = True
            steered += 1
    if cache_dirty:
        _save_steer_cache(state_path, cache)
    return steered
