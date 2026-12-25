"""Authoritative same-repository, all-state head absence for local cancellation."""

from __future__ import annotations

from collections.abc import Mapping
import json
from typing import Any

from .base import ProviderError, run_cli

_KNOWN_TERMINAL_PAGE_LIMIT = 100


def _list_head_pulls(
    provider: Any, repo: str, head: str, *, api_base: str, token: str | None, per_page: int,
) -> list[Any]:
    owner, separator, name = repo.partition("/")
    if not owner or not separator or not name or "/" in name or not head:
        raise ProviderError("An exact repository and head are required to confirm absence.")
    host = provider.authority_endpoint(api_base)
    result = run_cli(
        [
            "gh", "api", "--hostname", host, f"repos/{repo}/pulls", "--method", "GET",
            "-f", "state=all", "-f", f"head={owner}:{head}", "-f", f"per_page={per_page}",
        ],
        env=provider._env(token, host=host),
    )
    if result.returncode:
        raise ProviderError(f"Cannot confirm PR-head absence: {result.stderr.strip()}")
    try:
        rows = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ProviderError("PR-head absence response is not JSON.") from exc
    if not isinstance(rows, list):
        raise ProviderError("PR-head absence response is not a list.")
    return rows


def confirm(
    provider: Any,
    repo: str,
    head: str,
    *,
    api_base: str = "",
    token: str | None = None,
    known_terminal: Mapping[int, str] | None = None,
) -> bool:
    """Return true only for an explicitly empty all-state response (or only tracked terminal siblings)."""
    if known_terminal:
        return confirm_only_known_terminal(
            provider, repo, head, known_terminal=known_terminal, api_base=api_base, token=token,
        )
    return _list_head_pulls(
        provider, repo, head, api_base=api_base, token=token, per_page=1,
    ) == []


def confirm_only_known_terminal(
    provider: Any,
    repo: str,
    head: str,
    *,
    known_terminal: Mapping[int, str],
    api_base: str = "",
    token: str | None = None,
) -> bool:
    """Return true only when every PR on ``head`` is an already-tracked terminal sibling."""
    if any(
        type(num) is not int or num <= 0 or expected not in ("merged", "closed")
        for num, expected in known_terminal.items()
    ):
        raise ProviderError("Known terminal PR associations must map positive integers to merged/closed.")
    rows = _list_head_pulls(
        provider, repo, head, api_base=api_base, token=token, per_page=_KNOWN_TERMINAL_PAGE_LIMIT,
    )
    if len(rows) >= _KNOWN_TERMINAL_PAGE_LIMIT:
        return False
    for row in rows:
        if not isinstance(row, dict):
            return False
        number = row.get("number")
        if type(number) is not int or number not in known_terminal:
            return False
        if str(row.get("state", "")).strip().lower() != "closed":
            return False
        if "merged_at" not in row:
            return False
        merged_at = row["merged_at"]
        expected_state = known_terminal[number]
        if expected_state == "merged":
            if not (isinstance(merged_at, str) and merged_at.strip()):
                return False
        elif merged_at is not None:
            return False
        base = row.get("base")
        base_repo = base.get("repo") if isinstance(base, dict) else None
        full_name = base_repo.get("full_name") if isinstance(base_repo, dict) else None
        if not isinstance(full_name, str) or full_name.casefold() != repo.casefold():
            return False
        head_obj = row.get("head")
        head_ref = head_obj.get("ref") if isinstance(head_obj, dict) else None
        if head_ref != head:
            return False
    return True
