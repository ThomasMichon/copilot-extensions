"""Provider-neutral file reading and diff path-filtering helpers for standalone PR drivers."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote

from .github_contract import parse_repo_slug
from .protocol_base import (
    MAX_DIFF_BYTES,
    ProtocolError,
    ResolvedToken,
    http_request,
    is_transient_status,
)
from .repo_config import ResolvedRepoConfig

DEFAULT_FILE_MAX_BYTES = 262_144
MAX_FILE_READ_BYTES = 1_048_576

_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_NAMED_FILE_REFS = frozenset({"head", "base", "target"})
_DIFF_GIT_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")


def normalize_file_path(path: str) -> str:
    """Validate and normalize a repository-relative file path (no leading slash or traversal)."""
    if not isinstance(path, str):
        raise ValueError("file path must be a string")
    raw = path.strip()
    if not raw:
        raise ValueError("file path must not be empty")
    if any(ord(ch) < 32 for ch in raw):
        raise ValueError("file path must not contain control characters")
    if "\\" in raw:
        raise ValueError("file path must use forward slashes ('/')")
    rel = raw.lstrip("/")
    if not rel or rel.endswith("/"):
        raise ValueError(f"file path must name a file, not a directory: {path!r}")
    segments = rel.split("/")
    if any(seg in {"", ".", ".."} for seg in segments):
        raise ValueError(f"file path contains invalid or traversal segment: {path!r}")
    return rel


def validate_file_ref(ref: str) -> tuple[str, bool]:
    """Validate ``--ref`` as ``head|base|target`` or a 40-char hex commit SHA.

    Returns ``(normalized_ref, is_explicit_sha)``.
    """
    if not isinstance(ref, str) or not ref.strip():
        raise ValueError("ref must be 'head', 'base', 'target', or a 40-character commit SHA")
    cleaned = ref.strip()
    lower = cleaned.lower()
    if lower in _NAMED_FILE_REFS:
        return lower, False
    if _COMMIT_SHA_RE.match(cleaned):
        return lower, True
    raise ValueError(
        f"invalid --ref {ref!r}; expected 'head', 'base', 'target', or a 40-character hex commit SHA"
    )


def validate_file_bounds(
    *,
    max_bytes: int | None = None,
    start_line: int | None = None,
    end_line: int | None = None,
) -> tuple[int, int | None, int | None]:
    """Validate bounded file read limits and optional 1-based inclusive line slice."""
    bound = DEFAULT_FILE_MAX_BYTES if max_bytes is None else max_bytes
    if type(bound) is not int or bound < 1 or bound > MAX_FILE_READ_BYTES:
        raise ValueError(
            f"--max-bytes must be an integer between 1 and {MAX_FILE_READ_BYTES}"
        )
    if start_line is not None and (type(start_line) is not int or start_line < 1):
        raise ValueError("--start-line must be a positive integer (>= 1)")
    if end_line is not None and (type(end_line) is not int or end_line < 1):
        raise ValueError("--end-line must be a positive integer (>= 1)")
    if start_line is not None and end_line is not None and end_line < start_line:
        raise ValueError("--end-line must be greater than or equal to --start-line")
    return bound, start_line, end_line


def is_binary_bytes(raw: bytes) -> bool:
    """Return True when ``raw`` contains NUL bytes or invalid UTF-8."""
    if b"\x00" in raw:
        return True
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        return True
    return False


def split_lf_lines(text: str) -> list[str]:
    """Split text strictly on LF (``\\n``) while preserving terminators to match Git."""
    if not text:
        return []
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


def build_file_payload(
    *,
    repo: str,
    number: int | None,
    provider: str,
    path: str,
    ref: str,
    commit_sha: str,
    raw: bytes,
    start_line: int | None = None,
    end_line: int | None = None,
) -> dict[str, Any]:
    """Decode raw file bytes into a bounded, binary-guarded standalone ``file`` payload."""
    size_bytes = len(raw)
    if is_binary_bytes(raw):
        return {
            "repo": repo,
            "number": number,
            "provider": provider,
            "path": path,
            "ref": ref,
            "commit_sha": commit_sha,
            "size_bytes": size_bytes,
            "total_lines": 0,
            "start_line": None,
            "end_line": None,
            "truncated": False,
            "binary": True,
            "content": "",
        }
    text = raw.decode("utf-8")
    lines = split_lf_lines(text)
    total_lines = len(lines)
    if start_line is not None or end_line is not None:
        eff_start = start_line if start_line is not None else 1
        eff_end = min(end_line, total_lines) if end_line is not None else total_lines
        if total_lines == 0 or eff_start > total_lines:
            content = ""
            out_start: int | None = None
            out_end: int | None = None
        else:
            content = "".join(lines[eff_start - 1 : eff_end])
            out_start = eff_start
            out_end = eff_end
        truncated = total_lines > 0 and (
            eff_start > 1 or (end_line is not None and end_line < total_lines)
        )
    else:
        content = text
        out_start = 1 if total_lines > 0 else None
        out_end = total_lines if total_lines > 0 else None
        truncated = False
    return {
        "repo": repo,
        "number": number,
        "provider": provider,
        "path": path,
        "ref": ref,
        "commit_sha": commit_sha,
        "size_bytes": size_bytes,
        "total_lines": total_lines,
        "start_line": out_start,
        "end_line": out_end,
        "truncated": truncated,
        "binary": False,
        "content": content,
    }


def normalize_diff_path_filters(paths: tuple[str, ...]) -> tuple[str, ...]:
    """Normalize optional ``--path`` filter entries to deduplicated repo-relative paths."""
    seen: set[str] = set()
    normalized: list[str] = []
    for raw in paths:
        rel = normalize_file_path(raw)
        if rel not in seen:
            seen.add(rel)
            normalized.append(rel)
    return tuple(normalized)


_GIT_SIMPLE_ESCAPES = {
    "a": b"\a",
    "b": b"\b",
    "t": b"\t",
    "n": b"\n",
    "v": b"\v",
    "f": b"\f",
    "r": b"\r",
    "\\": b"\\",
    '"': b'"',
}


def _unescape_git_path(raw: str) -> str:
    """Decode Git C-quoted paths (including octal UTF-8 byte escapes)."""
    cleaned = raw.strip()
    if len(cleaned) < 2 or cleaned[0] != '"' or cleaned[-1] != '"':
        return cleaned
    inner = cleaned[1:-1]
    buf = bytearray()
    i = 0
    n = len(inner)
    while i < n:
        ch = inner[i]
        if ch == "\\" and i + 1 < n:
            nxt = inner[i + 1]
            if nxt in _GIT_SIMPLE_ESCAPES:
                buf.extend(_GIT_SIMPLE_ESCAPES[nxt])
                i += 2
                continue
            if i + 3 < n and all(c in "01234567" for c in inner[i + 1 : i + 4]):
                buf.append(int(inner[i + 1 : i + 4], 8) & 0xFF)
                i += 4
                continue
        buf.extend(ch.encode("utf-8"))
        i += 1
    return buf.decode("utf-8", errors="replace")


def _strip_diff_path_prefix(raw: str, prefix: str) -> str:
    cleaned = _unescape_git_path(raw)
    if prefix and cleaned.startswith(prefix):
        cleaned = cleaned[len(prefix):]
    return cleaned.lstrip("/")


def _parse_diff_git_header(header: str) -> tuple[str, str] | None:
    """Extract ``(a_path, b_path)`` from a ``diff --git ...`` line, handling Git C-quoting."""
    if not header.startswith("diff --git "):
        return None
    rest = header[len("diff --git "):].strip()
    if rest.startswith('"'):
        i = 1
        n = len(rest)
        while i < n:
            if rest[i] == "\\" and i + 1 < n:
                i += 2
                continue
            if rest[i] == '"':
                i += 1
                break
            i += 1
        first = rest[:i]
        second = rest[i:].strip()
        if first and second:
            return (
                _strip_diff_path_prefix(first, "a/"),
                _strip_diff_path_prefix(second, "b/"),
            )
    elif ' "b/' in rest:
        first, _, tail = rest.partition(' "b/')
        if first and tail:
            return (
                _strip_diff_path_prefix(first, "a/"),
                _strip_diff_path_prefix('"b/' + tail, "b/"),
            )
    if rest.startswith("a/") and (len(rest) - 5) >= 2 and (len(rest) - 5) % 2 == 0:
        half = (len(rest) - 5) // 2
        cand_a = rest[2 : 2 + half]
        if rest[2 + half : 5 + half] == " b/" and rest[5 + half :] == cand_a:
            norm = cand_a.lstrip("/")
            return norm, norm
    m = _DIFF_GIT_RE.match(header)
    if m is not None:
        return (
            _strip_diff_path_prefix(m.group(1), "a/"),
            _strip_diff_path_prefix(m.group(2), "b/"),
        )
    return None


def _section_paths(section: list[str]) -> set[str]:
    found: set[str] = set()
    header = section[0].rstrip("\r\n")
    parsed_hdr = _parse_diff_git_header(header)
    if parsed_hdr is not None:
        found.add(parsed_hdr[0])
        found.add(parsed_hdr[1])
    for line in section[1:12]:
        if line.startswith("--- "):
            cand = line[4:].split("\t", 1)[0].rstrip("\r\n")
            if cand != "/dev/null":
                found.add(_strip_diff_path_prefix(cand, "a/"))
        elif line.startswith("+++ "):
            cand = line[4:].split("\t", 1)[0].rstrip("\r\n")
            if cand != "/dev/null":
                found.add(_strip_diff_path_prefix(cand, "b/"))
        elif line.startswith(("rename from ", "rename to ", "copy from ", "copy to ")):
            cand = line.split(" ", 2)[2].rstrip("\r\n")
            found.add(_strip_diff_path_prefix(cand, ""))
        elif line.startswith("@@ "):
            break
    found.discard("")
    return found


def filter_unified_diff_by_paths(diff_text: str, paths: tuple[str, ...]) -> str:
    """Filter a git unified diff down to sections matching any path in ``paths``."""
    if not paths or not diff_text:
        return diff_text
    wanted = set(paths)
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
    return "".join("".join(sec) for sec in sections if _section_paths(sec) & wanted)


def _encode_repo_path(rel_path: str) -> str:
    return "/".join(quote(seg, safe="") for seg in rel_path.split("/"))


def _is_github_directory_listing(raw: bytes, content_type: str) -> bool:
    if content_type != "application/json":
        return False
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return False
    if isinstance(parsed, dict) and parsed.get("type") == "dir":
        return True
    if isinstance(parsed, list) and parsed and all(
        isinstance(item, dict)
        and item.get("type") in {"file", "dir", "symlink", "submodule"}
        and isinstance(item.get("path"), str)
        and isinstance(item.get("sha"), str)
        for item in parsed
    ):
        return True
    return False


def fetch_github_diff(
    driver: Any,
    repo: str,
    number: int,
    *,
    paths: tuple[str, ...] = (),
    config: ResolvedRepoConfig,
    token: ResolvedToken | None = None,
) -> dict[str, Any]:
    from .protocol_github import github_endpoints

    path_filters = normalize_diff_path_filters(paths) if paths else ()
    owner, name = parse_repo_slug(repo)
    tok = driver._token(config, token)
    rest_base, _ = github_endpoints(config.api_base)
    repo_prefix = f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}"
    pr_path = f"{repo_prefix}/pulls/{number}"

    def _pr_revisions() -> tuple[str, str]:
        try:
            p_status, pr = driver._rest("GET", pr_path, config=config, token=tok)
        except (ProtocolError, OSError):
            return "", ""
        if p_status == 200 and isinstance(pr, dict):
            h = str((pr.get("head") or {}).get("sha") or "").strip()
            t = str((pr.get("base") or {}).get("sha") or "").strip()
            return h, t
        return "", ""

    head_sha, target_sha = _pr_revisions()
    diff_text: str | None = None
    pinned = False

    # Prefer the exact compare endpoint when head+target SHAs are known so the
    # diff bytes are immutably bound to (target_sha, head_sha) across concurrent pushes.
    if head_sha and target_sha:
        cmp_url = (
            f"{rest_base}{repo_prefix}/compare/"
            f"{quote(target_sha, safe='')}...{quote(head_sha, safe='')}"
        )
        try:
            c_status, c_raw, c_headers = http_request(
                "GET",
                cmp_url,
                headers=driver._headers(tok, accept="application/vnd.github.v3.diff"),
                max_bytes=MAX_DIFF_BYTES,
            )
        except (ProtocolError, OSError):
            c_status, c_raw, c_headers = 0, b"", {}
        c_ct = str(c_headers.get("content-type") or "").split(";", 1)[0].strip().lower()
        if c_status == 200 and c_ct != "application/json":
            diff_text = c_raw.decode("utf-8", errors="replace")
            pinned = True

    if diff_text is None:
        url = f"{rest_base}{pr_path}"
        for attempt in range(2):
            if attempt > 0:
                head_sha, target_sha = _pr_revisions()
            status, raw, _ = http_request(
                "GET",
                url,
                headers=driver._headers(tok, accept="application/vnd.github.v3.diff"),
                max_bytes=MAX_DIFF_BYTES,
            )
            if status != 200:
                raise ProtocolError(
                    f"GitHub PR #{number} diff failed (HTTP {status})",
                    transient=is_transient_status(status),
                    http_status=status,
                )
            diff_text = raw.decode("utf-8", errors="replace")
            if head_sha:
                head_after, target_after = _pr_revisions()
                if not head_after:
                    break
                if (head_after, target_after) == (head_sha, target_sha):
                    pinned = True
                    break
            else:
                break

    resolved_diff = diff_text or ""
    if path_filters:
        resolved_diff = filter_unified_diff_by_paths(resolved_diff, path_filters)
    payload: dict[str, Any] = {
        "repo": repo,
        "number": number,
        "provider": "github",
        "supported": True,
        "diff": resolved_diff,
    }
    if pinned and head_sha:
        payload["head_sha"] = head_sha
        if target_sha:
            payload["target_sha"] = target_sha
    if path_filters:
        payload["path_filter"] = list(path_filters)
    return payload


def fetch_github_file(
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
    from .protocol_github import github_endpoints

    rel_path = normalize_file_path(path)
    norm_ref, is_sha = validate_file_ref(ref)
    bound_bytes, s_line, e_line = validate_file_bounds(
        max_bytes=max_bytes, start_line=start_line, end_line=end_line,
    )
    owner, name = parse_repo_slug(repo)
    tok = driver._token(config, token)
    head_sha = ""
    base_sha = ""
    if is_sha:
        commit_sha = norm_ref
    else:
        if number is None or type(number) is not int or number < 1:
            raise ValueError(f"--number is required when --ref is {norm_ref!r}")
        p_status, pr = driver._rest(
            "GET",
            f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}/pulls/{number}",
            config=config,
            token=tok,
        )
        if p_status != 200 or not isinstance(pr, dict):
            raise ProtocolError(
                f"GitHub PR #{number} lookup failed (HTTP {p_status})",
                transient=is_transient_status(p_status),
                http_status=p_status,
            )
        head_sha = str((pr.get("head") or {}).get("sha") or "").strip()
        base_sha = str((pr.get("base") or {}).get("sha") or "").strip()
        if norm_ref == "head":
            commit_sha = head_sha
        elif norm_ref == "target":
            commit_sha = base_sha
        else:
            commit_sha = ""
            if base_sha and head_sha:
                c_status, comp = driver._rest(
                    "GET",
                    f"/repos/{quote(owner, safe='')}/{quote(name, safe='')}"
                    f"/compare/{quote(base_sha, safe='')}...{quote(head_sha, safe='')}",
                    config=config,
                    token=tok,
                )
                if c_status == 200 and isinstance(comp, dict):
                    mb = comp.get("merge_base_commit")
                    if isinstance(mb, dict):
                        commit_sha = str(mb.get("sha") or "").strip()
                elif c_status != 404:
                    raise ProtocolError(
                        f"GitHub PR #{number} compare failed (HTTP {c_status})",
                        transient=is_transient_status(c_status),
                        http_status=c_status,
                    )
            if not commit_sha:
                raise ProtocolError(
                    f"GitHub PR #{number} exact merge base is unavailable for --ref 'base'; "
                    "use --ref target or an explicit commit SHA"
                )
        if not commit_sha:
            raise ProtocolError(
                f"GitHub PR #{number} did not expose a commit SHA for --ref {norm_ref!r}"
            )
    rest_base, _ = github_endpoints(config.api_base)
    url = (
        f"{rest_base}/repos/{quote(owner, safe='')}/{quote(name, safe='')}"
        f"/contents/{_encode_repo_path(rel_path)}?ref={quote(commit_sha, safe='')}"
    )
    status, raw, resp_headers = http_request(
        "GET",
        url,
        headers=driver._headers(tok, accept="application/vnd.github.raw+json"),
        max_bytes=bound_bytes,
    )
    if status == 404:
        raise ProtocolError(
            f"GitHub file {rel_path!r} not found at {commit_sha}",
            transient=False,
            http_status=404,
        )
    if status != 200:
        raise ProtocolError(
            f"GitHub file read failed for {rel_path!r} (HTTP {status})",
            transient=is_transient_status(status),
            http_status=status,
        )
    ct = str(resp_headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if _is_github_directory_listing(raw, ct):
        raise ProtocolError(f"GitHub path {rel_path!r} is a directory, not a file")
    payload = build_file_payload(
        repo=repo,
        number=number,
        provider="github",
        path=rel_path,
        ref=norm_ref,
        commit_sha=commit_sha,
        raw=raw,
        start_line=s_line,
        end_line=e_line,
    )
    if norm_ref == "base" and head_sha and base_sha:
        payload["head_sha"] = head_sha
        payload["target_sha"] = base_sha
    return payload


def fetch_gitea_diff(
    driver: Any,
    repo: str,
    number: int,
    *,
    paths: tuple[str, ...] = (),
    config: ResolvedRepoConfig,
    token: ResolvedToken | None = None,
) -> dict[str, Any]:
    path_filters = normalize_diff_path_filters(paths) if paths else ()
    tok = driver._token(config, token)
    pr_path = f"{driver._repo_path(repo)}/pulls/{number}"
    diff_url = driver._api(config, f"{pr_path}.diff")

    def _pr_revisions() -> tuple[str, str, str]:
        try:
            p_status, pr = driver._request("GET", pr_path, config=config, token=tok, retries=2)
        except (ProtocolError, OSError):
            return "", "", ""
        if p_status == 200 and isinstance(pr, dict):
            h = str((pr.get("head") or {}).get("sha") or "").strip()
            t = str((pr.get("base") or {}).get("sha") or "").strip()
            mb = str(pr.get("merge_base") or "").strip()
            return h, mb, t
        return "", "", ""

    head_sha, merge_base_sha, target_sha = _pr_revisions()
    diff_text = ""
    pinned = False
    for attempt in range(2):
        if attempt > 0:
            head_sha, merge_base_sha, target_sha = _pr_revisions()
        status, raw, _ = http_request(
            "GET",
            diff_url,
            headers=driver._headers(tok, accept="text/plain"),
            max_bytes=MAX_DIFF_BYTES,
        )
        if status != 200:
            raise ProtocolError(
                f"Gitea PR #{number} diff failed (HTTP {status})",
                transient=is_transient_status(status),
                http_status=status,
            )
        diff_text = raw.decode("utf-8", errors="replace")
        if head_sha:
            h_after, mb_after, t_after = _pr_revisions()
            if not h_after:
                break
            if (h_after, mb_after, t_after) == (head_sha, merge_base_sha, target_sha):
                pinned = True
                break
        else:
            break

    if path_filters:
        diff_text = filter_unified_diff_by_paths(diff_text, path_filters)
    payload: dict[str, Any] = {
        "repo": repo,
        "number": number,
        "provider": "gitea",
        "supported": True,
        "diff": diff_text,
    }
    if pinned and head_sha:
        payload["head_sha"] = head_sha
        if merge_base_sha:
            payload["merge_base_sha"] = merge_base_sha
        if target_sha:
            payload["target_sha"] = target_sha
    if path_filters:
        payload["path_filter"] = list(path_filters)
    return payload


def fetch_gitea_file(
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
    rel_path = normalize_file_path(path)
    norm_ref, is_sha = validate_file_ref(ref)
    bound_bytes, s_line, e_line = validate_file_bounds(
        max_bytes=max_bytes, start_line=start_line, end_line=end_line,
    )
    tok = driver._token(config, token)
    head_sha = ""
    base_sha = ""
    if is_sha:
        commit_sha = norm_ref
    else:
        if number is None or type(number) is not int or number < 1:
            raise ValueError(f"--number is required when --ref is {norm_ref!r}")
        p_status, pr = driver._request(
            "GET",
            f"{driver._repo_path(repo)}/pulls/{number}",
            config=config,
            token=tok,
            retries=2,
        )
        if p_status != 200 or not isinstance(pr, dict):
            raise ProtocolError(
                f"Gitea PR #{number} lookup failed (HTTP {p_status})",
                transient=is_transient_status(p_status),
                http_status=p_status,
            )
        head_sha = str((pr.get("head") or {}).get("sha") or "").strip()
        base_sha = str((pr.get("base") or {}).get("sha") or "").strip()
        merge_base = str(pr.get("merge_base") or "").strip()
        if norm_ref == "head":
            commit_sha = head_sha
        elif norm_ref == "target":
            commit_sha = base_sha
        else:
            commit_sha = merge_base
            if not commit_sha:
                raise ProtocolError(
                    f"Gitea PR #{number} exact merge base is unavailable for --ref 'base'; "
                    "use --ref target or an explicit commit SHA"
                )
        if not commit_sha:
            raise ProtocolError(
                f"Gitea PR #{number} did not expose a commit SHA for --ref {norm_ref!r}"
            )
    url = driver._api(
        config,
        f"{driver._repo_path(repo)}/raw/{_encode_repo_path(rel_path)}?ref={quote(commit_sha, safe='')}",
    )
    status, raw, _ = http_request(
        "GET",
        url,
        headers=driver._headers(tok, accept="application/octet-stream"),
        max_bytes=bound_bytes,
    )
    if status == 404:
        raise ProtocolError(
            f"Gitea file {rel_path!r} not found at {commit_sha}",
            transient=False,
            http_status=404,
        )
    if status != 200:
        raise ProtocolError(
            f"Gitea file read failed for {rel_path!r} (HTTP {status})",
            transient=is_transient_status(status),
            http_status=status,
        )
    payload = build_file_payload(
        repo=repo,
        number=number,
        provider="gitea",
        path=rel_path,
        ref=norm_ref,
        commit_sha=commit_sha,
        raw=raw,
        start_line=s_line,
        end_line=e_line,
    )
    if norm_ref == "base" and head_sha and base_sha:
        payload["head_sha"] = head_sha
        payload["target_sha"] = base_sha
    return payload


__all__ = [
    "DEFAULT_FILE_MAX_BYTES",
    "MAX_FILE_READ_BYTES",
    "build_file_payload",
    "fetch_github_diff",
    "fetch_github_file",
    "fetch_gitea_diff",
    "fetch_gitea_file",
    "filter_unified_diff_by_paths",
    "is_binary_bytes",
    "normalize_diff_path_filters",
    "normalize_file_path",
    "split_lf_lines",
    "validate_file_bounds",
    "validate_file_ref",
]
