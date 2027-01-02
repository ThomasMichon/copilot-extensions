"""Concrete ``WorkspaceAuthority`` adapter delegating strictly to ``agent-worktrees``.

All workspace allocation, creation-key idempotency, and deletion-safety /
obligation / unmerged-work checks remain solely with ``agent-worktrees``.
``agent-dispatch`` never deletes directories or bypasses finalization gates.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
from collections.abc import Callable, Sequence
from typing import Any

from agent_dispatch.procutil import (
    agent_worktrees_environment,
    agent_worktrees_launch_prefix,
    run_background_capture,
)
from .worktree_adapter_lifecycle import (
    _WorktreesLifecycleMixin,
    _extract_record_machine,
    _parse_qualified_pair_ref,
)

_DEFAULT_TIMEOUT_S = 60.0
_RECONCILE_TIMEOUT_S = 15.0
_CREATE_TIMEOUT_S = 180.0
_RELEASE_TIMEOUT_S = 180.0
_CAPABILITY_CACHE_TTL_S = 60.0
_CAPABILITY_FAILURE_COOLDOWN_S = 15.0


def _runtime_generation_key(prefix: Sequence[str]) -> tuple[Any, ...]:
    """Identify the currently selected agent-worktrees runtime generation for capability caching."""
    tokens = tuple(prefix)
    if not tokens:
        return (tokens, None, None, None)
    exe = tokens[0]
    resolved = exe if os.path.isabs(exe) else (shutil.which(exe) or exe)
    try:
        real = os.path.realpath(resolved)
        st = os.stat(real)
        return (tokens, real, st.st_mtime_ns, st.st_size)
    except OSError:
        return (tokens, resolved, None, None)

CommandRunner = Callable[[Sequence[str], float], subprocess.CompletedProcess[str]]


class WorkspaceAdapterError(RuntimeError):
    """Raised when ``agent-worktrees`` is unavailable or fails an allocation/lookup."""


class WorkspaceCreationPendingError(WorkspaceAdapterError):
    """Raised when a keyed creation is still pending or interrupted after reconciliation."""

    def __init__(self, message: str, *, worktree_id: str | None = None) -> None:
        super().__init__(message)
        self.worktree_id = worktree_id
        self.creation_status = "pending"


class WorkspaceCreationTerminalError(WorkspaceAdapterError):
    """Raised when a keyed creation's original allocation is permanently terminal."""

    def __init__(self, message: str, *, worktree_id: str | None = None) -> None:
        super().__init__(message)
        self.worktree_id = worktree_id
        self.creation_status = "terminal"


def _default_runner(argv: Sequence[str], timeout_s: float) -> subprocess.CompletedProcess[str]:
    result = run_background_capture(
        list(argv),
        timeout=timeout_s,
        env=agent_worktrees_environment(),
    )
    if result is None:
        cmd_label = str(argv[0]) if argv else "agent-worktrees"
        raise WorkspaceAdapterError(
            f"{cmd_label} command timed out after {timeout_s:.1f}s"
        )
    return result


def _extract_last_json_object(text: str) -> dict[str, Any] | None:
    """Parse the last top-level JSON object emitted by ``agent-worktrees --json``."""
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
    fallback: dict[str, Any] | None = None
    idx = 0
    length = len(text)
    while idx < length:
        if text[idx] != "{":
            idx += 1
            continue
        try:
            val, end = decoder.raw_decode(text[idx:])
        except ValueError:
            idx += 1
            continue
        if isinstance(val, dict):
            if not text[idx + end :].strip():
                return val
            fallback = val
        # Advance past the entire decoded top-level object so nested dicts never overwrite it.
        idx += max(1, end)
    return fallback


_DEDUP_ATTEMPT_RE = re.compile(r":attempt:(\d+)$")


def _attempt_from_dedup_key(dedup_key: str) -> int:
    match = _DEDUP_ATTEMPT_RE.search(dedup_key.strip())
    if match is not None:
        val = int(match.group(1))
        if val >= 1:
            return val
    return 1


KeyedLookup = Callable[[str, str], str | None]


_BRACKETED_IPV6_RE = re.compile(
    r"^(?:[^/@]*@)?\[([^\]]+)\]([:/])(.+)$"
)


_DEFAULT_SCHEME_PORTS: dict[str, int] = {
    "http": 80,
    "https": 443,
    "ssh": 22,
    "git": 9418,
}


def _normalize_remote_authority_and_slug(
    remote: str,
) -> tuple[str | None, int | None, str | None]:
    """Extract normalized ``(host, port, full/repo/path)`` from a remote URL or host-qualified slug.

    Explicit ports (and scheme default ports) are preserved on scheme-qualified
    URIs so distinct Git endpoints on different ports never collide. In
    scheme-less SCP syntax (``git@host:123/team/repo`` or
    ``git@[2001:db8::1]:123/team/repo``), everything after ``:`` is the
    repository path so numeric namespaces are never mistaken for ports.
    """
    raw = remote.strip().rstrip("/")
    if not raw:
        return None, None, None
    if raw.endswith(".git"):
        raw = raw[:-4]
    if "://" in raw:
        try:
            parsed = urllib.parse.urlsplit(raw)
            port = parsed.port
        except ValueError:
            return None, None, None
        host = parsed.hostname.lower() if parsed.hostname else None
        if port is None:
            port = _DEFAULT_SCHEME_PORTS.get((parsed.scheme or "").lower())
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) >= 2:
            return host, port, "/".join(parts).lower()
        return host, port, None
    ipv6_match = _BRACKETED_IPV6_RE.match(raw)
    if ipv6_match is not None:
        host = ipv6_match.group(1).strip().lower() or None
        parts = [p for p in ipv6_match.group(3).strip("/").split("/") if p]
        if len(parts) >= 2:
            return host, None, "/".join(parts).lower()
        return host, None, None
    first_seg, sep, rest_slash = raw.partition("/")
    if ":" in first_seg and first_seg.count(":") == 1:
        host_raw, after_colon = first_seg.split(":", 1)
        host = host_raw.rsplit("@", 1)[-1].strip().lower() or None
        path_part = f"{after_colon}/{rest_slash}" if sep else after_colon
        parts = [p for p in path_part.strip("/").split("/") if p]
        if len(parts) >= 2:
            return host, None, "/".join(parts).lower()
        return host, None, None
    parts = [p for p in raw.strip("/").split("/") if p]
    if len(parts) == 2:
        return None, None, f"{parts[0]}/{parts[1]}".lower()
    if len(parts) >= 3:
        host = parts[0].rsplit("@", 1)[-1].strip().lower() or None
        return host, None, "/".join(parts[1:]).lower()
    return None, None, None


def _normalize_remote_slug(remote: str) -> str | None:
    """Extract normalized repository path from a git remote URL, or ``None``."""
    return _normalize_remote_authority_and_slug(remote)[2]


class WorktreesWorkspaceAuthority(_WorktreesLifecycleMixin):
    """Concrete ``WorkspaceAuthority`` shelling out to ``agent-worktrees``."""

    def __init__(
        self,
        *,
        launch_prefix: Sequence[str] | None = None,
        runner: CommandRunner | None = None,
        timeout_s: float = _DEFAULT_TIMEOUT_S,
        create_timeout_s: float | None = None,
        release_timeout_s: float | None = None,
        reconcile_timeout_s: float | None = None,
        no_pair: bool = True,
        default_project: str | None = None,
        project_map: dict[str, str] | None = None,
        keyed_lookup: KeyedLookup | None = None,
        owner_ref: str | None = None,
        supervisor_id: str | None = None,
        driver: str = "core-v2",
        interface: str = "acp",
        capability_cache_ttl_s: float = _CAPABILITY_CACHE_TTL_S,
        capability_failure_cooldown_s: float = _CAPABILITY_FAILURE_COOLDOWN_S,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._explicit_prefix = list(launch_prefix) if launch_prefix is not None else None
        self._runner = runner or _default_runner
        self._timeout_s = max(5.0, float(timeout_s))
        self._create_timeout_s = (
            max(5.0, float(create_timeout_s))
            if create_timeout_s is not None
            else max(self._timeout_s, _CREATE_TIMEOUT_S)
        )
        self._release_timeout_s = (
            max(5.0, float(release_timeout_s))
            if release_timeout_s is not None
            else max(self._timeout_s, _RELEASE_TIMEOUT_S)
        )
        self._reconcile_timeout_s = (
            max(5.0, float(reconcile_timeout_s))
            if reconcile_timeout_s is not None
            else min(self._timeout_s, _RECONCILE_TIMEOUT_S)
        )
        # Cold Windows CLI launches can outlast the short startup conflict probe.
        self._cleanup_probe_timeout_s = (
            min(self._timeout_s, _DEFAULT_TIMEOUT_S)
            if sys.platform == "win32" and reconcile_timeout_s is None
            else self._reconcile_timeout_s
        )
        self._no_pair = bool(no_pair)
        self._default_project = default_project
        self._project_map: dict[str, str] = dict(project_map or {})
        self._path_map: dict[tuple[str, str], str | None] = {}
        self._pair_map: dict[tuple[str, str], tuple[str, str, str, str | None, str | None] | None] = {}
        self._pair_map_runtime_key: tuple[Any, ...] | None = None
        self._keyed_lookup = keyed_lookup
        self._owner_ref = owner_ref
        self._supervisor_id = (
            supervisor_id.strip() if isinstance(supervisor_id, str) and supervisor_id.strip() else None
        )
        self._driver = driver.strip() if isinstance(driver, str) and driver.strip() else "core-v2"
        self._interface = interface.strip() if isinstance(interface, str) and interface.strip() else "acp"
        self._capability_cache_ttl_s = max(0.0, float(capability_cache_ttl_s))
        self._capability_failure_cooldown_s = max(0.0, float(capability_failure_cooldown_s))
        self._clock: Callable[[], float] = clock or time.monotonic
        self._reconcile_cap_cache: tuple[tuple[Any, ...], bool, float] | None = None
        self._hydration_caps_cache: tuple[tuple[Any, ...], dict[str, bool], float] | None = None

    def _prefix(self) -> list[str]:
        if self._explicit_prefix is not None:
            return list(self._explicit_prefix)
        resolved = agent_worktrees_launch_prefix()
        if not resolved:
            raise WorkspaceAdapterError("agent-worktrees CLI is not available on this host")
        return list(resolved)

    def resolve_project(
        self, repo: str | None, *, timeout_budget_s: float | None = None,
    ) -> str:
        """Resolve a task ``repo`` (registered project name or ``owner/repo`` slug) to a Worktrees project."""
        if not repo or not repo.strip():
            if self._default_project:
                return self._default_project
            raise WorkspaceAdapterError("Cannot invoke agent-worktrees without an owning repo/project")
        key = repo.strip()
        cached = self._project_map.get(key)
        if cached:
            return cached
        if "/" not in key and "\\" not in key:
            return key
        argv = [*self._prefix(), "repos", "list", "--json"]
        eff_timeout = (
            min(self._timeout_s, max(1.0, float(timeout_budget_s)))
            if timeout_budget_s is not None
            else self._timeout_s
        )
        res = self._runner(argv, eff_timeout)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()
            raise WorkspaceAdapterError(
                f"agent-worktrees repos list failed resolving {key!r} (rc={res.returncode}): {detail}"
            )
        payload = _extract_last_json_object(res.stdout or "")
        repos = payload.get("repos") if isinstance(payload, dict) else None
        if not isinstance(repos, list):
            raise WorkspaceAdapterError(
                f"agent-worktrees repos list returned no repos array while resolving {key!r}"
            )
        target_host, target_port, parsed_slug = _normalize_remote_authority_and_slug(key)
        target_slug = parsed_slug or key.lower()
        key_lower = key.lower()
        matches: list[str] = []
        for entry in repos:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name")
            if not isinstance(name, str) or not name.strip() or "/" in name:
                continue
            if name.lower() == key_lower:
                matches.append(name)
                continue
            remote = entry.get("remote")
            if isinstance(remote, str):
                rem_host, rem_port, rem_slug = _normalize_remote_authority_and_slug(remote)
                if (
                    rem_slug == target_slug
                    and (target_host is None or rem_host == target_host)
                    and (target_port is None or rem_port == target_port)
                ):
                    matches.append(name)
        unique = list(dict.fromkeys(matches))
        if len(unique) != 1:
            raise WorkspaceAdapterError(
                f"Repository {key!r} did not resolve uniquely to a registered agent-worktrees project "
                f"(matches={unique!r})"
            )
        self._project_map[key] = unique[0]
        return unique[0]

    def _create_argv(
        self,
        project: str,
        dedup_key: str,
        *,
        task_id: str | None = None,
        attempt: int | None = None,
        reconcile_pending: bool = False,
        legacy_reconcile: bool = False,
    ) -> list[str]:
        argv = [
            *self._prefix(),
            "-p",
            project,
            "create",
            "--creation-key",
            dedup_key,
            *(["--owner-ref", self._owner_ref] if self._owner_ref else ["--no-owner"]),
        ]
        if not legacy_reconcile:
            argv += ["--origin", "delegate", "--interface", self._interface]
            if task_id and self._supervisor_id:
                eff_attempt = attempt if (attempt is not None and attempt >= 1) else _attempt_from_dedup_key(dedup_key)
                argv += [
                    "--dispatch-task-id",
                    task_id,
                    "--dispatch-reservation-key",
                    dedup_key,
                    "--dispatch-attempt",
                    str(eff_attempt),
                    "--dispatch-driver",
                    self._driver,
                    "--dispatch-supervisor",
                    self._supervisor_id,
                ]
        argv.append("--json")
        if self._no_pair:
            argv.append("--no-pair")
        if reconcile_pending:
            argv.append("--reconcile-pending")
        return argv

    def _cache_worktree_path(
        self, project: str, wt_id: str, payload: dict[str, Any] | None,
    ) -> None:
        wt_obj = payload.get("worktree") if isinstance(payload, dict) else None
        raw_path = (
            wt_obj.get("path")
            if isinstance(wt_obj, dict)
            else (payload.get("path") if isinstance(payload, dict) else None)
        )
        self._path_map[(project, wt_id)] = (
            raw_path.strip() if isinstance(raw_path, str) and raw_path.strip() else None
        )
        if isinstance(wt_obj, dict) and wt_obj.get("pair_kind") == "worktree" and wt_obj.get("pair_role") == "harness":
            parsed_pair = _parse_qualified_pair_ref(wt_obj.get("pair_ref"))
            if parsed_pair is not None:
                pair_id = wt_obj.get("pair_id") if isinstance(wt_obj.get("pair_id"), str) else None
                self._pair_map[(project, wt_id)] = (
                    *parsed_pair,
                    pair_id,
                    _extract_record_machine(wt_obj),
                )

    def _supports_reconcile_pending(
        self, project: str, *, timeout_s: float | None = None,
    ) -> bool:
        """Discover whether the currently selected agent-worktrees runtime advertises --reconcile-pending."""
        prefix = self._prefix()
        runtime_key = _runtime_generation_key(prefix)
        now = self._clock()
        cached = self._reconcile_cap_cache
        if cached is not None and cached[0] == runtime_key and now < cached[2]:
            return cached[1]
        eff_timeout = self._reconcile_timeout_s if timeout_s is None else timeout_s
        argv = [*prefix, "-p", project, "create", "--capabilities"]
        try:
            res = self._runner(argv, eff_timeout)
        except Exception:
            self._reconcile_cap_cache = (runtime_key, False, self._clock() + self._capability_failure_cooldown_s)
            return False
        payload = _extract_last_json_object(res.stdout or "")
        done_now = self._clock()
        if (
            res.returncode == 0
            and isinstance(payload, dict)
            and payload.get("schema") == "agent-worktrees.create-capabilities.v1"
            and payload.get("reconcile_pending") is True
        ):
            self._reconcile_cap_cache = (runtime_key, True, done_now + self._capability_cache_ttl_s)
            return True
        if res.returncode == 2 or (res.returncode == 0 and isinstance(payload, dict)):
            self._reconcile_cap_cache = (runtime_key, False, done_now + self._capability_cache_ttl_s)
            return False
        self._reconcile_cap_cache = (runtime_key, False, done_now + self._capability_failure_cooldown_s)
        return False

    def ensure_workspace(self, *, repo: str, task_id: str, dedup_key: str) -> str:
        """Allocate or reuse a worktree idempotently via ``agent-worktrees --creation-key``."""
        if not repo or not repo.strip():
            raise ValueError("repo must be a non-empty string")
        project = self.resolve_project(repo)
        argv = self._create_argv(project, dedup_key, task_id=task_id)
        res = self._runner(argv, self._create_timeout_s)
        payload = _extract_last_json_object(res.stdout or "")
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()
            c_status = _extract_creation_status(payload)
            reserved_wt_id = _extract_worktree_id(payload)
            if _is_verified_terminal(payload):
                raise WorkspaceCreationTerminalError(
                    f"agent-worktrees creation is permanently terminal for project={project!r} "
                    f"task={task_id!r} (rc={res.returncode}): {detail}",
                    worktree_id=reserved_wt_id,
                )
            # Recover pre-upgrade retained creation keys that were journaled without
            # --origin/--dispatch-* facts before failing on conflict. Only replay/reconcile
            # an existing allocation (never allocate fresh under legacy facts).
            if c_status == "conflict" and self._supports_reconcile_pending(project):
                legacy_res = self._runner(
                    self._create_argv(
                        project, dedup_key, reconcile_pending=True, legacy_reconcile=True,
                    ),
                    self._reconcile_timeout_s,
                )
                legacy_payload = _extract_last_json_object(legacy_res.stdout or "")
                legacy_wt_id = _extract_worktree_id(legacy_payload)
                legacy_status = _extract_creation_status(legacy_payload)
                legacy_creation = legacy_payload.get("creation") if isinstance(legacy_payload, dict) else None
                if (
                    legacy_res.returncode == 0
                    and legacy_wt_id
                    and legacy_status == "complete"
                    and isinstance(legacy_creation, dict)
                    and legacy_creation.get("replayed") is True
                ):
                    self._cache_worktree_path(project, legacy_wt_id, legacy_payload)
                    return legacy_wt_id
                if _is_verified_terminal(legacy_payload):
                    raise WorkspaceCreationTerminalError(
                        f"agent-worktrees legacy creation reconciled as terminal for project={project!r} "
                        f"task={task_id!r} (rc={legacy_res.returncode}): {detail}",
                        worktree_id=legacy_wt_id,
                    )
                if legacy_status == "pending":
                    raise WorkspaceCreationPendingError(
                        f"agent-worktrees legacy creation remains pending for project={project!r} "
                        f"task={task_id!r} (rc={legacy_res.returncode}): {detail}",
                        worktree_id=legacy_wt_id,
                    )
            if c_status == "pending" or (res.returncode == 3 and c_status is None):
                if not self._supports_reconcile_pending(project):
                    raise WorkspaceCreationPendingError(
                        f"agent-worktrees creation is pending for project={project!r} "
                        f"task={task_id!r} and executing runtime does not advertise "
                        f"--reconcile-pending support: {detail}",
                        worktree_id=reserved_wt_id,
                    )
                rec_res = self._runner(
                    self._create_argv(project, dedup_key, task_id=task_id, reconcile_pending=True),
                    self._reconcile_timeout_s,
                )
                rec_payload = _extract_last_json_object(rec_res.stdout or "")
                rec_wt_id = _extract_worktree_id(rec_payload) or reserved_wt_id
                rec_status = _extract_creation_status(rec_payload)
                rec_detail = (rec_res.stderr or rec_res.stdout or "").strip() or detail
                if rec_res.returncode == 0 and rec_wt_id and rec_status == "complete":
                    self._cache_worktree_path(project, rec_wt_id, rec_payload)
                    return rec_wt_id
                if _is_verified_terminal(rec_payload):
                    raise WorkspaceCreationTerminalError(
                        f"agent-worktrees creation reconciled as terminal for project={project!r} "
                        f"task={task_id!r} (rc={rec_res.returncode}): {rec_detail}",
                        worktree_id=rec_wt_id,
                    )
                if rec_status == "pending" or (rec_res.returncode == 3 and rec_status is None):
                    raise WorkspaceCreationPendingError(
                        f"agent-worktrees creation remains pending for project={project!r} "
                        f"task={task_id!r} (rc={rec_res.returncode}): {rec_detail}",
                        worktree_id=rec_wt_id,
                    )
                if rec_res.returncode == 2:
                    self._reconcile_cap_cache = None
                raise WorkspaceAdapterError(
                    f"agent-worktrees reconcile-pending failed for project={project!r} "
                    f"task={task_id!r} (status={rec_status or 'unknown'}, rc={rec_res.returncode}): {rec_detail}"
                )
            raise WorkspaceAdapterError(
                f"agent-worktrees create failed for project={project!r} task={task_id!r} "
                f"(status={c_status or 'unknown'}, rc={res.returncode}): {detail}"
            )
        wt_id = _extract_worktree_id(payload)
        if not wt_id:
            raise WorkspaceAdapterError(
                f"agent-worktrees create returned no worktree id for project={project!r} task={task_id!r}"
            )
        self._cache_worktree_path(project, wt_id, payload)
        return wt_id

    def resolve_workspace_path(
        self,
        worktree_id: str,
        *,
        repo: str | None = None,
    ) -> str | None:
        """Resolve the local checkout directory for an already-allocated ``worktree_id``."""
        if not worktree_id or not worktree_id.strip():
            return None
        try:
            project = self.resolve_project(repo)
        except WorkspaceAdapterError:
            return None
        cache_key = (project, worktree_id)
        if cache_key in self._path_map:
            return self._path_map[cache_key]
        argv = [*self._prefix(), "-p", project, "list", "--json"]
        res = self._runner(argv, self._timeout_s)
        if res.returncode != 0:
            detail = (res.stderr or res.stdout or "").strip()
            raise WorkspaceAdapterError(
                f"agent-worktrees list failed resolving path for project={project!r} "
                f"worktree_id={worktree_id!r} (rc={res.returncode}): {detail}"
            )
        payload = _extract_last_json_object(res.stdout or "")
        entries = payload.get("worktrees") if isinstance(payload, dict) else None
        if not isinstance(entries, list):
            return None
        found: str | None = None
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            eid = entry.get("id")
            raw_path = entry.get("path")
            if isinstance(eid, str) and eid.strip() and isinstance(raw_path, str) and raw_path.strip():
                cleaned_path = raw_path.strip()
                self._path_map[(project, eid.strip())] = cleaned_path
                if eid.strip() == worktree_id:
                    found = cleaned_path
        return found

    def sync_workspace(
        self,
        worktree_id: str,
        *,
        repo: str | None = None,
    ) -> dict[str, Any]:
        """Fast-forward a parked worktree (and paired sibling if paired) via ``agent-worktrees sync``.

        Never trusts exit code 0 alone and never retries without ``--paired`` on
        ``pair-unavailable`` (which can mean a missing sibling or broken pair).
        ``agent-worktrees sync --paired --worktree-id <id> --json`` already
        handles genuinely unpaired worktrees on the initial invocation, returning
        a single-worktree result without ``ok``/``pair_results``.
        """
        project = self.resolve_project(repo)
        paired_argv = [
            *self._prefix(),
            "-p",
            project,
            "sync",
            "--paired",
            "--require-verified-sync",
            "--worktree-id",
            worktree_id,
            "--json",
        ]
        res = self._runner(paired_argv, self._timeout_s)
        payload = _extract_last_json_object(res.stdout or "")
        if not isinstance(payload, dict):
            detail = (res.stderr or res.stdout or "").strip()[:300]
            if res.returncode == 2 and (
                "--require-verified-sync" in detail or "unrecognized arguments" in detail
            ):
                return {
                    "ok": False,
                    "updated": False,
                    "reason": "sync-provider-unsupported",
                    "detail": detail or "agent-worktrees does not support --require-verified-sync",
                    "paired": False,
                    "raw": None,
                }
            return {
                "ok": False,
                "updated": False,
                "reason": "sync-invalid-output",
                "detail": detail,
                "paired": True,
                "raw": None,
            }
        reason = str(payload.get("reason") or "")
        detail = str(payload.get("detail") or payload.get("fetch_error") or "")
        # Paired sync response carries explicit ``ok: bool`` (and ``pair_results``).
        if payload.get("ok") is True and reason in {"updated", "up-to-date"}:
            return {
                "ok": True,
                "updated": bool(payload.get("updated")),
                "reason": reason,
                "detail": detail,
                "paired": True,
                "raw": payload,
            }
        # Genuinely unpaired worktree: ``worktree_sync._cmd_sync()`` already ran
        # single-worktree sync on the initial ``--paired`` invocation, emitting a
        # record without ``ok`` or ``pair_results``. Require ``fetch_verified is True``
        # so an older worktrees binary that swallowed fetch errors fails closed.
        if (
            "ok" not in payload
            and "pair_results" not in payload
            and reason in {"updated", "up-to-date"}
            and not payload.get("fetch_error")
        ):
            if payload.get("fetch_verified") is not True:
                return {
                    "ok": False,
                    "updated": False,
                    "reason": "sync-fetch-unverified",
                    "detail": "unpaired sync output lacked fetch_verified confirmation",
                    "paired": False,
                    "raw": payload,
                }
            if payload.get("plugins") != "ready":
                return {
                    "ok": False,
                    "updated": False,
                    "reason": "plugin-preparation-unverified",
                    "detail": "unpaired sync output lacked plugins=ready confirmation",
                    "paired": False,
                    "raw": payload,
                }
            return {
                "ok": True,
                "updated": bool(payload.get("updated")),
                "reason": reason,
                "detail": detail,
                "paired": False,
                "raw": payload,
            }
        return {
            "ok": False,
            "updated": False,
            "reason": reason or "sync-refused",
            "detail": detail,
            "paired": "ok" in payload or "pair_results" in payload,
            "raw": payload,
        }

    def release_workspace_by_dedup_key(
        self,
        dedup_key: str,
        *,
        task_id: str,
        repo: str | None = None,
        timeout_budget_s: float | None = None,
    ) -> bool:
        """Resolve an unknown worktree ID by ``dedup_key`` via owner-supported lookup or reconciliation."""
        started = self._clock()

        def _remaining() -> float | None:
            if timeout_budget_s is None:
                return None
            return float(timeout_budget_s) - max(0.0, self._clock() - started)

        def _probe_timeout(remaining: float | None) -> float:
            limit = self._cleanup_probe_timeout_s
            return limit if remaining is None else min(limit, remaining)

        rem_proj = _remaining()
        if rem_proj is not None and rem_proj <= 0.0:
            return False
        project = self.resolve_project(repo, timeout_budget_s=rem_proj)
        if self._keyed_lookup is not None:
            resolved = self._keyed_lookup(project, dedup_key)
            if resolved is None:
                return False
            if resolved == "":
                return True
            rem = _remaining()
            if rem is not None and rem <= 0.0:
                return False
            return self.release_workspace(resolved, task_id=task_id, repo=repo, timeout_budget_s=rem)
        rem_cap = _remaining()
        if rem_cap is not None and rem_cap <= 0.0:
            return False
        if not self._supports_reconcile_pending(project, timeout_s=_probe_timeout(rem_cap)):
            return False
        rem_rec = _remaining()
        if rem_rec is not None and rem_rec <= 0.0:
            return False
        res = self._runner(
            self._create_argv(project, dedup_key, task_id=task_id, reconcile_pending=True),
            _probe_timeout(rem_rec),
        )
        payload = _extract_last_json_object(res.stdout or "")
        # Fallback for pre-fix pending creation keys recorded without --origin/--dispatch-* facts.
        if res.returncode != 0 and not _is_verified_terminal(payload):
            rem_legacy = _remaining()
            if rem_legacy is None or rem_legacy > 0.0:
                legacy_res = self._runner(
                    self._create_argv(
                        project, dedup_key, reconcile_pending=True, legacy_reconcile=True,
                    ),
                    _probe_timeout(rem_legacy),
                )
                legacy_payload = _extract_last_json_object(legacy_res.stdout or "")
                if legacy_res.returncode == 0 or _is_verified_terminal(legacy_payload):
                    res = legacy_res
                    payload = legacy_payload
        creation = payload.get("creation") if isinstance(payload, dict) else None
        c_status = _extract_creation_status(payload)
        wt_id = _extract_worktree_id(payload)
        if (
            res.returncode == 0
            and wt_id
            and isinstance(creation, dict)
            and creation.get("replayed") is True
            and c_status == "complete"
        ):
            rem_fin = _remaining()
            if rem_fin is not None and rem_fin <= 0.0:
                return False
            return self.release_workspace(wt_id, task_id=task_id, repo=repo, timeout_budget_s=rem_fin)
        if _is_verified_terminal(payload):
            return True
        if res.returncode == 2:
            self._reconcile_cap_cache = None
        return False


def _is_verified_terminal(payload: dict[str, Any] | None) -> bool:
    if not isinstance(payload, dict):
        return False
    creation = payload.get("creation")
    return (
        isinstance(creation, dict)
        and creation.get("version") == 1
        and _extract_creation_status(payload) == "terminal"
        and creation.get("lifecycle_verified") is True
    )


def _extract_creation_status(payload: dict[str, Any] | None) -> str | None:
    if not isinstance(payload, dict):
        return None
    creation = payload.get("creation")
    if isinstance(creation, dict) and isinstance(creation.get("status"), str):
        cleaned = creation["status"].strip().lower()
        return cleaned or None
    return None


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
