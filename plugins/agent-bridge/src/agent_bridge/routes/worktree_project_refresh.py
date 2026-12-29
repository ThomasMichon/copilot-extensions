"""Project-wide current-roster refresh helpers and receipt validation."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable, Coroutine
from typing import Any, TypeVar, cast

PROJECT_REFRESH_UNSUPPORTED_TTL_SECONDS = 300.0
_HEX_CHARS = frozenset("0123456789abcdef")
_Row = TypeVar("_Row")


def is_project_refresh_unsupported(
    stderr: str,
    *,
    is_option_unsupported: Callable[[str, str], bool],
) -> bool:
    """An older Worktrees source lacks project-wide ``--current --refresh``."""
    return (
        is_option_unsupported(stderr, "--refresh")
        or "--refresh requires --worktree-id" in (stderr or "")
        or "worktrees-project-refresh-v1" in (stderr or "")
    )


def is_unacknowledged_current_roster(raw: str) -> bool:
    """Whether *raw* is a current-roster-v1 envelope without a project_refresh receipt."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return False
    return (
        isinstance(data, dict)
        and type(data.get("contract_version")) is int
        and data["contract_version"] == 1
        and isinstance(data.get("projection"), dict)
        and "project_refresh" not in data
    )


def current_roster_generation(raw: str) -> str | None:
    """Return ``projection.generation`` from a current-roster-v1 document, if present."""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict) or data.get("contract_version") != 1:
        return None
    projection = data.get("projection")
    if isinstance(projection, dict):
        gen = projection.get("generation")
        if isinstance(gen, str) and gen:
            return gen
    return None


def project_refresh_suppressed(
    unsupported: dict[str, tuple[str | None, float]],
    agent_name: str,
    observed_gen: str | None,
) -> bool:
    """Return whether a cached negative verdict still applies for *observed_gen*."""
    entry = unsupported.get(agent_name)
    if entry is None:
        return False
    recorded_gen, recorded_at = entry
    if (time.monotonic() - recorded_at) >= PROJECT_REFRESH_UNSUPPORTED_TTL_SECONDS or (
        observed_gen is not None and recorded_gen != observed_gen
    ):
        unsupported.pop(agent_name, None)
        return False
    return True


def failed_command_error_text(stdout: bytes, stderr_text: str) -> str:
    """Preserve bounded JSON error details from stdout even if stderr has warnings."""
    if not stdout:
        return stderr_text
    raw_out = stdout[:8192].decode(errors="replace").strip()
    try:
        payload = json.loads(raw_out)
    except json.JSONDecodeError:
        return stderr_text
    if isinstance(payload, dict):
        error_val = payload.get("error")
        if isinstance(error_val, str) and error_val.strip():
            bounded = error_val[:4096]
            if not stderr_text.strip():
                return bounded
            if bounded not in stderr_text:
                return f"{stderr_text.rstrip()}\n{bounded}"
    return stderr_text


def validate_project_refresh_receipt(
    data: dict[str, Any],
    projection: dict[str, Any],
    *,
    error_cls: type[Exception],
) -> float:
    """Validate ``project_refresh`` receipt and return its bounded ``wait_s``."""
    receipt = data["project_refresh"]
    proj_gen = projection.get("generation")
    proj_rev = projection.get("revision")
    req_id = receipt.get("request_id") if isinstance(receipt, dict) else None
    raw_wait = receipt.get("wait_s") if isinstance(receipt, dict) else None
    if (
        data.get("ok") is not True
        or not isinstance(receipt, dict)
        or not isinstance(req_id, str)
        or len(req_id) != 32
        or any(c not in _HEX_CHARS for c in req_id)
        or not isinstance(proj_gen, str)
        or not proj_gen
        or receipt.get("generation") != proj_gen
        or type(proj_rev) is not int
        or type(receipt.get("revision")) is not int
        or not (1 <= receipt["revision"] <= proj_rev)
        or (
            raw_wait is not None
            and (
                type(raw_wait) not in (int, float)
                or not math.isfinite(cast(float, raw_wait))
                or cast(float, raw_wait) < 0
            )
        )
    ):
        raise error_cls("source-malformed")
    return 0.0 if raw_wait is None else float(cast(float, raw_wait))


async def run_project_refresh_source(
    run_cmd: Callable[..., Coroutine[Any, Any, tuple[str | None, str]]],
    observe: Callable[[str], list[_Row]],
    *,
    timeout: float,
    on_unsupported: Callable[[], None],
    on_supported: Callable[[], None],
    is_unsupported: Callable[[str], bool],
    error_cls: type[Exception],
) -> tuple[str, list[_Row]]:
    """Invoke ``list --json --current --refresh`` and classify capability support."""
    proj_raw, proj_stderr = await run_cmd(
        ["list", "--json", "--current", "--refresh"], timeout=timeout,
    )
    if proj_raw is None:
        if is_unsupported(proj_stderr):
            on_unsupported()
            raise error_cls("source-refresh-unsupported")
        raise error_cls("source-read-failed")
    try:
        observed = observe(proj_raw)
    except Exception as err:
        if isinstance(err, error_cls) and str(err) == "source-refresh-unsupported":
            on_unsupported()
        raise
    on_supported()
    return proj_raw, observed
