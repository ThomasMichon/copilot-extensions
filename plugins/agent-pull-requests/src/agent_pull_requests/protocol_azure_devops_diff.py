"""Azure DevOps PR iteration lineage, bounded unified diff synthesis, and file reads."""

from __future__ import annotations

import difflib
import json
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
import re
from typing import Any
from urllib.parse import quote, urlencode

from .github_contract import parse_repo_slug
from .protocol_ado_auth_cache import invalidate_ado_aad_on_auth_rejection
from .protocol_azure_devops_helpers import ado_error_detail as _error_detail
from .protocol_base import (
    ProtocolError,
    ResolvedToken,
    http_request,
    is_transient_status,
)
from .protocol_file_helpers import (
    DEFAULT_FILE_MAX_BYTES,
    MAX_FILE_READ_BYTES,
    build_file_payload,
    is_binary_bytes,
    normalize_diff_path_filters,
    normalize_file_path,
    split_lf_lines,
    validate_file_bounds,
    validate_file_ref,
)
from .repo_config import ResolvedRepoConfig

_API_VERSION = "api-version=7.1"
DEFAULT_ADO_DIFF_MAX_FILE_BYTES = 262_144
DEFAULT_ADO_DIFF_MAX_TOTAL_BYTES = 1_048_576
DEFAULT_ADO_DIFF_MAX_FILES = 50
DEFAULT_ADO_DIFF_MAX_LINE_WORK = 4_000_000
DEFAULT_ADO_DIFF_MAX_WORKERS = 6
_HUNK_HDR_RE = re.compile(r"^@@ -(\d+)(,\d+)? \+(\d+)(,\d+)? @@(.*)$")


def ado_repo_api_base(driver: Any, config: ResolvedRepoConfig, repo: str) -> str:
    project, name = parse_repo_slug(repo)
    org = driver._org_base(config)
    return f"{org}/{quote(project, safe='')}/_apis/git/repositories/{quote(name, safe='')}"


def _commit_id(obj: Any) -> str:
    if isinstance(obj, dict):
        return str(obj.get("commitId") or "").strip()
    return ""


def _latest_iteration_entry(iterations: list[Any]) -> dict[str, Any] | None:
    valid = [
        item for item in iterations
        if isinstance(item, dict) and type(item.get("id")) is int and item["id"] > 0
    ]
    if valid:
        return max(valid, key=lambda item: int(item["id"]))
    for item in reversed(iterations):
        if isinstance(item, dict):
            return item
    return None


def fetch_ado_pr_lineage(
    driver: Any,
    repo: str,
    number: int,
    *,
    config: ResolvedRepoConfig,
    token: ResolvedToken,
    pr: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Fetch latest PR iteration id, source/target commits, and exact merge base (common commit)."""
    iters_url = f"{driver._pr_base(config, repo)}/{number}/iterations?{_API_VERSION}"
    status, iters_data = driver._request("GET", iters_url, token=token)
    if status != 200 or not isinstance(iters_data, dict):
        raise ProtocolError(
            f"Azure DevOps PR #{number} iterations failed (HTTP {status}): {_error_detail(iters_data)}",
            transient=is_transient_status(status),
            http_status=status,
        )
    iterations = iters_data.get("value") or []
    latest = _latest_iteration_entry(iterations) if isinstance(iterations, list) else None
    if latest is None:
        return {
            "iteration_id": None,
            "source_sha": "",
            "target_sha": "",
            "common_commit": "",
        }
    raw_id = latest.get("id")
    iteration_id = int(raw_id) if type(raw_id) is int and raw_id > 0 else 1
    source_sha = _commit_id(latest.get("sourceRefCommit"))
    target_sha = _commit_id(latest.get("targetRefCommit"))
    common_commit = _commit_id(latest.get("commonRefCommit"))

    if not source_sha or not target_sha:
        pr_obj = pr if pr is not None else driver._fetch_pr_raw(repo, number, config=config, token=token)
        if not source_sha:
            source_sha = _commit_id(pr_obj.get("lastMergeSourceCommit"))
        if not target_sha:
            target_sha = _commit_id(pr_obj.get("lastMergeTargetCommit"))

    if not common_commit and source_sha and target_sha:
        repo_base = ado_repo_api_base(driver, config, repo)
        query = urlencode({
            "baseVersion": target_sha,
            "baseVersionType": "commit",
            "targetVersion": source_sha,
            "targetVersionType": "commit",
            "diffCommonCommit": "true",
            "$top": "1",
            "api-version": "7.1",
        })
        d_status, d_data = driver._request("GET", f"{repo_base}/diffs/commits?{query}", token=token)
        if d_status == 200 and isinstance(d_data, dict):
            common_commit = str(d_data.get("commonCommit") or "").strip()
        elif d_status != 404:
            raise ProtocolError(
                f"Azure DevOps PR #{number} merge-base lookup failed (HTTP {d_status}): {_error_detail(d_data)}",
                transient=is_transient_status(d_status),
                http_status=d_status,
            )

    return {
        "iteration_id": iteration_id,
        "source_sha": source_sha,
        "target_sha": target_sha,
        "common_commit": common_commit,
    }


def _fetch_ado_blob(
    driver: Any,
    repo: str,
    path: str,
    commit_sha: str,
    *,
    max_bytes: int,
    config: ResolvedRepoConfig,
    token: ResolvedToken,
) -> tuple[bytes | None, str]:
    """Fetch bounded raw file bytes from ADO Git Items API with sign-in and folder guards."""
    ado_path = "/" + path.lstrip("/")
    repo_base = ado_repo_api_base(driver, config, repo)
    query = urlencode({
        "path": ado_path,
        "versionDescriptor.version": commit_sha,
        "versionDescriptor.versionType": "commit",
        "$format": "octetStream",
        "api-version": "7.1",
    })
    url = f"{repo_base}/items?{query}"
    headers = dict(driver._headers(token))
    headers["Accept"] = "application/octet-stream"
    try:
        status, raw, resp_headers = http_request(
            "GET", url, headers=headers, max_bytes=max_bytes,
        )
    except ProtocolError as exc:
        if exc.http_status in (203, 401):
            invalidate_ado_aad_on_auth_rejection(exc.http_status, "", token)
        if f"exceeded {max_bytes}-byte budget" in str(exc) and exc.http_status in (200, 206):
            return None, "file_too_large"
        raise
    ct = str(resp_headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if invalidate_ado_aad_on_auth_rejection(status, ct, token):
        raise ProtocolError(
            f"Azure DevOps returned a sign-in page instead of file content (HTTP {status}); "
            "credentials were not accepted — re-authenticate or refresh token",
            transient=False,
            http_status=status,
        )
    if status == 404:
        return None, "not_found"
    if status != 200:
        detail = raw.decode("utf-8", errors="replace").strip()[:300]
        raise ProtocolError(
            f"Azure DevOps item read failed for {ado_path!r} at {commit_sha} (HTTP {status}): {detail}",
            transient=is_transient_status(status),
            http_status=status,
        )
    if ct == "application/zip":
        return None, "is_directory"
    if ct == "application/json":
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            parsed = None
        if isinstance(parsed, dict) and (
            parsed.get("isFolder") is True
            or str(parsed.get("gitObjectType") or "").lower() == "tree"
        ):
            return None, "is_directory"
    return raw, ""


def _change_tokens(change_type: str) -> frozenset[str]:
    return frozenset(
        tok.strip().lower() for tok in change_type.split(",") if tok.strip()
    )


def _normalize_git_mode(raw: Any) -> str:
    if isinstance(raw, int):
        text = oct(raw).removeprefix("0o")
    elif isinstance(raw, str):
        text = raw.strip()
    else:
        return ""
    return text if len(text) == 6 and all(ch in "01234567" for ch in text) else ""


def _shift_hunk_header(line: str, offset: int) -> str:
    if offset <= 0 or not line.startswith("@@ "):
        return line
    body = line.rstrip("\n")
    nl = "\n" if line.endswith("\n") else ""
    m = _HUNK_HDR_RE.match(body)
    if m is None:
        return line
    s1 = int(m.group(1)) + offset
    c1 = m.group(2) or ""
    s2 = int(m.group(3)) + offset
    c2 = m.group(4) or ""
    tail = m.group(5) or ""
    return f"@@ -{s1}{c1} +{s2}{c2} @@{tail}{nl}"


def _bounded_unified_diff(
    base_lines: list[str],
    head_lines: list[str],
    *,
    fromfile: str,
    tofile: str,
    context: int = 3,
    max_line_work: int = DEFAULT_ADO_DIFF_MAX_LINE_WORK,
) -> tuple[list[str] | None, bool]:
    """Run ``difflib.unified_diff`` on the trimmed changed window with bounded quadratic work."""
    n_base = len(base_lines)
    n_head = len(head_lines)
    lo = 0
    limit = min(n_base, n_head)
    while lo < limit and base_lines[lo] == head_lines[lo]:
        lo += 1
    suffix = 0
    rem = limit - lo
    while suffix < rem and base_lines[n_base - 1 - suffix] == head_lines[n_head - 1 - suffix]:
        suffix += 1
    if lo == n_base and lo == n_head:
        return [], False

    ctx_lo = max(0, lo - context)
    base_hi = min(n_base, n_base - suffix + context)
    head_hi = min(n_head, n_head - suffix + context)
    if (base_hi - ctx_lo) * (head_hi - ctx_lo) > max_line_work:
        return None, True

    raw = list(
        difflib.unified_diff(
            base_lines[ctx_lo:base_hi],
            head_lines[ctx_lo:head_hi],
            fromfile=fromfile,
            tofile=tofile,
            n=context,
        )
    )
    if ctx_lo > 0:
        raw = [_shift_hunk_header(line, ctx_lo) for line in raw]
    return raw, False


def _synthesize_unified_diff(
    old_rel: str,
    new_rel: str,
    base_bytes: bytes,
    head_bytes: bytes,
    *,
    is_add: bool,
    is_delete: bool,
    is_rename: bool,
    base_mode: str = "",
    head_mode: str = "",
    max_line_work: int = DEFAULT_ADO_DIFF_MAX_LINE_WORK,
) -> tuple[str, str | None]:
    """Synthesize one git-formatted unified diff section, detecting binary content."""
    if is_binary_bytes(base_bytes) or is_binary_bytes(head_bytes):
        a_lbl = "/dev/null" if is_add else f"a/{old_rel}"
        b_lbl = "/dev/null" if is_delete else f"b/{new_rel}"
        marker = f"diff --git a/{old_rel} b/{new_rel}\nBinary files {a_lbl} and {b_lbl} differ\n"
        return marker, "binary"

    base_lines = split_lf_lines(base_bytes.decode("utf-8"))
    head_lines = split_lf_lines(head_bytes.decode("utf-8"))
    fromfile = "/dev/null" if is_add else f"a/{old_rel}"
    tofile = "/dev/null" if is_delete else f"b/{new_rel}"

    header_parts = [f"diff --git a/{old_rel} b/{new_rel}\n"]
    if is_add:
        if head_mode:
            header_parts.append(f"new file mode {head_mode}\n")
    elif is_delete:
        if base_mode:
            header_parts.append(f"deleted file mode {base_mode}\n")
    else:
        if base_mode and head_mode and base_mode != head_mode:
            header_parts.append(f"old mode {base_mode}\n")
            header_parts.append(f"new mode {head_mode}\n")
        if is_rename and old_rel != new_rel:
            if base_lines == head_lines:
                header_parts.append("similarity index 100%\n")
            header_parts.append(f"rename from {old_rel}\n")
            header_parts.append(f"rename to {new_rel}\n")

    raw_diff, too_complex = _bounded_unified_diff(
        base_lines, head_lines, fromfile=fromfile, tofile=tofile,
        context=3, max_line_work=max_line_work,
    )
    if too_complex or raw_diff is None:
        return "", "diff_complexity_exceeded"
    if not raw_diff:
        if is_add or is_delete:
            header_parts.append(f"--- {fromfile}\n+++ {tofile}\n")
            return "".join(header_parts), None
        if (is_rename and old_rel != new_rel) or (base_mode and head_mode and base_mode != head_mode):
            return "".join(header_parts), None
        return "", "mode_or_metadata_only"

    out_lines: list[str] = list(header_parts)
    for idx, line in enumerate(raw_diff):
        if line.endswith("\n"):
            out_lines.append(line)
        else:
            out_lines.append(line + "\n")
            if idx >= 2 and not line.startswith("@@"):
                out_lines.append("\\ No newline at end of file\n")
    return "".join(out_lines), None


def _collect_iteration_changes(
    driver: Any,
    repo: str,
    number: int,
    iteration_id: int,
    *,
    config: ResolvedRepoConfig,
    token: ResolvedToken,
) -> tuple[list[dict[str, str]], bool]:
    changed_files: list[dict[str, str]] = []
    skip = 0
    top = 100
    truncated = False
    max_pages = 20
    for page in range(max_pages):
        changes_url = (
            f"{driver._pr_base(config, repo)}/{number}/iterations/{iteration_id}/changes"
            f"?{_API_VERSION}&$top={top}&$skip={skip}"
        )
        c_status, c_data = driver._request("GET", changes_url, token=token)
        if c_status != 200 or not isinstance(c_data, dict):
            raise ProtocolError(
                f"Azure DevOps PR #{number} changes failed (HTTP {c_status}): {_error_detail(c_data)}",
                transient=is_transient_status(c_status),
                http_status=c_status,
            )
        for entry in c_data.get("changeEntries") or []:
            if not isinstance(entry, dict):
                continue
            item = entry.get("item")
            item_dict = item if isinstance(item, dict) else {}
            if item_dict.get("isFolder") is True or str(item_dict.get("gitObjectType") or "").lower() == "tree":
                continue
            raw_path = str(item_dict.get("path") or "").strip()
            original_path = str(
                entry.get("originalPath")
                or entry.get("sourceServerItem")
                or item_dict.get("originalPath")
                or ""
            ).strip()
            effective_path = raw_path or original_path
            if not effective_path:
                continue
            rec: dict[str, str] = {
                "path": effective_path,
                "change_type": str(entry.get("changeType") or ""),
            }
            if raw_path and original_path and original_path != raw_path:
                rec["original_path"] = original_path
            head_mode = _normalize_git_mode(item_dict.get("mode") or entry.get("mode"))
            base_mode = _normalize_git_mode(
                item_dict.get("originalMode") or entry.get("originalMode")
            )
            if head_mode:
                rec["mode"] = head_mode
            if base_mode:
                rec["original_mode"] = base_mode
            changed_files.append(rec)
        raw_next_skip = c_data.get("nextSkip")
        raw_next_top = c_data.get("nextTop")
        if isinstance(raw_next_skip, int) and raw_next_skip > skip:
            if page + 1 >= max_pages:
                truncated = True
                break
            skip = raw_next_skip
            if isinstance(raw_next_top, int) and raw_next_top > 0:
                top = raw_next_top
            continue
        break
    return changed_files, truncated


def fetch_ado_diff(
    driver: Any,
    repo: str,
    number: int,
    *,
    paths: tuple[str, ...] = (),
    max_file_bytes: int = DEFAULT_ADO_DIFF_MAX_FILE_BYTES,
    max_total_bytes: int = DEFAULT_ADO_DIFF_MAX_TOTAL_BYTES,
    max_files: int = DEFAULT_ADO_DIFF_MAX_FILES,
    max_workers: int = DEFAULT_ADO_DIFF_MAX_WORKERS,
    config: ResolvedRepoConfig,
    token: ResolvedToken | None = None,
) -> dict[str, Any]:
    """Synthesize a bounded unified diff for an Azure DevOps PR from iteration changes and Git items."""
    path_filters = normalize_diff_path_filters(paths) if paths else ()
    tok = driver._token(config, token)
    lineage = fetch_ado_pr_lineage(driver, repo, number, config=config, token=tok)
    iteration_id = lineage["iteration_id"]
    source_sha = lineage["source_sha"]
    target_sha = lineage["target_sha"]
    common_commit = lineage["common_commit"]
    if iteration_id is None:
        empty_payload: dict[str, Any] = {
            "repo": repo,
            "number": number,
            "provider": "azure-devops",
            "supported": True,
            "iteration_id": None,
            "source_sha": "",
            "target_sha": "",
            "common_commit": "",
            "diff": "",
            "changed_files": [],
            "omitted_files": [],
            "truncated": False,
        }
        if path_filters:
            empty_payload["path_filter"] = list(path_filters)
        return empty_payload

    all_changed, pages_truncated = _collect_iteration_changes(
        driver, repo, number, iteration_id, config=config, token=tok,
    )
    if path_filters:
        wanted = set(path_filters)
        changed_files = [
            entry for entry in all_changed
            if entry["path"].lstrip("/") in wanted
            or entry.get("original_path", "").lstrip("/") in wanted
        ]
    else:
        changed_files = all_changed

    # Track renamed-from paths so split sourceRename delete entries don't duplicate a rename hunk.
    rename_sources = {
        entry["original_path"].lstrip("/")
        for entry in changed_files
        if entry.get("original_path")
    }

    base_commit = common_commit
    diff_parts: list[str] = []
    omitted_files: list[dict[str, str]] = []
    total_bytes = 0
    attempted_count = 0
    truncated = pages_truncated
    budget_exhausted = False

    # Pass 1: classify candidates deterministically before issuing bounded concurrent blob GETs.
    candidates: list[tuple[dict[str, str], bool, bool, bool, bool, bool]] = []
    overflow_omitted: list[dict[str, str]] = []
    for entry in changed_files:
        path = entry["path"]
        orig_path = entry.get("original_path", "")
        tokens = _change_tokens(entry.get("change_type", ""))
        is_source_rename_only = (
            "sourcerename" in tokens and "edit" not in tokens and "add" not in tokens
        )
        if is_source_rename_only and path.lstrip("/") in rename_sources:
            continue
        if attempted_count >= max_files:
            overflow_omitted.append({"path": path, "reason": "max_files_exceeded"})
            truncated = True
            continue
        is_add = "add" in tokens and "rename" not in tokens
        is_delete = "delete" in tokens and "rename" not in tokens and "edit" not in tokens
        is_rename = ("rename" in tokens and "sourcerename" not in tokens) or bool(orig_path)
        need_base = not is_add
        need_head = not is_delete
        if (need_base and not base_commit) or (need_head and not source_sha):
            omitted_files.append({"path": path, "reason": "missing_commit_sha"})
            continue
        attempted_count += 1
        candidates.append((entry, is_add, is_delete, is_rename, need_base, need_head))

    def _fetch_pair(
        cand: tuple[dict[str, str], bool, bool, bool, bool, bool],
    ) -> tuple[bytes | None, str, bytes | None, str]:
        entry, _is_add, _is_delete, _is_rename, need_base, need_head = cand
        path = entry["path"]
        orig_path = entry.get("original_path", "")
        b_raw: bytes | None = b""
        b_reason = ""
        if need_base:
            b_raw, b_reason = _fetch_ado_blob(
                driver, repo, orig_path or path, base_commit,
                max_bytes=max_file_bytes, config=config, token=tok,
            )
            if b_raw is None:
                return None, b_reason, b"", ""
        h_raw: bytes | None = b""
        h_reason = ""
        if need_head:
            h_raw, h_reason = _fetch_ado_blob(
                driver, repo, path, source_sha,
                max_bytes=max_file_bytes, config=config, token=tok,
            )
        return b_raw, b_reason, h_raw, h_reason

    def _consume_pair(
        cand: tuple[dict[str, str], bool, bool, bool, bool, bool],
        fetched: tuple[bytes | None, str, bytes | None, str],
    ) -> None:
        nonlocal total_bytes, truncated, budget_exhausted
        entry, is_add, is_delete, is_rename, _nb, _nh = cand
        b_raw, b_reason, h_raw, h_reason = fetched
        path = entry["path"]
        orig_path = entry.get("original_path", "")
        if b_raw is None:
            if b_reason == "is_directory":
                return
            reason = "blob_unavailable" if b_reason == "not_found" else b_reason
            omitted_files.append({"path": path, "reason": reason})
            return
        if h_raw is None:
            if h_reason == "is_directory":
                return
            reason = "blob_unavailable" if h_reason == "not_found" else h_reason
            omitted_files.append({"path": path, "reason": reason})
            return

        old_rel = (orig_path or path).lstrip("/")
        new_rel = path.lstrip("/")
        hunk, omit_reason = _synthesize_unified_diff(
            old_rel, new_rel, b_raw, h_raw,
            is_add=is_add, is_delete=is_delete, is_rename=is_rename,
            base_mode=entry.get("original_mode", ""),
            head_mode=entry.get("mode", ""),
        )
        if hunk:
            hunk_bytes = len(hunk.encode("utf-8"))
            if total_bytes + hunk_bytes > max_total_bytes:
                omitted_files.append({"path": path, "reason": "diff_budget_exceeded"})
                truncated = True
                budget_exhausted = True
                return
            diff_parts.append(hunk)
            total_bytes += hunk_bytes
        if omit_reason:
            omitted_files.append({"path": path, "reason": omit_reason})

    # Pass 2: consume blob GETs in deterministic order via a bounded in-flight window so
    # exhausting max_total_bytes stops further scheduling and ignores unused post-budget results.
    worker_count = max(1, min(int(max_workers), len(candidates))) if candidates else 1
    if worker_count > 1:
        next_idx = 0
        in_flight: deque[
            tuple[
                tuple[dict[str, str], bool, bool, bool, bool, bool],
                Future[tuple[bytes | None, str, bytes | None, str]],
            ]
        ] = deque()
        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            while next_idx < len(candidates) and len(in_flight) < worker_count:
                cand = candidates[next_idx]
                in_flight.append((cand, pool.submit(_fetch_pair, cand)))
                next_idx += 1
            while in_flight:
                cand, fut = in_flight.popleft()
                if budget_exhausted:
                    fut.cancel()
                    omitted_files.append({"path": cand[0]["path"], "reason": "diff_budget_exceeded"})
                    truncated = True
                    continue
                _consume_pair(cand, fut.result())
                if not budget_exhausted and next_idx < len(candidates):
                    nxt = candidates[next_idx]
                    in_flight.append((nxt, pool.submit(_fetch_pair, nxt)))
                    next_idx += 1
            while next_idx < len(candidates):
                omitted_files.append({"path": candidates[next_idx][0]["path"], "reason": "diff_budget_exceeded"})
                truncated = True
                next_idx += 1
    else:
        for cand in candidates:
            if budget_exhausted:
                omitted_files.append({"path": cand[0]["path"], "reason": "diff_budget_exceeded"})
                truncated = True
                continue
            _consume_pair(cand, _fetch_pair(cand))

    if overflow_omitted:
        if budget_exhausted:
            omitted_files.extend(
                {"path": item["path"], "reason": "diff_budget_exceeded"} for item in overflow_omitted
            )
        else:
            omitted_files.extend(overflow_omitted)

    payload: dict[str, Any] = {
        "repo": repo,
        "number": number,
        "provider": "azure-devops",
        "supported": True,
        "iteration_id": iteration_id,
        "source_sha": source_sha,
        "target_sha": target_sha,
        "common_commit": common_commit,
        "diff": "".join(diff_parts),
        "changed_files": changed_files,
        "omitted_files": omitted_files,
        "truncated": truncated,
    }
    if path_filters:
        payload["path_filter"] = list(path_filters)
    return payload


def fetch_ado_file(
    driver: Any,
    repo: str,
    number: int | None,
    path: str,
    *,
    ref: str = "head",
    start_line: int | None = None,
    end_line: int | None = None,
    max_bytes: int = DEFAULT_FILE_MAX_BYTES,
    config: ResolvedRepoConfig,
    token: ResolvedToken | None = None,
) -> dict[str, Any]:
    """Read bounded file text from Azure DevOps at PR head, merge base, target, or explicit SHA."""
    rel_path = normalize_file_path(path)
    norm_ref, is_sha = validate_file_ref(ref)
    bound_bytes, s_line, e_line = validate_file_bounds(
        max_bytes=max_bytes, start_line=start_line, end_line=end_line,
    )
    tok = driver._token(config, token)
    if is_sha:
        commit_sha = norm_ref
    else:
        if number is None or type(number) is not int or number < 1:
            raise ValueError(f"--number is required when --ref is {norm_ref!r}")
        lineage = fetch_ado_pr_lineage(driver, repo, number, config=config, token=tok)
        if norm_ref == "head":
            commit_sha = lineage["source_sha"]
        elif norm_ref == "target":
            commit_sha = lineage["target_sha"]
        else:
            commit_sha = lineage["common_commit"]
            if not commit_sha:
                raise ProtocolError(
                    f"Azure DevOps PR #{number} exact merge base is unavailable for --ref 'base'; "
                    "use --ref target or an explicit commit SHA"
                )
        if not commit_sha:
            raise ProtocolError(
                f"Azure DevOps PR #{number} did not expose a commit SHA for --ref {norm_ref!r}"
            )

    raw, reason = _fetch_ado_blob(
        driver, repo, rel_path, commit_sha,
        max_bytes=bound_bytes, config=config, token=tok,
    )
    if raw is None:
        if reason == "not_found":
            raise ProtocolError(
                f"Azure DevOps file {rel_path!r} not found at {commit_sha}",
                transient=False,
                http_status=404,
            )
        if reason == "file_too_large":
            raise ProtocolError(
                f"Azure DevOps file {rel_path!r} exceeds {bound_bytes}-byte limit; "
                f"pass --max-bytes up to {MAX_FILE_READ_BYTES}",
                transient=False,
            )
        if reason == "is_directory":
            raise ProtocolError(
                f"Azure DevOps path {rel_path!r} is a directory, not a file",
                transient=False,
            )
        raise ProtocolError(f"Azure DevOps file read failed for {rel_path!r}: {reason}")
    return build_file_payload(
        repo=repo,
        number=number,
        provider="azure-devops",
        path=rel_path,
        ref=norm_ref,
        commit_sha=commit_sha,
        raw=raw,
        start_line=s_line,
        end_line=e_line,
    )


__all__ = [
    "DEFAULT_ADO_DIFF_MAX_FILES",
    "DEFAULT_ADO_DIFF_MAX_FILE_BYTES",
    "DEFAULT_ADO_DIFF_MAX_TOTAL_BYTES",
    "ado_repo_api_base",
    "fetch_ado_diff",
    "fetch_ado_file",
    "fetch_ado_pr_lineage",
]
