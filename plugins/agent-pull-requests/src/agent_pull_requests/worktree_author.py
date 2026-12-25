"""Worktree-aware author-side PR delegation through the selected Worktrees peer.

Makes ``agent-pull-requests <verb>`` (and ``<repo> pull-requests <verb>``) a
first-class, zero-boilerplate replacement for ``agent-worktrees`` PR authorship
commands across GitHub, Gitea, and Azure DevOps while keeping Worktrees as the
single owner of repository bindings, worktree tracking, and claims.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from agent_cli_core import emit_records
from agent_procutil.owned_process import OwnedCleanupError

from .cli_convergence import (
    record_created_pr_artifact,
    select_output_format,
)
from .cli_mentions import prepare_sanitized_namespace, sanitize_outbound_mentions
from .native_author import anchor_caller_path, claimant_run_kwargs
from .native_command import run_command
from .watch_provider import command_path

INTERNAL_PR_PEER_ENV = "AGENT_WORKTREES_INTERNAL_PR_PEER"
PROJECT_ENV = "AGENT_PULL_REQUESTS_PROJECT"
WORKTREES_COMMAND_ENV = "AGENT_PULL_REQUESTS_WORKTREES_COMMAND"
_DEFAULT_TIMEOUT_S = 180.0
_WAIT_DEFAULT_TIMEOUT_S = 3600.0


def _is_windows() -> bool:
    return os.name == "nt"


def resolve_project(args: argparse.Namespace) -> str | None:
    """Return the explicit ``--project`` flag or ``AGENT_PULL_REQUESTS_PROJECT`` env."""
    explicit = getattr(args, "project", None)
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    ambient = os.environ.get(PROJECT_ENV, "").strip()
    return ambient or None


def _prefer_powershell_sibling(resolved: str) -> str:
    """On Windows, prefer sibling ``.ps1`` over ``.cmd``/``.bat`` for auto-resolved PATH shims."""
    if not _is_windows():
        return resolved
    path = Path(resolved)
    if path.suffix.lower() in (".cmd", ".bat"):
        ps1 = path.with_suffix(".ps1")
        if ps1.is_file():
            return str(ps1)
    return resolved


def resolve_worktrees_prefix(
    args: argparse.Namespace,
    *,
    prefix_factory: Callable[[], list[str]] | None = None,
    command_resolver: Callable[[], str] | None = None,
    command_path_fn: Callable[[object], str] = command_path,
    include_project: bool = True,
) -> list[str]:
    """Resolve the attributable Worktrees launcher prefix without duplicating policy."""
    explicit_cmd = getattr(args, "worktrees_command", None)
    if prefix_factory is not None:
        prefix = list(prefix_factory())
    elif explicit_cmd is not None:
        prefix = [command_path_fn(explicit_cmd)]
    else:
        env_cmd = os.environ.get(WORKTREES_COMMAND_ENV, "").strip()
        if env_cmd:
            prefix = [command_path_fn(_prefer_powershell_sibling(env_cmd))]
        else:
            found = command_resolver() if command_resolver is not None else shutil.which("agent-worktrees")
            if not found:
                raise RuntimeError(
                    "agent-worktrees command not found; install agent-worktrees or pass "
                    "--worktrees-command <abs-path>"
                )
            prefix = [command_path_fn(_prefer_powershell_sibling(found))]
    if include_project:
        project = resolve_project(args)
        if project:
            prefix = [*prefix, "--project", project]
    return prefix


def _peer_run_kwargs(args: argparse.Namespace) -> dict[str, Any]:
    kwargs = claimant_run_kwargs(args)
    env = dict(kwargs["env"]) if "env" in kwargs else dict(os.environ)
    env[INTERNAL_PR_PEER_ENV] = "1"
    kwargs["env"] = env
    return kwargs


def _emit_error(message: str, *, json_mode: bool, repo: str | None = None) -> None:
    if json_mode:
        payload: dict[str, object] = {"error": message}
        if repo:
            payload["repo"] = repo
        print(json.dumps(payload))
    else:
        print(f"agent-pull-requests: {message}", file=sys.stderr)


def _forward_completed(proc: subprocess.CompletedProcess[str]) -> int:
    if proc.stdout:
        sys.stdout.write(proc.stdout)
        sys.stdout.flush()
    if proc.stderr:
        sys.stderr.write(proc.stderr)
        sys.stderr.flush()
    return int(proc.returncode)


def resolve_active_pr_info(
    args: argparse.Namespace,
    prefix: list[str],
    run_kwargs: dict[str, Any],
    *,
    branch: str = "",
) -> tuple[str, str, bool] | None:
    """Read the current worktree's tracked PR ``(repo, branch, is_terminal)`` without live I/O."""
    argv: list[str] = [*prefix, "pr-status"]
    worktree_id = getattr(args, "worktree_id", None)
    if worktree_id:
        argv.append(str(worktree_id))
    if branch:
        argv.append("--all")
    argv.extend(["--no-live", "--json"])
    proc = run_command(argv, timeout=30.0, **run_kwargs)
    if proc.returncode != 0:
        return None
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return None
    if not isinstance(payload, dict) or not payload.get("has_pr"):
        return None
    non_terminal = {"creating", "open", "active", ""}
    if branch and isinstance(payload.get("prs"), list):
        matched = next(
            (
                p for p in payload["prs"]
                if isinstance(p, dict)
                and str(p.get("branch") or "").strip() == branch
                and str(p.get("state") or "").strip().lower() in non_terminal
            ),
            None,
        )
        if matched is None:
            return None
        return str(matched.get("repo") or "").strip(), branch, False
    repo = str(payload.get("repo") or "").strip()
    pr_branch = str(payload.get("branch") or "").strip()
    state = str(payload.get("state") or "").strip().lower()
    is_terminal = state not in non_terminal
    return repo, pr_branch, is_terminal


def resolve_active_pr(
    args: argparse.Namespace,
    prefix: list[str],
    run_kwargs: dict[str, Any],
) -> tuple[str, int]:
    """Read the current worktree's active tracked PR ``(repo, number)`` without live forge I/O."""
    proc = run_command(
        [*prefix, "pr-status", "--no-live", "--json"],
        timeout=30.0,
        **run_kwargs,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip() or "could not resolve active PR from worktree"
        raise RuntimeError(detail)
    try:
        payload = json.loads(proc.stdout)
    except ValueError as exc:
        raise RuntimeError("worktree pr-status did not return valid JSON") from exc
    if not isinstance(payload, dict) or not payload.get("has_pr"):
        raise ValueError(
            "no active pull request recorded for this worktree; pass --repo and --number explicitly"
        )
    repo = payload.get("repo")
    number = payload.get("number")
    if not isinstance(repo, str) or not repo.strip() or type(number) is not int or number < 1:
        raise ValueError(
            "tracked worktree PR is missing repo or number; pass --repo and --number explicitly"
        )
    return repo.strip(), number


def resolve_target_pr(
    args: argparse.Namespace,
    prefix: list[str],
    run_kwargs: dict[str, Any],
) -> tuple[str, int]:
    """Resolve ``(repo, number)``, refusing to pair an explicit repo with another repo's inferred PR."""
    repo = getattr(args, "repo", None)
    number = getattr(args, "number", None)
    if repo and number is not None:
        if type(number) is not int or number < 1:
            raise ValueError("--number must be positive")
        return str(repo), number
    active_repo, active_number = resolve_active_pr(args, prefix, run_kwargs)
    if repo and str(repo).casefold() != active_repo.casefold():
        raise ValueError(
            f"cannot infer --number for {repo!r}: active worktree PR belongs to "
            f"{active_repo!r} (#{active_number}); pass --number explicitly"
        )
    resolved_repo = str(repo) if repo else active_repo
    resolved_number = number if number is not None else active_number
    if type(resolved_number) is not int or resolved_number < 1:
        raise ValueError("--number must be positive")
    return resolved_repo, resolved_number


def run_worktree_create(
    args: argparse.Namespace,
    *,
    prefix_factory: Callable[[], list[str]] | None = None,
    command_resolver: Callable[[], str] | None = None,
) -> int:
    """Delegate worktree-mode ``create`` (no ``--head``) to ``agent-worktrees create-pr``."""
    json_mode = bool(getattr(args, "json", False))
    cleanup: list[Path] = []
    retain_temp = False
    try:
        unsupported: list[str] = []
        if getattr(args, "base", None) is not None:
            unsupported.append("--base")
        if getattr(args, "source_workspace", None) is not None:
            unsupported.append("--source-workspace")
        if getattr(args, "expected_head", None) is not None:
            unsupported.append("--expected-head")
        if str(getattr(args, "key", "") or "").strip():
            unsupported.append("--key")
        if unsupported:
            raise ValueError(
                f"{', '.join(unsupported)} require explicit --head (cross-repo or delegated create); "
                "not supported on local worktree create"
            )
        eff_args, cleanup = prepare_sanitized_namespace(args)
        run_kwargs = _peer_run_kwargs(eff_args)
        has_claimant = getattr(eff_args, "claimant_dir", None) is not None
        prefix = resolve_worktrees_prefix(
            eff_args, prefix_factory=prefix_factory, command_resolver=command_resolver,
        )
        argv: list[str] = [*prefix, "create-pr"]
        worktree_id = getattr(eff_args, "worktree_id", None)
        if worktree_id:
            argv.append(str(worktree_id))
        if getattr(eff_args, "title", None):
            argv.extend(["--title", str(eff_args.title)])
        if getattr(eff_args, "body_file", None):
            body_file = anchor_caller_path(str(eff_args.body_file), has_claimant_dir=has_claimant)
            argv.extend(["--body-file", body_file])
        elif getattr(eff_args, "body", None):
            argv.extend(["--body", str(eff_args.body)])
        if getattr(eff_args, "repo", None):
            argv.extend(["--repo", str(eff_args.repo)])
        if getattr(eff_args, "branch", None):
            argv.extend(["--branch", str(eff_args.branch)])
        if getattr(eff_args, "topic", None):
            argv.extend(["--topic", str(eff_args.topic)])
        if getattr(eff_args, "config", None):
            cfg_path = anchor_caller_path(str(eff_args.config), has_claimant_dir=has_claimant)
            argv.extend(["--config", cfg_path])
        for attr, flag in (
            ("draft", "--draft"),
            ("new", "--new"),
            ("no_open", "--no-open"),
            ("no_attribution", "--no-attribution"),
            ("confirm_fork", "--confirm-fork"),
            ("dry_run", "--dry-run"),
            ("json", "--json"),
        ):
            if getattr(eff_args, attr, False):
                argv.append(flag)
        from .shadow_only import preflight_native_mutation

        preflight_native_mutation(eff_args, launch=prefix, worktree_create=True)
        proc = run_command(argv, timeout=_DEFAULT_TIMEOUT_S, **run_kwargs)
        if proc.returncode == 0 and json_mode:
            try:
                parsed = json.loads(proc.stdout)
            except ValueError:
                parsed = None
            if (
                isinstance(parsed, dict)
                and parsed.get("pr_opened") is True
                and isinstance(parsed.get("repo"), str)
                and type(parsed.get("number")) is int
                and isinstance(parsed.get("url"), str)
            ):
                record_created_pr_artifact(parsed["repo"], parsed["number"], parsed["url"])
        return _forward_completed(proc)
    except OwnedCleanupError:
        retain_temp = True
        raise
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        _emit_error(str(exc), json_mode=json_mode, repo=getattr(args, "repo", None))
        return 2 if isinstance(exc, ValueError) else 1
    finally:
        if not retain_temp:
            for tmp in cleanup:
                tmp.unlink(missing_ok=True)


def run_worktree_status(
    args: argparse.Namespace,
    *,
    prefix_factory: Callable[[], list[str]] | None = None,
    command_resolver: Callable[[], str] | None = None,
) -> int:
    """Delegate worktree-mode ``status`` to ``agent-worktrees pr-status``."""
    raw_fmt = getattr(args, "out_format", None)
    want_json = bool(getattr(args, "json", False) or raw_fmt in {"json", "jsonl"})
    try:
        run_kwargs = _peer_run_kwargs(args)
        prefix = resolve_worktrees_prefix(
            args, prefix_factory=prefix_factory, command_resolver=command_resolver,
        )
        argv: list[str] = [*prefix, "pr-status"]
        worktree_id = getattr(args, "worktree_id", None)
        if worktree_id:
            argv.append(str(worktree_id))
        want_resolve = bool(getattr(args, "resolve_threads", False))
        if want_resolve:
            from .shadow_only import is_shadow_only_enabled, preflight_native_mutation

            if is_shadow_only_enabled():
                preflight_native_mutation(args)
        resolved_status_repo = ""
        if getattr(args, "repo", None) is not None or getattr(args, "number", None) is not None:
            resolved_repo, resolved_number = resolve_target_pr(args, prefix, run_kwargs)
            resolved_status_repo = resolved_repo
            argv.extend(["--repo", resolved_repo, "--pr", str(resolved_number)])
        if want_resolve:
            from .shadow_only import preflight_native_mutation

            preflight_native_mutation(args, launch=prefix, repo_override=resolved_status_repo)
        for attr, flag in (
            ("all", "--all"),
            ("no_live", "--no-live"),
            ("threads", "--threads"),
            ("resolve_threads", "--resolve-threads"),
        ):
            if getattr(args, attr, False):
                argv.append(flag)
        if want_json:
            argv.append("--json")
        proc = run_command(argv, timeout=90.0, **run_kwargs)
        if raw_fmt == "jsonl" and proc.returncode == 0:
            try:
                parsed = json.loads(proc.stdout)
            except ValueError:
                return _forward_completed(proc)
            if isinstance(parsed, dict):
                emit_records([parsed], fmt="jsonl")
                return 0
        return _forward_completed(proc)
    except OwnedCleanupError:
        raise
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        _emit_error(str(exc), json_mode=want_json, repo=getattr(args, "repo", None))
        return 2 if isinstance(exc, ValueError) else 1


def _snapshot_check_rows(snapshot: dict[str, Any]) -> list[dict[str, object]]:
    repo = str(snapshot.get("repo") or "")
    number = int(snapshot.get("pr") or 0)
    head_sha = str(snapshot.get("head_sha") or "")
    rollup_state = str(snapshot.get("checks_state") or "").lower()
    failures = snapshot.get("check_failures")
    rows: list[dict[str, object]] = []
    if isinstance(failures, list) and failures:
        for item in failures:
            if not isinstance(item, dict):
                continue
            rows.append(
                {
                    "repo": repo,
                    "number": number,
                    "head_sha": head_sha,
                    "rollup_state": rollup_state,
                    "name": str(item.get("name") or item.get("context") or ""),
                    "kind": str(item.get("source") or item.get("kind") or "check"),
                    "status": str(item.get("status") or "COMPLETED"),
                    "conclusion": str(item.get("conclusion") or item.get("state") or "FAILURE"),
                    "details_url": str(item.get("details_url") or item.get("url") or ""),
                }
            )
        return rows
    rows.append(
        {
            "repo": repo,
            "number": number,
            "head_sha": head_sha,
            "rollup_state": rollup_state,
            "name": "checks_rollup",
            "kind": "rollup",
            "status": "COMPLETED" if rollup_state in {"success", "failure", "error"} else "PENDING",
            "conclusion": rollup_state.upper() if rollup_state else "UNKNOWN",
            "details_url": "",
        }
    )
    return rows


def run_worktree_checks(
    args: argparse.Namespace,
    *,
    prefix_factory: Callable[[], list[str]] | None = None,
    command_resolver: Callable[[], str] | None = None,
) -> int:
    """Read provider-neutral PR checks via Worktrees ``pr-watch snapshot``."""
    fmt = select_output_format(getattr(args, "out_format", None), bool(getattr(args, "json", False)))
    want_json = fmt in {"json", "jsonl"}
    try:
        run_kwargs = _peer_run_kwargs(args)
        prefix = resolve_worktrees_prefix(
            args, prefix_factory=prefix_factory, command_resolver=command_resolver,
        )
        repo, number = resolve_target_pr(args, prefix, run_kwargs)
        proc = run_command(
            [*prefix, "pr-watch", "snapshot", repo, str(number), "--json"],
            timeout=90.0,
            **run_kwargs,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout).strip() or "native checks snapshot failed"
            raise RuntimeError(detail)
        snapshot = json.loads(proc.stdout)
        if not isinstance(snapshot, dict):
            raise RuntimeError("native checks snapshot returned non-object JSON")
        rows = _snapshot_check_rows(snapshot)
        emit_records(
            rows,
            fmt=fmt,
            columns=("name", "kind", "status", "conclusion", "rollup_state"),
        )
        return 0
    except OwnedCleanupError:
        raise
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        _emit_error(str(exc), json_mode=want_json, repo=getattr(args, "repo", None))
        return 2 if isinstance(exc, ValueError) else 1


def run_worktree_wait(
    args: argparse.Namespace,
    *,
    prefix_factory: Callable[[], list[str]] | None = None,
    command_resolver: Callable[[], str] | None = None,
) -> int:
    """Delegate worktree/transition ``wait`` to ``agent-worktrees pr-watch wait``."""
    json_mode = bool(getattr(args, "json", False))
    try:
        run_kwargs = _peer_run_kwargs(args)
        prefix = resolve_worktrees_prefix(
            args, prefix_factory=prefix_factory, command_resolver=command_resolver,
        )
        repo, number = resolve_target_pr(args, prefix, run_kwargs)
        argv: list[str] = [*prefix, "pr-watch", "wait", repo, str(number)]
        if getattr(args, "until", None):
            argv.extend(["--until", str(args.until)])
        if getattr(args, "since", None):
            argv.extend(["--since", str(args.since)])
        interval = getattr(args, "interval", None)
        if interval is not None:
            argv.extend(["--interval", str(interval)])
        timeout_val = getattr(args, "timeout", None)
        if timeout_val is not None:
            argv.extend(["--timeout", str(timeout_val)])
        if json_mode:
            argv.append("--json")
        wait_bound = (
            float(timeout_val) + 60.0
            if isinstance(timeout_val, (int, float)) and timeout_val > 0
            else _WAIT_DEFAULT_TIMEOUT_S + 60.0
        )
        proc = run_command(argv, timeout=wait_bound, **run_kwargs)
        return _forward_completed(proc)
    except OwnedCleanupError:
        raise
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        _emit_error(str(exc), json_mode=json_mode, repo=getattr(args, "repo", None))
        return 2 if isinstance(exc, ValueError) else 1


def run_worktree_merge(
    args: argparse.Namespace,
    *,
    prefix_factory: Callable[[], list[str]] | None = None,
    command_resolver: Callable[[], str] | None = None,
) -> int:
    """Delegate worktree/policy ``merge`` to ``agent-worktrees pr-merge``."""
    json_mode = bool(getattr(args, "json", False))
    try:
        if (
            getattr(args, "method_explicit", False)
            or getattr(args, "auto", False)
            or getattr(args, "delete_branch", False)
        ):
            raise ValueError(
                "worktree merge uses the target's merge policy; "
                "--squash, --merge, --rebase, --auto and --delete-branch are not supported"
            )
        if str(getattr(args, "key", "") or "").strip():
            raise ValueError(
                "--key is not supported on worktree-mode merge; pass explicit --repo and --number "
                "for keyed merge"
            )
        run_kwargs = _peer_run_kwargs(args)
        prefix = resolve_worktrees_prefix(
            args, prefix_factory=prefix_factory, command_resolver=command_resolver,
        )
        argv: list[str] = [*prefix, "pr-merge"]
        from .shadow_only import is_shadow_only_enabled, preflight_native_mutation

        if is_shadow_only_enabled() and not getattr(args, "dry_run", False):
            preflight_native_mutation(args)
        sweep_all = bool(getattr(args, "all", False))
        resolved_merge_repo = str(getattr(args, "repo", "") or "").strip()
        if sweep_all:
            if getattr(args, "number", None) is not None:
                raise ValueError("--all cannot be combined with --number")
            if getattr(args, "repo", None):
                argv.append(str(args.repo))
            argv.append("--all")
        else:
            repo, number = resolve_target_pr(args, prefix, run_kwargs)
            resolved_merge_repo = repo
            argv.extend([repo, str(number)])
        if getattr(args, "now", False) and not getattr(args, "consent", False):
            argv.append("--now")
        if getattr(args, "dry_run", False):
            argv.append("--dry-run")
        if json_mode:
            argv.append("--json")
        preflight_native_mutation(args, launch=prefix, repo_override=resolved_merge_repo)
        proc = run_command(argv, timeout=120.0, **run_kwargs)
        return _forward_completed(proc)
    except OwnedCleanupError:
        raise
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        _emit_error(str(exc), json_mode=json_mode, repo=getattr(args, "repo", None))
        return 2 if isinstance(exc, ValueError) else 1


def run_worktree_push_captured(
    args: argparse.Namespace,
    *,
    prefix_factory: Callable[[], list[str]] | None = None,
    command_resolver: Callable[[], str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run worktree-mode ``push-changes`` and return its raw CompletedProcess without emitting."""
    unsupported: list[str] = []
    if getattr(args, "repo", None) is not None:
        unsupported.append("--repo")
    if getattr(args, "number", None) is not None:
        unsupported.append("--number")
    if getattr(args, "expected_remote_head", None) is not None:
        unsupported.append("--expected-remote-head")
    if getattr(args, "publication_origin", None) is not None:
        unsupported.append("--publication-origin")
    if getattr(args, "publication_label", None):
        unsupported.append("--publication-label")
    if getattr(args, "credential_command", None) is not None:
        unsupported.append("--credential-command")
    if getattr(args, "config", None) is not None:
        unsupported.append("--config")
    if unsupported:
        raise ValueError(
            f"{', '.join(unsupported)} require delegated push (--workspace, --head, and --expected-head); "
            "not supported on local worktree push"
        )
    run_kwargs = _peer_run_kwargs(args)
    prefix = resolve_worktrees_prefix(
        args, prefix_factory=prefix_factory, command_resolver=command_resolver,
    )
    argv: list[str] = [*prefix, "push-changes"]
    if getattr(args, "title", None):
        argv.extend(["--title", str(args.title)])
    if getattr(args, "dry_run", False):
        argv.append("--dry-run")
    if getattr(args, "json", False):
        argv.append("--json")
    return run_command(argv, timeout=_DEFAULT_TIMEOUT_S, **run_kwargs)


def run_worktree_push(
    args: argparse.Namespace,
    *,
    prefix_factory: Callable[[], list[str]] | None = None,
    command_resolver: Callable[[], str] | None = None,
) -> int:
    """Delegate worktree-mode ``push`` (no ``--workspace``) to ``agent-worktrees push-changes``."""
    json_mode = bool(getattr(args, "json", False))
    try:
        proc = run_worktree_push_captured(
            args, prefix_factory=prefix_factory, command_resolver=command_resolver,
        )
        return _forward_completed(proc)
    except OwnedCleanupError:
        raise
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        _emit_error(str(exc), json_mode=json_mode, repo=getattr(args, "repo", None))
        return 2 if isinstance(exc, ValueError) else 1


def run_worktree_simple(
    args: argparse.Namespace,
    *,
    prefix_factory: Callable[[], list[str]] | None = None,
    command_resolver: Callable[[], str] | None = None,
    preflight_done: bool = False,
) -> int:
    """Run worktree-context ``ready``, ``nudge``, ``complete``, ``abandon``, ``cursor``,
    ``diff``, ``threads``, ``comment``, ``review``, ``bar``, ``rounds``, ``research``, ``set``."""
    cmd = str(args.command)
    json_mode = bool(getattr(args, "json", False))
    try:
        run_kwargs = _peer_run_kwargs(args)
        prefix = resolve_worktrees_prefix(
            args, prefix_factory=prefix_factory, command_resolver=command_resolver,
        )
        argv = _build_simple_argv(cmd, args, prefix, run_kwargs)
        if not preflight_done and cmd in ("comment", "review", "ready", "nudge", "abandon"):
            from .shadow_only import preflight_native_mutation

            preflight_native_mutation(args, launch=prefix)
        proc = run_command(argv, timeout=120.0, **run_kwargs)
        if (
            cmd == "review"
            and proc.returncode != 0
            and str(getattr(args, "expected_head", "") or "").strip()
        ):
            combined = f"{proc.stderr}\n{proc.stdout}".lower()
            if "--expected-head" in combined and any(
                tok in combined for tok in ("unrecognized", "unknown", "no such option")
            ):
                raise ValueError(
                    "selected agent-worktrees runtime does not support 'pr-review --expected-head'; "
                    "update agent-worktrees (or use explicit --repo/--number/--expected-head/--operation-id "
                    "native review) — refusing to drop the expected-head guard"
                )
        return _forward_completed(proc)
    except OwnedCleanupError:
        raise
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        _emit_error(str(exc), json_mode=json_mode, repo=getattr(args, "repo", None))
        return 2 if isinstance(exc, ValueError) else 1


def _build_simple_argv(
    cmd: str,
    args: argparse.Namespace,
    prefix: list[str],
    run_kwargs: dict[str, Any],
) -> list[str]:
    if getattr(args, "config", None) is not None:
        raise ValueError(
            f"--config requires explicit native target arguments; not supported on worktree-mode {cmd}"
        )
    json_flag = ["--json"] if getattr(args, "json", False) else []
    if cmd == "ready":
        argv = [*prefix, "pr-ready"]
        if getattr(args, "repo", None) is not None or getattr(args, "number", None) is not None:
            repo, number = resolve_target_pr(args, prefix, run_kwargs)
            argv.extend(["--repo", repo, "--pr", str(number)])
        return [*argv, *json_flag]
    if cmd == "nudge":
        if getattr(args, "repo", None) is not None or getattr(args, "number", None) is not None:
            raise ValueError(
                "nudge with an explicit target requires both --repo and --number; "
                "omit both to nudge the active worktree PR"
            )
        return [*prefix, "pr-nudge", *json_flag]
    if cmd == "complete":
        argv = [*prefix, "pr-complete"]
        if getattr(args, "dry_run", False):
            argv.append("--dry-run")
        return [*argv, *json_flag]
    if cmd == "abandon":
        argv = [*prefix, "pr-abandon", "--reason", str(args.reason)]
        creation = getattr(args, "creation", None)
        number_arg = getattr(args, "number", None)
        if creation is not None and number_arg is not None:
            raise ValueError("--number and --creation are mutually exclusive")
        if creation is not None:
            if not isinstance(creation, str) or not creation.strip():
                raise ValueError("--creation must be a non-empty immutable PR ID")
            if getattr(args, "repo", None):
                argv.extend(["--repo", str(args.repo)])
            argv.extend(["--creation", creation])
        elif getattr(args, "repo", None) is not None or number_arg is not None:
            repo, number = resolve_target_pr(args, prefix, run_kwargs)
            argv.extend(["--repo", repo, "--pr", str(number)])
        if getattr(args, "expected_revision", None) is not None:
            argv.extend(["--expected-revision", str(args.expected_revision)])
        if getattr(args, "confirm", False):
            argv.append("--confirm")
        return [*argv, *json_flag]
    if cmd in ("cursor", "diff", "threads"):
        repo, number = resolve_target_pr(args, prefix, run_kwargs)
        if cmd == "cursor":
            return [*prefix, "pr-watch", "cursor", repo, str(number)]
        return [*prefix, "pr-watch", cmd, repo, str(number), "--json"]
    if cmd == "comment":
        if getattr(args, "repo", None) is not None or getattr(args, "number", None) is not None:
            raise ValueError(
                "comment with explicit --repo/--number requires --expected-head and --operation-id; "
                "omit --repo/--number to comment on the active worktree PR"
            )
        raw_body = _read_text_arg(args)
        allow = bool(getattr(args, "allow_mentions", False))
        body = raw_body if allow else sanitize_outbound_mentions(raw_body)
        return [*prefix, "pr-comment", body, *json_flag]
    if cmd == "review":
        if getattr(args, "repo", None) is not None or getattr(args, "number", None) is not None:
            raise ValueError(
                "review with explicit --repo/--number requires --expected-head and --operation-id; "
                "omit --repo/--number to review the active worktree PR"
            )
        event = str(getattr(args, "event", "") or "").upper()
        event_flag = {
            "APPROVE": "--approve",
            "APPROVED": "--approve",
            "REQUEST_CHANGES": "--request-changes",
            "CHANGES_REQUESTED": "--request-changes",
            "COMMENT": "--comment",
            "COMMENTED": "--comment",
        }.get(event)
        if not event_flag:
            raise ValueError(
                "review requires --approve, --request-changes, --comment, or "
                "--event APPROVE|REQUEST_CHANGES|COMMENT"
            )
        argv = [*prefix, "pr-review", event_flag]
        expected_head = str(getattr(args, "expected_head", "") or "").strip()
        if expected_head:
            argv.extend(["--expected-head", expected_head])
        raw_body = _read_text_arg(args, required=False)
        if raw_body:
            allow = bool(getattr(args, "allow_mentions", False))
            argv.extend(["--body", raw_body if allow else sanitize_outbound_mentions(raw_body)])
        return [*argv, *json_flag]
    if cmd in ("bar", "rounds"):
        extra = list(getattr(args, "passthrough", ()) or ())
        if extra and extra[0] == "--":
            extra = extra[1:]
        if getattr(args, "json", False) and "--json" not in extra:
            extra.append("--json")
        return [*prefix, "pr", cmd, *extra]
    if cmd == "research":
        argv = [*prefix, "pr-research"]
        if getattr(args, "repo", None):
            argv.append(str(args.repo))
        if getattr(args, "default_branch", None):
            argv.extend(["--default-branch", str(args.default_branch)])
        return [*argv, *json_flag]
    if cmd == "set":
        argv = [*prefix, "set-pr"]
        for attr, flag in (
            ("url", "--url"),
            ("number", "--number"),
            ("state", "--state"),
            ("provider", "--provider"),
            ("branch", "--branch"),
            ("pr", "--pr"),
            ("select_branch", "--select-branch"),
        ):
            val = getattr(args, attr, None)
            if val is not None:
                argv.extend([flag, str(val)])
        return [*argv, *json_flag]
    raise ValueError(f"unsupported worktree author verb: {cmd}")


def _read_text_arg(args: argparse.Namespace, *, required: bool = True) -> str:
    body_file = getattr(args, "body_file", None)
    if body_file:
        return Path(str(body_file)).read_text(encoding="utf-8")
    body = getattr(args, "body", None)
    if isinstance(body, str) and (body or not required):
        return body
    if required:
        raise ValueError("a non-empty --body or --body-file is required")
    return ""


def rewrite_worktree_wait_or_merge_positionals(tokens: Sequence[str]) -> list[str]:
    """Allow concise positional syntax like ``wait 42`` or ``merge owner/repo 42``."""
    return list(tokens)
