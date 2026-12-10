"""Concrete ``WorkspaceAuthority`` adapter delegating strictly to ``agent-worktrees``.

All workspace allocation, creation-key idempotency, and deletion-safety /
obligation / unmerged-work checks remain solely with ``agent-worktrees``.
``agent-dispatch`` never deletes directories or bypasses finalization gates.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Sequence
from typing import Any

from agent_dispatch.procutil import (
    agent_worktrees_environment,
    agent_worktrees_launch_prefix,
    no_window_kwargs,
)

_DEFAULT_TIMEOUT_S = 60.0

CommandRunner = Callable[[Sequence[str], float], subprocess.CompletedProcess[str]]


class WorkspaceAdapterError(RuntimeError):
    """Raised when ``agent-worktrees`` is unavailable or fails an allocation/lookup."""


def _default_runner(argv: Sequence[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- fixed argv resolved via agent_worktrees_launch_prefix
        list(argv),
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        env=agent_worktrees_environment(),
        **no_window_kwargs(),
    )


def _extract_last_json_object(text: str) -> dict[str, Any] | None:
    """Parse the trailing JSON object emitted by ``agent-worktrees --json``."""
    stripped = text.strip()
    if not stripped:
        return None
    try:
        direct = json.loads(stripped)
        if isinstance(direct, dict):
            return direct
    except ValueError:
        pass
    decoder = json.JSONDecoder()
    for idx, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            val, end = decoder.raw_decode(text[idx:])
        except ValueError:
            continue
        if isinstance(val, dict) and not text[idx + end :].strip():
            return val
    return None


class WorktreesWorkspaceAuthority:
    """Concrete ``WorkspaceAuthority`` shelling out to ``agent-worktrees``."""

    def __init__(
        self,
        *,
        launch_prefix: Sequence[str] | None = None,
        runner: CommandRunner | None = None,
        timeout_s: float = _DEFAULT_TIMEOUT_S,
        no_pair: bool = True,
    ) -> None:
        self._explicit_prefix = list(launch_prefix) if launch_prefix is not None else None
        self._runner = runner or _default_runner
        self._timeout_s = max(5.0, float(timeout_s))
        self._no_pair = bool(no_pair)

    def _prefix(self) -> list[str]:
        if self._explicit_prefix is not None:
            return list(self._explicit_prefix)
        resolved = agent_worktrees_launch_prefix()
        if not resolved:
            raise WorkspaceAdapterError("agent-worktrees CLI is not available on this host")
        return list(resolved)

    def ensure_workspace(self, *, repo: str, task_id: str, dedup_key: str) -> str:
        """Allocate or reuse a worktree idempotently via ``agent-worktrees --creation-key``."""
        if not repo or not repo.strip():
            raise ValueError("repo must be a non-empty string")
        argv = [
            *self._prefix(),
            "-p",
            repo,
            "create",
            "--creation-key",
            dedup_key,
            "--json",
        ]
        if self._no_pair:
            argv.append("--no-pair")
        res = self._runner(argv, self._timeout_s)
        payload = _extract_last_json_object(res.stdout or "")
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()
            raise WorkspaceAdapterError(
                f"agent-worktrees create failed for repo={repo!r} task={task_id!r} "
                f"(rc={res.returncode}): {detail}"
            )
        wt_id = _extract_worktree_id(payload)
        if not wt_id:
            raise WorkspaceAdapterError(
                f"agent-worktrees create returned no worktree id for repo={repo!r} task={task_id!r}"
            )
        return wt_id

    def release_workspace(self, worktree_id: str, *, task_id: str) -> bool:
        """Request ordinary safe finalization through ``agent-worktrees finalize``.

        Never passes ``--abandon`` or deletes directories directly: if
        ``agent-worktrees`` refuses due to unmerged work, open PRs, or active
        obligations, returns ``False`` so the cleanup record is retained.
        """
        argv = [
            *self._prefix(),
            "finalize",
            "--worktree-id",
            worktree_id,
            "--dispatch-task-id",
            task_id,
            "--json",
        ]
        res = self._runner(argv, self._timeout_s)
        payload = _extract_last_json_object(res.stdout or "")
        if res.returncode == 0:
            if payload is None:
                return True
            if payload.get("success") is True or payload.get("status") in {
                "finalized",
                "cleaned",
                "removed",
            }:
                return True
        combined = f"{res.stdout or ''}\n{res.stderr or ''}".lower()
        if "not found" in combined or "already finalized" in combined:
            return True
        if isinstance(payload, dict) and payload.get("error") in {
            "not_found",
            "worktree_not_found",
            "already_finalized",
        }:
            return True
        return False

    def release_workspace_by_dedup_key(self, dedup_key: str, *, task_id: str) -> bool:
        """Locate any worktree created with ``creation_key == dedup_key`` and finalize it safely."""
        argv = [*self._prefix(), "list", "--json", "--fresh"]
        res = self._runner(argv, self._timeout_s)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()
            raise WorkspaceAdapterError(
                f"agent-worktrees list failed while reconciling {dedup_key!r} "
                f"(rc={res.returncode}): {detail}"
            )
        payload = _extract_last_json_object(res.stdout or "")
        worktrees = payload.get("worktrees") if isinstance(payload, dict) else None
        if not isinstance(worktrees, list):
            raise WorkspaceAdapterError("agent-worktrees list returned no worktrees array")
        all_released = True
        for row in worktrees:
            if not isinstance(row, dict):
                continue
            row_key = row.get("creation_key")
            if not isinstance(row_key, str):
                meta = row.get("metadata")
                row_key = meta.get("creation_key") if isinstance(meta, dict) else None
            if row_key != dedup_key:
                continue
            status = str(row.get("status") or "").lower()
            if status in {"finalized", "cleaned", "removed"}:
                continue
            wt_id = str(row.get("id") or "")
            if wt_id and not self.release_workspace(wt_id, task_id=task_id):
                all_released = False
        return all_released


def _extract_worktree_id(payload: dict[str, Any] | None) -> str | None:
    if not isinstance(payload, dict):
        return None
    wt = payload.get("worktree")
    if isinstance(wt, dict) and isinstance(wt.get("id"), str) and wt["id"].strip():
        return str(wt["id"]).strip()
    if isinstance(payload.get("id"), str) and payload["id"].strip():
        return str(payload["id"]).strip()
    if isinstance(payload.get("worktree_id"), str) and payload["worktree_id"].strip():
        return str(payload["worktree_id"]).strip()
    return None
