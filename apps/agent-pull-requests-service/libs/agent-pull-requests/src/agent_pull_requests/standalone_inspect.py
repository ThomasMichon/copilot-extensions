"""Standalone PR inspection verbs (diff, threads, bar, rounds, research, capabilities)."""

from __future__ import annotations

import argparse
import io
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from agent_cli_core import OutputFormat, emit_records

from .protocol_base import ProtocolError
from .protocol_file_helpers import (
    DEFAULT_FILE_MAX_BYTES,
    _parse_diff_git_header,
    normalize_diff_path_filters,
    normalize_file_path,
    split_lf_lines,
    validate_file_bounds,
    validate_file_ref,
)
from .standalone_subscriptions import (
    WatchRequest,
    enroll_for_read,
    enroll_for_review_lifecycle,
    resolve_state_root,
)


def _emit_records_safe(
    rows: list[dict[str, object]],
    *,
    fmt: OutputFormat,
    columns: Sequence[str] | None = None,
) -> None:
    """Emit records without crashing on non-UTF-8 consoles (e.g., Windows cp1252)."""
    enc = (getattr(sys.stdout, "encoding", None) or "").lower().replace("-", "_")
    if enc in {"utf_8", "utf8"}:
        emit_records(rows, fmt=fmt, columns=columns)
        return
    if fmt == "jsonl":
        for rec in rows:
            sys.stdout.write(json.dumps(dict(rec), separators=(",", ":"), ensure_ascii=True) + "\n")
        return
    if fmt == "table":
        buf = io.StringIO()
        emit_records(rows, fmt="table", columns=columns, stream=buf)
        target_enc = getattr(sys.stdout, "encoding", None) or "ascii"
        safe_text = buf.getvalue().encode(target_enc, errors="replace").decode(target_enc)
        sys.stdout.write(safe_text)
        return
    emit_records(rows, fmt=fmt, columns=columns)


def _preview_text(text: str, limit: int = 80) -> str:
    single = " ".join(text.split())
    if len(single) <= limit:
        return single
    return single[: limit - 3] + "..."


def _warn_incomplete_diff(repo: str, number: int, payload: dict[str, Any]) -> None:
    omitted = payload.get("omitted_files") or []
    is_truncated = bool(payload.get("truncated"))
    if is_truncated or omitted:
        parts: list[str] = []
        if omitted:
            parts.append(f"{len(omitted)} file(s) omitted")
        if is_truncated:
            parts.append("diff truncated")
        print(
            f"agent-pull-requests: warning: incomplete diff for {repo}#{number} "
            f"({', '.join(parts)}); pass --json for omitted_files details or --path to inspect specific files",
            file=sys.stderr,
        )


def normalize_diff_rows(repo: str, number: int, payload: dict[str, Any]) -> list[dict[str, object]]:
    """Build tabular/JSONL changed-file rows from a standalone ``get_diff`` payload."""
    omitted_by_path: dict[str, str] = {}
    for item in payload.get("omitted_files") or []:
        if isinstance(item, dict) and item.get("path"):
            omitted_by_path[str(item["path"]).lstrip("/")] = str(item.get("reason") or "")
    truncated = bool(payload.get("truncated", False))
    changed = payload.get("changed_files")
    rows: list[dict[str, object]] = []
    if isinstance(changed, list):
        for entry in changed:
            if not isinstance(entry, dict):
                continue
            path = str(entry.get("path") or "")
            if not path:
                continue
            rows.append({
                "repo": repo,
                "number": number,
                "path": path,
                "change_type": str(entry.get("change_type") or ""),
                "original_path": str(entry.get("original_path") or ""),
                "omitted_reason": omitted_by_path.get(path.lstrip("/"), ""),
                "truncated": truncated,
            })
        return rows
    diff_text = str(payload.get("diff") or "")
    sections: list[list[str]] = []
    current: list[str] | None = None
    for line in split_lf_lines(diff_text):
        if line.startswith("diff --git "):
            if current is not None:
                sections.append(current)
            current = [line]
        elif current is not None:
            current.append(line)
    if current is not None:
        sections.append(current)
    for sec in sections:
        parsed = _parse_diff_git_header(sec[0].rstrip("\r\n"))
        if parsed is None:
            continue
        a_path, b_path = parsed
        change_type = "edit"
        for hdr in sec[1:8]:
            if hdr.startswith("new file mode "):
                change_type = "add"
                break
            if hdr.startswith("deleted file mode "):
                change_type = "delete"
                break
            if hdr.startswith("rename from "):
                change_type = "rename"
                break
            if hdr.startswith("@@ "):
                break
        rows.append({
            "repo": repo,
            "number": number,
            "path": b_path or a_path,
            "change_type": change_type,
            "original_path": a_path if (a_path and b_path and a_path != b_path) else "",
            "omitted_reason": "",
            "truncated": truncated,
        })
    return rows


def normalize_thread_rows(repo: str, number: int, payload: dict[str, Any]) -> list[dict[str, object]]:
    """Build tabular/JSONL discussion rows covering inline threads, issue comments, and reviews."""
    rows: list[dict[str, object]] = []
    for t in payload.get("threads") or []:
        if not isinstance(t, dict):
            continue
        comments = [c for c in (t.get("comments") or []) if isinstance(c, dict)]
        first = comments[0] if comments else {}
        is_resolved = bool(t.get("is_resolved", False))
        raw_status = str(t.get("status") or ("resolved" if is_resolved else "active"))
        rows.append({
            "repo": repo,
            "number": number,
            "id": str(t.get("id") or ""),
            "kind": str(t.get("kind") or ("review_thread" if t.get("path") else "pr_thread")),
            "scope": str(t.get("scope") or ("inline" if t.get("path") else "pr")),
            "status": raw_status,
            "is_resolved": is_resolved,
            "path": str(t.get("path") or ""),
            "line": t.get("line"),
            "side": str(t.get("side") or ""),
            "author": str(first.get("author") or ""),
            "comment_count": len(comments),
            "preview": _preview_text(str(first.get("body") or "")),
            "created_at": str(first.get("created_at") or ""),
        })
    for ic in payload.get("issue_comments") or []:
        if not isinstance(ic, dict):
            continue
        rows.append({
            "repo": repo,
            "number": number,
            "id": str(ic.get("id") or ""),
            "kind": "issue_comment",
            "scope": "pr",
            "status": "comment",
            "is_resolved": False,
            "path": "",
            "line": None,
            "side": "",
            "author": str(ic.get("author") or ""),
            "comment_count": 1,
            "preview": _preview_text(str(ic.get("body") or "")),
            "created_at": str(ic.get("created_at") or ""),
        })
    for rev in payload.get("reviews") or []:
        if not isinstance(rev, dict):
            continue
        body = str(rev.get("body") or "")
        state = str(rev.get("state") or "").upper()
        if not body.strip() and state == "COMMENTED":
            continue
        rows.append({
            "repo": repo,
            "number": number,
            "id": str(rev.get("id") or ""),
            "kind": "review_summary",
            "scope": "pr",
            "status": state.lower() or "commented",
            "is_resolved": False,
            "path": "",
            "line": None,
            "side": "",
            "author": str(rev.get("author") or ""),
            "comment_count": 1,
            "preview": _preview_text(body) if body.strip() else state,
            "created_at": str(rev.get("submitted_at") or ""),
        })
    return rows


def run_diff(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    from . import standalone_cli

    raw_fmt = getattr(args, "out_format", None)
    json_flag = bool(getattr(args, "json", False))
    want_json = json_flag or raw_fmt in {"json", "jsonl"}
    root = resolve_state_root(explicit=state_root)
    try:
        raw_paths = tuple(getattr(args, "path", None) or ())
        path_filters = normalize_diff_path_filters(raw_paths) if raw_paths else ()
        repo, number, config, mc = standalone_cli.resolve_pr_target_with_master(args, verb="diff", state_root=root)
        m_cfg = getattr(args, "master_config", None)
        enroll_for_read(repo, number, config=config, watch_request=watch_request, state_root=root, master_config=m_cfg, master_client=mc)
        driver = standalone_cli.get_protocol_driver(config.protocol)
        from .pr_state_cache_ops import cached_get_diff

        payload = cached_get_diff(
            driver,
            repo,
            number,
            config=config,
            paths=path_filters,
            watch_request=watch_request,
            state_root=root,
            force_refresh=bool(getattr(args, "direct", False) or getattr(args, "refresh", False)),
        )
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        standalone_cli.emit_error(
            str(exc), json_mode=want_json, repo=getattr(args, "repo", None), number=getattr(args, "number", None),
        )
        return 2 if isinstance(exc, ValueError) else 1
    unsupported = payload.get("supported") is False or bool(payload.get("error"))
    if raw_fmt == "json" or (json_flag and raw_fmt is None):
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif unsupported:
        if raw_fmt == "jsonl":
            print(json.dumps(payload, sort_keys=True))
        else:
            print(
                f"agent-pull-requests: {payload.get('error') or f'diff acquisition is not supported for {config.protocol}'}",
                file=sys.stderr,
            )
    elif raw_fmt in {"table", "jsonl"}:
        rows = normalize_diff_rows(repo, number, payload)
        _emit_records_safe(
            rows,
            fmt=raw_fmt,
            columns=("path", "change_type", "original_path", "omitted_reason"),
        )
        _warn_incomplete_diff(repo, number, payload)
    else:
        print(str(payload.get("diff") or ""))
        _warn_incomplete_diff(repo, number, payload)
    return 1 if unsupported else 0


def run_file(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    from . import standalone_cli

    json_mode = bool(getattr(args, "json", False))
    root = resolve_state_root(explicit=state_root)
    try:
        rel_path = normalize_file_path(str(getattr(args, "path", "") or ""))
        norm_ref, is_sha = validate_file_ref(str(getattr(args, "ref", "head") or "head"))
        max_bytes, start_line, end_line = validate_file_bounds(
            max_bytes=getattr(args, "max_bytes", None),
            start_line=getattr(args, "start_line", None),
            end_line=getattr(args, "end_line", None),
        )
        repo, number, config, mc = standalone_cli.resolve_target_with_master(
            args, verb="file", require_number=not is_sha, state_root=root,
        )
        m_cfg = getattr(args, "master_config", None)
        if number is not None:
            enroll_for_read(repo, number, config=config, watch_request=watch_request, state_root=root, master_config=m_cfg, master_client=mc)
        driver = standalone_cli.get_protocol_driver(config.protocol)
        from .pr_state_cache_ops import cached_get_file

        payload = cached_get_file(
            driver,
            repo,
            number,
            rel_path,
            ref=norm_ref,
            is_sha=is_sha,
            start_line=start_line,
            end_line=end_line,
            max_bytes=max_bytes or DEFAULT_FILE_MAX_BYTES,
            config=config,
            watch_request=watch_request,
            state_root=root,
            force_refresh=bool(getattr(args, "direct", False) or getattr(args, "refresh", False)),
        )
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        standalone_cli.emit_error(
            str(exc), json_mode=json_mode, repo=getattr(args, "repo", None), number=getattr(args, "number", None),
        )
        return 2 if isinstance(exc, ValueError) else 1
    if json_mode:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    if payload.get("binary"):
        print(
            f"agent-pull-requests: {payload.get('path') or rel_path} is binary ({payload.get('size_bytes', 0)} bytes)",
            file=sys.stderr,
        )
        return 1
    content = str(payload.get("content") or "")
    if content:
        sys.stdout.write(content)
        if not content.endswith("\n"):
            sys.stdout.write("\n")
    return 0


def run_threads(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    from . import standalone_cli

    raw_fmt = getattr(args, "out_format", None)
    json_flag = bool(getattr(args, "json", False))
    want_json = json_flag or raw_fmt in {"json", "jsonl"}
    root = resolve_state_root(explicit=state_root)
    try:
        repo, number, config, mc = standalone_cli.resolve_pr_target_with_master(args, verb="threads", state_root=root, allow_branch_discovery=True)
        m_cfg = getattr(args, "master_config", None)
        enroll_for_review_lifecycle(repo, number, config=config, watch_request=watch_request, state_root=root, master_config=m_cfg, master_client=mc)
        from .pr_state_cache_ops import cached_get_threads

        payload = cached_get_threads(
            standalone_cli.get_protocol_driver(config.protocol),
            repo,
            number,
            config=config,
            watch_request=watch_request,
            state_root=root,
            force_refresh=bool(getattr(args, "direct", False) or getattr(args, "refresh", False)),
        )
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        standalone_cli.emit_error(
            str(exc), json_mode=want_json, repo=getattr(args, "repo", None), number=getattr(args, "number", None),
        )
        return 2 if isinstance(exc, ValueError) else 1
    if raw_fmt == "json" or (json_flag and raw_fmt is None):
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif raw_fmt in {"table", "jsonl"}:
        rows = normalize_thread_rows(repo, number, payload)
        _emit_records_safe(
            rows,
            fmt=raw_fmt,
            columns=("id", "kind", "status", "path", "line", "author", "preview"),
        )
    else:
        t_count = len(payload.get("threads") or [])
        ic_count = len(payload.get("issue_comments") or [])
        rv_count = len(payload.get("reviews") or [])
        extras: list[str] = []
        if ic_count:
            extras.append(f"{ic_count} issue comment(s)")
        if rv_count:
            extras.append(f"{rv_count} review(s)")
        suffix = f" (+ {', '.join(extras)})" if extras else ""
        print(f"{t_count} thread(s){suffix} on {repo}#{number}")
    if raw_fmt != "json" and not (json_flag and raw_fmt is None):
        any_truncated = bool(
            payload.get("threads_truncated")
            or payload.get("issue_comments_truncated")
            or payload.get("reviews_truncated")
            or any(
                isinstance(t, dict) and t.get("comments_truncated")
                for t in (payload.get("threads") or [])
            )
        )
        if any_truncated:
            print(
                f"agent-pull-requests: warning: discussion list for {repo}#{number} was truncated; "
                "pass --json for truncation flags",
                file=sys.stderr,
            )
    return 0


def run_bar(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    """Fail closed rather than substituting a partial readiness check without current-head reviewer clauses."""
    from .standalone_cli import emit_error

    del watch_request, state_root
    emit_error(
        "standalone merge-bar evaluation requires current-head reviewer-evidence and finding clauses "
        "(--worktrees-command); refusing to report a partial check as PASS",
        json_mode=bool(getattr(args, "json", False)),
        repo=getattr(args, "repo", None),
        number=getattr(args, "number", None),
    )
    return 2


def run_rounds(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    """Fail closed rather than substituting thread counts for review-round convergence telemetry."""
    from .standalone_cli import emit_error

    del watch_request, state_root
    emit_error(
        "standalone rounds convergence evaluation is not supported without --worktrees-command; "
        "refusing to report unrelated thread counts as round convergence",
        json_mode=bool(getattr(args, "json", False)),
        repo=getattr(args, "repo", None),
        number=getattr(args, "number", None),
    )
    return 2


def run_research(args: argparse.Namespace) -> int:
    """Fail closed rather than presenting static local config defaults as live provider research."""
    from .standalone_cli import emit_error

    emit_error(
        "standalone live provider branch-protection research is not supported without --worktrees-command; "
        "use `agent-pull-requests subscriptions resolve-config` to inspect resolved local PR configuration",
        json_mode=bool(getattr(args, "json", False)),
        repo=getattr(args, "repo", None),
    )
    return 2


def run_author_capabilities(args: argparse.Namespace, *, state_root: Path | None = None) -> int:
    from .standalone_cli import emit_error, resolve_target

    json_mode = bool(getattr(args, "json", False))
    root = resolve_state_root(explicit=state_root)
    try:
        repo, _, config = resolve_target(
            args, verb="author-capabilities", require_number=False, state_root=root,
        )
        payload: dict[str, Any] = {
            "schema": "agent-pull-requests.standalone-capabilities",
            "version": 1,
            "standalone": True,
            "repo": repo,
            "provider": config.protocol,
            "api_base": config.api_base,
            "perspective": config.perspective,
            "operations": {
                "qualified-create": True,
                "metadata-update": True,
                "draft-ready": True,
                "reviewer-request": True,
                "comment-post": True,
                "review-submit": True,
                "thread-resolve": config.protocol in {"github", "azure-devops"},
                "thread-reopen": config.protocol in {"github", "azure-devops"},
                "pr-close": True,
                "source-push": True,
            },
        }
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        emit_error(str(exc), json_mode=json_mode, repo=getattr(args, "repo", None))
        return 2 if isinstance(exc, ValueError) else 1
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def run_bundle(
    args: argparse.Namespace,
    *,
    watch_request: WatchRequest | None = None,
    state_root: Path | None = None,
) -> int:
    """Fetch PR status, checks, threads, and diff concurrently with caching and incremental refresh."""
    from .pr_state_cache_ops import cached_get_bundle
    from .protocol_base import ResolvedToken
    from .protocol_drivers import get_protocol_driver
    from .standalone_cli import emit_error, resolve_pr_target

    json_mode = bool(getattr(args, "json", False))
    root = resolve_state_root(explicit=state_root)
    try:
        raw_paths = tuple(str(p) for p in (getattr(args, "paths", None) or ()))
        path_filters = normalize_diff_path_filters(raw_paths) if raw_paths else ()
        include_checks = not bool(getattr(args, "no_checks", False))
        include_threads = not bool(getattr(args, "no_threads", False))
        include_diff = not bool(getattr(args, "no_diff", False))
        repo, number, config = resolve_pr_target(args, verb="bundle", state_root=root)
        driver = get_protocol_driver(config.protocol)
        resolved_tok: ResolvedToken | None = None
        resolver = getattr(driver, "resolve_token", None)
        if callable(resolver):
            cand = resolver(config)
            if isinstance(cand, ResolvedToken):
                resolved_tok = cand
        results = cached_get_bundle(
            driver,
            repo,
            number,
            config=config,
            include_checks=include_checks,
            include_threads=include_threads,
            include_diff=include_diff,
            paths=path_filters,
            watch_request=watch_request,
            state_root=root,
            token=resolved_tok,
            force_refresh=bool(getattr(args, "direct", False) or getattr(args, "refresh", False)),
        )

        if isinstance(results.get("checks"), dict):
            from .policy_extensions import ensure_checks_policy_evaluated

            raw_status = results.get("status")
            results["checks"] = ensure_checks_policy_evaluated(
                results["checks"],
                config=config,
                driver=driver,
                repo=repo,
                number=number,
                status=raw_status if isinstance(raw_status, dict) else None,
                token=resolved_tok,
            )

        enroll_for_review_lifecycle(
            repo, number, config=config, watch_request=watch_request, state_root=root,
        )
        payload: dict[str, Any] = {
            "ok": True,
            "repo": repo,
            "number": number,
            "provider": config.protocol,
            "status": results.get("status"),
            "checks": results.get("checks"),
            "threads": results.get("threads"),
            "diff": results.get("diff"),
        }
        if isinstance(payload.get("diff"), dict):
            _warn_incomplete_diff(repo, number, payload["diff"])
    except (ValueError, RuntimeError, ProtocolError, OSError) as exc:
        emit_error(
            str(exc),
            json_mode=json_mode,
            repo=getattr(args, "repo", None),
            number=getattr(args, "number", None),
        )
        return 2 if isinstance(exc, ValueError) else 1
    if json_mode:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        raw_st = payload.get("status")
        raw_ch = payload.get("checks")
        raw_th = payload.get("threads")
        raw_df = payload.get("diff")
        st: dict[str, Any] = raw_st if isinstance(raw_st, dict) else {}
        ch: dict[str, Any] = raw_ch if isinstance(raw_ch, dict) else {}
        th: dict[str, Any] = raw_th if isinstance(raw_th, dict) else {}
        df: dict[str, Any] = raw_df if isinstance(raw_df, dict) else {}
        print(
            f"{repo}#{number} ({config.protocol}): state={st.get('state') or 'unknown'} "
            f"checks={ch.get('state') or 'skipped'} "
            f"threads={len(th.get('threads') or []) if th else 'skipped'} "
            f"diff_bytes={len(str(df.get('diff') or '')) if df else 'skipped'}"
        )
    return 0
