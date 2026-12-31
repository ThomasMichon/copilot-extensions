"""Preferred machine-agent project from the current worktree's ownership."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from typing import TYPE_CHECKING, Any, cast

from .caller_session import caller_session_id_from_env, normalize_caller_session_id

if TYPE_CHECKING:
    from .worktree_head import HeadInfo

# Durable owner resolved by the worktree CLI in the caller's current directory.
_OWNER_REF = re.compile(
    r"^[^/\s#]+/(?P<project>[^/\s#]+)/(?P<worktree>[^/\s#]+)(?:#(?P<session>[^/\s#]+))?$"
)

# Bounded per-lookup ceiling for fail-closed caller custody verification.
# Healthy Windows Worktrees CLI cold launches can take 12-20 seconds; keep the
# check strictly bounded while accommodating slow local reads.
_CALLER_CUSTODY_TIMEOUT_S = 30.0
_TIMEOUT_ERROR_NAMES = frozenset({"TimeoutExpired", "TimeoutError"})


class CallerProjectContextError(ValueError):
    """A declared managed caller cannot prove its owning project."""

    def __init__(
        self,
        message: str,
        *,
        reason: str = "custody_unverified",
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.retryable = retryable


def _is_timeout_error(detail: str | None) -> bool:
    return detail in _TIMEOUT_ERROR_NAMES


def _custody_timeout_error(lookup: str) -> CallerProjectContextError:
    return CallerProjectContextError(
        f"Managed caller custody lookup timed out waiting for local "
        f"agent-worktrees ({lookup}); temporary local lookup timeout "
        "(not a binding mismatch). Notification was not admitted; "
        "retry before dispatch.",
        reason="custody_lookup_timeout",
        retryable=True,
    )


def _custody_lookup_error(lookup: str) -> CallerProjectContextError:
    return CallerProjectContextError(
        f"Managed caller custody lookup failed ({lookup}); "
        "notification was not admitted; rebind or retry before dispatch.",
        reason="custody_lookup_failed",
        retryable=False,
    )


def _probe_worktrees(cli: Any, key: str) -> tuple[str, str | None]:
    probe = cli._worktrees_get_probe
    if probe is getattr(cli, "_ORIGINAL_WORKTREES_GET_PROBE", None):
        return cast(tuple[str, str | None], probe(key, timeout=_CALLER_CUSTODY_TIMEOUT_S))
    return cast(tuple[str, str | None], probe(key))


def _caller_head(worktree_id: str, *, project: str) -> HeadInfo:
    """Read one exact project record, never the global head-session fallback."""
    from .agent_registry import _agent_worktrees_bin
    from .provider_process import run_captured
    from .worktree_head import HeadInfo

    unknown = HeadInfo(active=False)
    executable = _agent_worktrees_bin()
    if not executable:
        return unknown
    try:
        result = run_captured(
            [executable, "--project", project, "record",
             "--worktree-id", worktree_id, "--json"],
            timeout=_CALLER_CUSTODY_TIMEOUT_S,
        )
        if result.returncode != 0:
            return unknown
        payload = json.loads(result.stdout)
    except (subprocess.TimeoutExpired, TimeoutError) as exc:
        logging.getLogger(__name__).warning(
            "Worktree lookup failed (record): %s", type(exc).__name__,
        )
        raise _custody_timeout_error("record") from exc
    except (OSError, subprocess.SubprocessError, UnicodeError, RuntimeError, ValueError, TypeError):
        return unknown
    record = payload.get("worktree") if isinstance(payload, dict) and payload.get("ok") is True else None
    if (
        not isinstance(record, dict) or record.get("id") != worktree_id
        or record.get("repo") != project or "last_session_id" not in record
    ):
        return unknown
    head = record["last_session_id"]
    if head is not None and (not isinstance(head, str) or normalize_caller_session_id(head) != head):
        return unknown
    return HeadInfo(
        tracked=True, active=head is not None, occupied=head is not None, head_session=head,
    )


def _managed_env_present() -> bool:
    return (
        os.environ.get("COPILOT_AGENT_SESSION_ID") is not None
        or os.environ.get("AGENT_WORKTREES_OWNER_REF") is not None
    )


def owning_project() -> str | None:
    """Resolve the CWD's project and validate a native caller against its head."""
    from . import __main__ as cli

    use_probe = cli._worktrees_get is getattr(cli, "_ORIGINAL_WORKTREES_GET", None)
    owner_status: str | None = None
    owner_value: str | None = None
    if use_probe:
        owner_status, owner_value = _probe_worktrees(cli, "owner-ref")
        if owner_status == "error" and _managed_env_present():
            if _is_timeout_error(owner_value):
                raise _custody_timeout_error("owner-ref")
            raise _custody_lookup_error("owner-ref")
        raw_reference = owner_value if owner_status == "ok" else None
    else:
        raw_reference = cli._worktrees_get("owner-ref")
    if not raw_reference:
        if use_probe:
            dir_status, dir_value = _probe_worktrees(cli, "worktree-dir")
            if dir_status == "error" and (
                _managed_env_present()
                or (owner_status == "absent" and _is_timeout_error(dir_value))
            ):
                if _is_timeout_error(dir_value):
                    raise _custody_timeout_error("worktree-dir")
                raise _custody_lookup_error("worktree-dir")
            wt_dir = dir_value if dir_status == "ok" else None
        else:
            wt_dir = cli._worktrees_get("worktree-dir")
        if wt_dir:
            if owner_status == "error":
                if _is_timeout_error(owner_value):
                    raise _custody_timeout_error("owner-ref")
                raise _custody_lookup_error("owner-ref")
            raise CallerProjectContextError(
                "Managed caller has no resolved owner; rebind the worktree before dispatch."
            )
        return None
    reference = raw_reference.strip()
    match = _OWNER_REF.fullmatch(reference)
    if match is None:
        raise CallerProjectContextError(
            "Managed caller owner reference is malformed; rebind the worktree before dispatch."
        )
    session_id = caller_session_id_from_env()
    if not session_id and os.environ.get("COPILOT_AGENT_SESSION_ID") is not None:
        raise CallerProjectContextError(
            "Managed caller has an invalid native session identity; "
            "rebind the worktree before dispatch."
        )
    if session_id and match.group("worktree") != "@anchor":
        head = _caller_head(match.group("worktree"), project=match.group("project"))
        if not head.tracked or not head.active or head.head_session != session_id:
            raise CallerProjectContextError(
                "Managed caller is not the current worktree head; "
                "rebind the worktree before dispatch."
            )
    elif not session_id and match.group("session"):
        raise CallerProjectContextError(
            "Managed caller has an invalid native session identity; "
            "rebind the worktree before dispatch."
        )
    return match.group("project")
