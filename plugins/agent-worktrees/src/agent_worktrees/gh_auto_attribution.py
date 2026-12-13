"""``repos gh`` CLI and REST API body preparation for automatic source attribution."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from agent_procutil import no_window_kwargs

from . import auto_attribution as core
from .gh_pr_fill import (
    CLI_SHORT_VALUED,
    adjust_fill_flags,
    compose_pr_fill_body,
    infer_slug_and_host,
    split_global_gh_prefix,
    split_short_cluster,
)
from .providers.attribution_body import restore_or_preserve_description

_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_FULL_ITEM_URL_RE = re.compile(
    r"^https?://([^/\s?#]+)/([^/\s?#]+/[^/\s?#]+)/(?:pull|pulls|issues)/([0-9]+)(?:[/?#]|$)"
)
_PR_OR_ISSUE_URL_RE = re.compile(r"/(?:pull|pulls|issues)/([0-9]+)(?:[/?#]|$)")
_API_PULL_ITEM_RE = re.compile(r"^/?repos/([^/]+/[^/]+)/pulls/([0-9]+)$")
_API_ISSUE_ITEM_RE = re.compile(r"^/?repos/([^/]+/[^/]+)/issues/([0-9]+)$")
_API_CREATE_RE = re.compile(r"^/?repos/([^/]+/[^/]+)/(pulls|issues)$")
_API_ISSUE_COMMENT_RE = re.compile(
    r"^/?repos/([^/]+/[^/]+)/issues/(?:([0-9]+)/comments|comments/[0-9]+)$"
)
_API_PULL_COMMENT_RE = re.compile(
    r"^/?repos/([^/]+/[^/]+)/pulls/(?:([0-9]+)/(?:comments(?:/[0-9]+/replies)?|reviews)|comments/[0-9]+)$"
)
_GH_READ_TIMEOUT_S = 15.0
_TOP_VALUED_FLAGS = frozenset({"-R", "--repo"})
_CLI_VALUED_FLAGS = frozenset(
    {
        "-R",
        "--repo",
        "-b",
        "--body",
        "-F",
        "--body-file",
        "-t",
        "--title",
        "-B",
        "--base",
        "-H",
        "--head",
        "-l",
        "--label",
        "--add-label",
        "--remove-label",
        "-a",
        "--assignee",
        "--add-assignee",
        "--remove-assignee",
        "-r",
        "--reviewer",
        "--add-reviewer",
        "--remove-reviewer",
        "-m",
        "--milestone",
        "-p",
        "--project",
        "--add-project",
        "--remove-project",
        "-T",
        "--template",
        "--recover",
    }
)
_API_VALUED_FLAGS = frozenset(
    {
        "-X",
        "--method",
        "-H",
        "--header",
        "-q",
        "--jq",
        "-t",
        "--template",
        "--hostname",
        "--input",
        "-f",
        "--raw-field",
        "-F",
        "--field",
        "--cache",
        "-p",
        "--preview",
    }
)


def _insert_options_before_delimiter(
    tokens: Sequence[str], extra_opts: Sequence[str]
) -> list[str]:
    items = list(tokens)
    if "--" in items:
        idx = items.index("--")
        return [*items[:idx], *extra_opts, *items[idx:]]
    return [*items, *extra_opts]


def _scan_gh_options(args: Sequence[str]) -> tuple[list[str], bool, set[str]]:
    """Strip ``--no-attribution`` and collect seen flags strictly in option positions."""
    cleaned: list[str] = []
    saw_opt_out = False
    seen_opts: set[str] = set()
    subcmd: str | None = None
    active_valued = _TOP_VALUED_FLAGS
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            cleaned.extend(args[i:])
            break
        if tok == "--no-attribution":
            saw_opt_out = True
            i += 1
            continue
        if tok in active_valued:
            seen_opts.add(tok)
            cleaned.append(tok)
            if i + 1 < len(args):
                cleaned.append(args[i + 1])
                i += 2
            else:
                i += 1
            continue
        if subcmd in {"pr", "issue"} and tok.startswith("-") and not tok.startswith("--"):
            short = split_short_cluster(tok, CLI_SHORT_VALUED)
            if short is not None:
                bools, v_short, inline_val = short
                for ch in bools:
                    seen_opts.add(f"-{ch}")
                if v_short is not None:
                    seen_opts.add(f"-{v_short}")
                    cleaned.append(tok)
                    if inline_val is None and i + 1 < len(args):
                        cleaned.append(args[i + 1])
                        i += 2
                    else:
                        i += 1
                    continue
        elif subcmd is None and len(tok) > 2 and tok.startswith("-R"):
            seen_opts.add("-R")
            cleaned.append(tok)
            i += 1
            continue
        if tok.startswith("-"):
            seen_opts.add(tok.split("=", 1)[0])
            cleaned.append(tok)
            i += 1
            continue
        if subcmd is None:
            subcmd = tok
            if subcmd == "api":
                active_valued = _API_VALUED_FLAGS
            elif subcmd in {"pr", "issue"}:
                active_valued = _CLI_VALUED_FLAGS
        cleaned.append(tok)
        i += 1
    return cleaned, saw_opt_out, seen_opts


def _write_temp_body(content: str, cleanup: list[Path]) -> Path:
    fd, raw_path = tempfile.mkstemp(prefix="aw-attr-", suffix=".md")
    path = Path(raw_path)
    cleanup.append(path)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)
    return path


def _write_temp_bytes(raw: bytes, cleanup: list[Path], *, suffix: str = ".json") -> Path:
    fd, raw_path = tempfile.mkstemp(prefix="aw-attr-", suffix=suffix)
    path = Path(raw_path)
    cleanup.append(path)
    with os.fdopen(fd, "wb") as handle:
        handle.write(raw)
    return path


def _resolve_selector_target(
    default_slug: str, default_host: str, selector: str | None
) -> tuple[str, str, int | None]:
    """Resolve ``(effective_slug, effective_host, number)`` from ``selector`` (including URLs)."""
    if not selector:
        return default_slug, default_host, None
    stripped = selector.strip()
    m_full = _FULL_ITEM_URL_RE.match(stripped)
    if m_full is not None:
        host, url_slug, num_str = m_full.group(1), m_full.group(2), m_full.group(3)
        return url_slug, host, int(num_str)
    clean_num = stripped.lstrip("#")
    if clean_num.isdigit():
        val = int(clean_num)
        return default_slug, default_host, (val if val > 0 else None)
    m_rel = _PR_OR_ISSUE_URL_RE.search(stripped)
    if m_rel is not None:
        return default_slug, default_host, int(m_rel.group(1))
    return default_slug, default_host, None


def _run_bounded_gh_read(
    cmd: list[str],
    *,
    env: Mapping[str, str],
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, object] = {
        "env": dict(env),
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "check": False,
        "timeout": _GH_READ_TIMEOUT_S,
        **no_window_kwargs(),
    }
    try:
        return runner(cmd, **kwargs)
    except TypeError:
        return runner(
            cmd,
            env=dict(env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("Timed out reading current description before rewrite") from exc


def _resolve_comment_parent_number(
    gh_executable: str,
    endpoint: str,
    *,
    hostname: str = "",
    env: Mapping[str, str],
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> tuple[bool, int | None]:
    """Resolve parent PR/issue number from a ``{pulls,issues}/comments/<id>`` endpoint."""
    cmd = [gh_executable, "api"]
    if hostname:
        cmd.extend(["--hostname", hostname])
    cmd.append(endpoint.lstrip("/"))
    try:
        proc = _run_bounded_gh_read(cmd, env=env, runner=runner)
    except ValueError:
        return False, None
    if proc.returncode != 0:
        return False, None
    try:
        data = json.loads(proc.stdout or "")
    except ValueError:
        return False, None
    if not isinstance(data, dict):
        return False, None
    for key in ("pull_request_url", "issue_url", "html_url"):
        raw_url = data.get(key)
        if isinstance(raw_url, str) and raw_url:
            m_num = _PR_OR_ISSUE_URL_RE.search(raw_url)
            if m_num is not None:
                return True, int(m_num.group(1))
    return False, None


def _fetch_gh_item_body(
    gh_executable: str,
    slug: str,
    kind: str,
    selector: str | None,
    *,
    hostname: str = "",
    env: Mapping[str, str],
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> tuple[str, int | None, str]:
    eff_slug, eff_host, num = _resolve_selector_target(slug, hostname, selector)
    if num is not None:
        endpoint = f"repos/{eff_slug}/{'pulls' if kind == 'pr' else 'issues'}/{num}"
        cmd = [gh_executable, "api"]
        if eff_host:
            cmd.extend(["--hostname", eff_host])
        cmd.append(endpoint)
        proc = _run_bounded_gh_read(cmd, env=env, runner=runner)
        if proc.returncode != 0:
            raise ValueError(
                f"Could not read current {kind} #{num} description before rewrite; refusing write"
            )
        try:
            data = json.loads(proc.stdout or "")
        except ValueError as exc:
            raise ValueError(
                f"Malformed {kind} #{num} metadata response before rewrite; refusing write"
            ) from exc
        if not isinstance(data, dict):
            raise ValueError(f"Unexpected {kind} #{num} metadata shape before rewrite")
        raw_body = data.get("body")
        if raw_body is not None and not isinstance(raw_body, str):
            raise ValueError(f"Unsupported {kind} #{num} body representation before rewrite")
        return eff_slug, num, (raw_body or "")

    if kind == "pr":
        repo_spec = f"{eff_host}/{eff_slug}" if eff_host else eff_slug
        cmd = [gh_executable, "pr", "view"]
        if selector:
            cmd.append(selector)
        cmd.extend(["--repo", repo_spec, "--json", "number,body"])
        proc = _run_bounded_gh_read(cmd, env=env, runner=runner)
        if proc.returncode != 0:
            raise ValueError(
                "Could not read current PR description before rewrite; refusing write"
            )
        try:
            data = json.loads(proc.stdout or "")
        except ValueError as exc:
            raise ValueError("Malformed PR view response before rewrite; refusing write") from exc
        if not isinstance(data, dict) or not isinstance(data.get("number"), int):
            raise ValueError("Unavailable PR identity before description rewrite; refusing write")
        raw_body = data.get("body")
        if raw_body is not None and not isinstance(raw_body, str):
            raise ValueError("Unsupported PR body representation before rewrite")
        return eff_slug, int(data["number"]), (raw_body or "")

    raise ValueError("Issue edit requires an explicit issue number or URL")


def _extract_cli_body_arg(
    tokens: list[str],
    *,
    allow_fill: bool = False,
) -> tuple[
    list[str], tuple[str, str] | None, tuple[str, ...], str | None, str | None, str | None
]:
    """Parse ``gh <pr|issue> <verb>`` args into ``(rest, body, selectors, head, base, fill)``."""
    out: list[str] = []
    body_spec: tuple[str, str] | None = None
    selectors: list[str] = []
    head_branch: str | None = None
    base_branch: str | None = None
    fill_mode: str | None = None
    after_delim = False
    valued_flags = _CLI_VALUED_FLAGS - {"-b", "--body", "-F", "--body-file"}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if after_delim:
            selectors.append(tok)
            out.append(tok)
            i += 1
            continue
        if tok == "--":
            after_delim = True
            out.append(tok)
            i += 1
            continue
        if tok in {"-b", "--body"} and i + 1 < len(tokens):
            body_spec = ("literal", tokens[i + 1])
            i += 2
            continue
        if tok.startswith("--body="):
            body_spec = ("literal", tok.split("=", 1)[1])
            i += 1
            continue
        if tok in {"-F", "--body-file"} and i + 1 < len(tokens):
            body_spec = ("file", tokens[i + 1])
            i += 2
            continue
        if tok.startswith("--body-file="):
            body_spec = ("file", tok.split("=", 1)[1])
            i += 1
            continue
        if tok in {"-H", "--head"} and i + 1 < len(tokens):
            head_branch = tokens[i + 1]
            out.extend((tok, tokens[i + 1]))
            i += 2
            continue
        if tok.startswith("--head="):
            head_branch = tok.split("=", 1)[1]
            out.append(tok)
            i += 1
            continue
        if tok in {"-B", "--base"} and i + 1 < len(tokens):
            base_branch = tokens[i + 1]
            out.extend((tok, tokens[i + 1]))
            i += 2
            continue
        if tok.startswith("--base="):
            base_branch = tok.split("=", 1)[1]
            out.append(tok)
            i += 1
            continue
        if allow_fill and tok in {"-f", "--fill"}:
            fill_mode = "fill"
            out.append(tok)
            i += 1
            continue
        if allow_fill and tok in {"--fill-first", "--fill-verbose"}:
            fill_mode = tok.removeprefix("--")
            out.append(tok)
            i += 1
            continue
        if tok in valued_flags and i + 1 < len(tokens):
            out.extend((tok, tokens[i + 1]))
            i += 2
            continue
        short = split_short_cluster(tok, CLI_SHORT_VALUED)
        if short is not None:
            bools, v_short, inline_val = short
            if allow_fill and "f" in bools:
                fill_mode = "fill"
            if v_short in {"b", "F"}:
                if bools:
                    out.append(f"-{''.join(bools)}")
                mode = "literal" if v_short == "b" else "file"
                if inline_val is not None:
                    body_spec = (mode, inline_val)
                    i += 1
                    continue
                if i + 1 < len(tokens):
                    body_spec = (mode, tokens[i + 1])
                    i += 2
                    continue
            elif v_short is not None:
                val = inline_val if inline_val is not None else (
                    tokens[i + 1] if i + 1 < len(tokens) else None
                )
                if v_short == "H" and val is not None:
                    head_branch = val
                elif v_short == "B" and val is not None:
                    base_branch = val
                out.append(tok)
                if inline_val is None and i + 1 < len(tokens):
                    out.append(tokens[i + 1])
                    i += 2
                else:
                    i += 1
                continue
        if not tok.startswith("-"):
            selectors.append(tok)
        out.append(tok)
        i += 1
    return out, body_spec, tuple(selectors), head_branch, base_branch, fill_mode


def _read_body_spec(body_spec: tuple[str, str]) -> str:
    mode, value = body_spec
    if mode == "literal":
        return value
    return sys.stdin.read() if value == "-" else Path(value).read_bytes().decode("utf-8")


def _normalize_gh_api_tokens(gh_args: Sequence[str]) -> list[str]:
    """Expand joined ``-XPATCH`` / ``--raw-field=k=v`` / ``--field=k=v`` / ``-fk=v`` tokens."""
    norm: list[str] = []
    after_delim = False
    long_valued = (
        "--raw-field=",
        "--field=",
        "--header=",
        "--jq=",
        "--template=",
        "--cache=",
        "--preview=",
    )
    for tok in gh_args:
        if after_delim:
            norm.append(tok)
            continue
        if tok == "--":
            after_delim = True
            norm.append(tok)
            continue
        matched_long = next((pfx for pfx in long_valued if tok.startswith(pfx)), None)
        if matched_long is not None:
            norm.extend((matched_long[:-1], tok[len(matched_long) :]))
        elif len(tok) > 2 and tok[:2] in {"-f", "-F"} and "=" in tok[2:]:
            norm.extend((tok[:2], tok[2:]))
        elif len(tok) > 2 and tok[:2] in {"-X", "-H", "-q", "-t", "-p"}:
            norm.extend((tok[:2], tok[2:].lstrip("=")))
        else:
            norm.append(tok)
    return norm


def _prepare_gh_api_args(
    gh_executable: str,
    raw_gh_args: list[str],
    *,
    env: Mapping[str, str],
    cwd: Path | None,
    cleanup: list[Path],
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> list[str]:
    gh_args = _normalize_gh_api_tokens(raw_gh_args)
    method: str | None = None
    hostname = env.get("GH_HOST", "").strip()
    has_write_payload = False
    endpoint_idx: int | None = None
    input_idx: int | None = None
    input_path: str | None = None
    body_field_idx: int | None = None
    body_spec: tuple[str, str] | None = None
    head_field_val: str | None = None

    valued = {
        "-X",
        "--method",
        "-H",
        "--header",
        "-q",
        "--jq",
        "-t",
        "--template",
        "--hostname",
        "--cache",
        "-p",
        "--preview",
    }
    field_flags = {"-f", "--raw-field", "-F", "--field"}
    after_delim = False
    i = 1
    while i < len(gh_args):
        tok = gh_args[i]
        if after_delim:
            if endpoint_idx is None:
                endpoint_idx = i
            i += 1
            continue
        if tok == "--":
            after_delim = True
            i += 1
            continue
        if tok in {"-X", "--method"} and i + 1 < len(gh_args):
            method = gh_args[i + 1].upper()
            i += 2
            continue
        if tok.startswith("--method="):
            method = tok.split("=", 1)[1].upper()
            i += 1
            continue
        if tok == "--hostname" and i + 1 < len(gh_args):
            hostname = gh_args[i + 1].strip()
            i += 2
            continue
        if tok.startswith("--hostname="):
            hostname = tok.split("=", 1)[1].strip()
            i += 1
            continue
        if tok == "--input" and i + 1 < len(gh_args):
            has_write_payload = True
            input_idx = i + 1
            input_path = gh_args[i + 1]
            i += 2
            continue
        if tok.startswith("--input="):
            has_write_payload = True
            input_idx = i
            input_path = tok.split("=", 1)[1]
            i += 1
            continue
        if tok in field_flags and i + 1 < len(gh_args):
            has_write_payload = True
            spec = gh_args[i + 1]
            if spec.startswith("body="):
                raw_v = spec.split("=", 1)[1]
                if tok in {"-F", "--field"} and raw_v.startswith("@"):
                    body_spec = ("file", raw_v[1:])
                elif tok in {"-F", "--field"} and raw_v == "null":
                    body_spec = ("literal", "")
                else:
                    body_spec = ("literal", raw_v)
                body_field_idx = i
            elif spec.startswith("head="):
                raw_h = spec.split("=", 1)[1]
                if not (tok in {"-F", "--field"} and raw_h.startswith("@")):
                    head_field_val = raw_h
            i += 2
            continue
        if tok in valued and i + 1 < len(gh_args):
            i += 2
            continue
        if not tok.startswith("-") and endpoint_idx is None:
            endpoint_idx = i
        i += 1

    if endpoint_idx is None:
        return gh_args
    eff_method = method or ("POST" if has_write_payload else "GET")
    if eff_method not in {"POST", "PATCH"}:
        return gh_args

    endpoint = gh_args[endpoint_idx].split("?", 1)[0]
    slug = ""
    pr_num: int | None = None
    is_description_rewrite = False
    is_item_create = False
    is_pr_create = False
    is_pull_review_create = False
    comment_parent_unresolved = False
    fetch_kind = "pr"

    if m := _API_PULL_ITEM_RE.match(endpoint):
        if eff_method != "PATCH":
            return gh_args
        slug, pr_num, is_description_rewrite, fetch_kind = m.group(1), int(m.group(2)), True, "pr"
    elif m := _API_ISSUE_ITEM_RE.match(endpoint):
        if eff_method != "PATCH":
            return gh_args
        slug, pr_num, is_description_rewrite, fetch_kind = (
            m.group(1),
            int(m.group(2)),
            True,
            "issue",
        )
    elif m := _API_CREATE_RE.match(endpoint):
        if eff_method != "POST":
            return gh_args
        slug = m.group(1)
        is_item_create = True
        is_pr_create = m.group(2) == "pulls"
    elif m := _API_PULL_COMMENT_RE.match(endpoint):
        slug = m.group(1)
        pr_num = int(m.group(2)) if m.group(2) else None
        is_pull_review_create = eff_method == "POST" and endpoint.endswith("/reviews")
        if pr_num is None and eff_method == "PATCH":
            resolved_ok, pr_num = _resolve_comment_parent_number(
                gh_executable, endpoint, hostname=hostname, env=env, runner=runner
            )
            comment_parent_unresolved = not resolved_ok
    elif m := _API_ISSUE_COMMENT_RE.match(endpoint):
        slug = m.group(1)
        pr_num = int(m.group(2)) if m.group(2) else None
        if pr_num is None and eff_method == "PATCH":
            resolved_ok, pr_num = _resolve_comment_parent_number(
                gh_executable, endpoint, hostname=hostname, env=env, runner=runner
            )
            comment_parent_unresolved = not resolved_ok
    else:
        return gh_args

    def _transform_body(raw_body: str, *, head_hint: str | None = None) -> str:
        eff_api_host = core._canonicalize_host(hostname or "github.com", provider_name="github")
        if is_description_rewrite and pr_num is not None:
            _, _, current_body = _fetch_gh_item_body(
                gh_executable,
                slug,
                fetch_kind,
                str(pr_num),
                hostname=hostname,
                env=env,
                runner=runner,
            )
            sanitized_current = core.sanitize_unattributed_body(
                current_body,
                slug,
                pr_number=pr_num,
                target_host=eff_api_host,
                cwd=cwd,
            )
            if core._safe_published_marker(sanitized_current) is not None:
                return restore_or_preserve_description(sanitized_current, raw_body)
            fallback = core.resolve_fallback_marker(
                slug,
                pr_number=pr_num,
                target_host=eff_api_host,
                cwd=cwd,
            )
            if fallback is None:
                return restore_or_preserve_description(
                    sanitized_current, raw_body, fallback_marker=None
                )
            if not fallback:
                return core.sanitize_unattributed_body(
                    raw_body,
                    slug,
                    pr_number=pr_num,
                    target_host=eff_api_host,
                    cwd=cwd,
                )
            return restore_or_preserve_description(
                sanitized_current, raw_body, fallback_marker=fallback
            )
        if comment_parent_unresolved:
            return core.sanitize_unattributed_body(
                raw_body,
                slug,
                target_host=eff_api_host,
                cwd=cwd,
            )
        if not raw_body.strip() and endpoint.endswith("/reviews"):
            return raw_body
        return core.stamp_body(
            raw_body,
            slug,
            pr_number=pr_num,
            head_branch=(head_hint if is_pr_create else None),
            target_host=eff_api_host,
            cwd=cwd,
        )

    updated = list(gh_args)
    if input_idx is not None and input_path is not None:
        raw_bytes = sys.stdin.buffer.read() if input_path == "-" else Path(input_path).read_bytes()
        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeError, ValueError):
            if input_path == "-":
                replay = _write_temp_bytes(raw_bytes, cleanup)
                if updated[input_idx].startswith("--input="):
                    updated[input_idx] = f"--input={replay}"
                else:
                    updated[input_idx] = str(replay)
                return updated
            return raw_gh_args
        if isinstance(payload, dict):
            json_head = payload.get("head")
            eff_head = json_head if isinstance(json_head, str) else head_field_val
            has_body_key = "body" in payload
            raw_p_body = payload.get("body")
            mutated = False
            if is_pull_review_create and isinstance(payload.get("comments"), list):
                eff_api_host = core._canonicalize_host(
                    hostname or "github.com", provider_name="github"
                )
                for item in payload["comments"]:
                    if isinstance(item, dict) and isinstance(item.get("body"), str):
                        if item["body"].strip():
                            item["body"] = core.stamp_body(
                                item["body"],
                                slug,
                                pr_number=pr_num,
                                target_host=eff_api_host,
                                cwd=cwd,
                            )
                            mutated = True
            if isinstance(raw_p_body, str) or (
                is_description_rewrite and has_body_key and raw_p_body is None
            ):
                payload["body"] = _transform_body(raw_p_body or "", head_hint=eff_head)
                mutated = True
            elif is_item_create and raw_p_body is None:
                synthesized = _transform_body("", head_hint=eff_head)
                if synthesized:
                    payload["body"] = synthesized
                    mutated = True
            if mutated:
                temp_json = _write_temp_body(json.dumps(payload, ensure_ascii=False), cleanup)
                if updated[input_idx].startswith("--input="):
                    updated[input_idx] = f"--input={temp_json}"
                else:
                    updated[input_idx] = str(temp_json)
                return updated
        if input_path == "-":
            replay = _write_temp_bytes(raw_bytes, cleanup)
            if updated[input_idx].startswith("--input="):
                updated[input_idx] = f"--input={replay}"
            else:
                updated[input_idx] = str(replay)
            return updated
        return raw_gh_args

    if body_field_idx is not None and body_spec is not None:
        body_val = _read_body_spec(body_spec)
        new_body = _transform_body(body_val, head_hint=head_field_val)
        temp = _write_temp_body(new_body, cleanup)
        updated[body_field_idx] = "-F"
        updated[body_field_idx + 1] = f"body=@{temp}"
        return updated

    if is_item_create:
        synthesized = _transform_body("", head_hint=head_field_val)
        if synthesized:
            temp = _write_temp_body(synthesized, cleanup)
            return _insert_options_before_delimiter(updated, ["-F", f"body=@{temp}"])
    return raw_gh_args


def prepare_gh_invocation(
    gh_executable: str,
    target: str,
    gh_args: Sequence[str],
    *,
    env: Mapping[str, str],
    cwd: Path | None = None,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> tuple[list[str], list[Path]]:
    """Transparently stamp/restore source+agent-worktree attribution on ``repos gh`` writes."""
    args, saw_opt_out, seen_opts = _scan_gh_options(gh_args)
    if saw_opt_out:
        return args, []
    if not core.auto_attribution_enabled():
        return args, []
    if seen_opts & {"-h", "--help"}:
        return args, []

    global_prefix, sub_args = split_global_gh_prefix(args, _TOP_VALUED_FLAGS)
    if len(sub_args) < 2:
        return args, []

    eff_cwd = (cwd or Path.cwd()).resolve()
    run_fn = subprocess.run if runner is None else runner
    cleanup: list[Path] = []

    try:
        if sub_args[0] == "api":
            prepared_api = _prepare_gh_api_args(
                gh_executable, sub_args, env=env, cwd=eff_cwd, cleanup=cleanup, runner=run_fn
            )
            return [*global_prefix, *prepared_api], cleanup

        group, verb = sub_args[0], sub_args[1]
        if group not in {"pr", "issue"} or verb not in {"create", "edit", "comment", "review"}:
            return args, []
        if seen_opts & {"-w", "--web", "-e", "--editor"}:
            return args, []

        default_slug, default_host = infer_slug_and_host(
            target, [*global_prefix, *sub_args[2:]], env, _CLI_VALUED_FLAGS, cwd=eff_cwd
        )
        stripped_tail, body_spec, selectors, head_branch, base_branch, fill_mode = (
            _extract_cli_body_arg(sub_args[2:], allow_fill=(group == "pr" and verb == "create"))
        )
        selector = selectors[0] if selectors else None
        eff_slug, eff_host, sel_num = _resolve_selector_target(
            default_slug, default_host, selector
        )
        if not eff_slug:
            return args, []
        eff_dest_host = core._canonicalize_host(eff_host or "github.com", provider_name="github")

        has_title = bool(seen_opts & {"-t", "--title"})
        if body_spec is None:
            if group == "pr" and verb == "create" and fill_mode is not None:
                marker = core.resolve_publication_marker(
                    eff_slug, head_branch=head_branch, target_host=eff_dest_host, cwd=eff_cwd
                )
                if marker:
                    generated = compose_pr_fill_body(
                        fill_mode,
                        eff_slug,
                        cwd=eff_cwd,
                        base_branch=base_branch,
                        head_branch=head_branch,
                        target_host=eff_dest_host,
                    )
                    final_fill = restore_or_preserve_description(
                        "", generated, fallback_marker=marker
                    )
                    temp = _write_temp_body(final_fill, cleanup)
                    adjusted = adjust_fill_flags(
                        stripped_tail, _CLI_VALUED_FLAGS, has_title=has_title
                    )
                    tail = _insert_options_before_delimiter(adjusted, ["--body-file", str(temp)])
                    return [*global_prefix, group, verb, *tail], cleanup
            return args, []

        if group == "issue" and verb == "edit" and len(selectors) > 1:
            raise ValueError(
                "Refusing multi-issue description edit: each issue owns distinct source "
                "attribution; edit one issue description at a time"
            )

        body_text = _read_body_spec(body_spec)
        if verb == "edit":
            eff_slug, item_num, current_body = _fetch_gh_item_body(
                gh_executable,
                eff_slug,
                group,
                selector,
                hostname=eff_host,
                env=env,
                runner=run_fn,
            )
            sanitized_current = core.sanitize_unattributed_body(
                current_body,
                eff_slug,
                pr_number=item_num,
                head_branch=head_branch,
                target_host=eff_dest_host,
                cwd=eff_cwd,
            )
            if core._safe_published_marker(sanitized_current) is not None:
                final_body = restore_or_preserve_description(sanitized_current, body_text)
            else:
                fallback = core.resolve_fallback_marker(
                    eff_slug,
                    pr_number=item_num,
                    head_branch=head_branch,
                    target_host=eff_dest_host,
                    cwd=eff_cwd,
                )
                if fallback is None:
                    final_body = restore_or_preserve_description(
                        sanitized_current, body_text, fallback_marker=None
                    )
                elif fallback:
                    final_body = restore_or_preserve_description(
                        sanitized_current, body_text, fallback_marker=fallback
                    )
                else:
                    final_body = core.sanitize_unattributed_body(
                        body_text,
                        eff_slug,
                        pr_number=item_num,
                        head_branch=head_branch,
                        target_host=eff_dest_host,
                        cwd=eff_cwd,
                    )
        else:
            if verb == "review" and not body_text.strip():
                return args, []
            pr_num = sel_num if group == "pr" else None
            eff_head = head_branch
            if group == "pr" and verb in {"comment", "review"} and pr_num is None:
                if selector and "://" not in selector:
                    eff_head = selector.split(":", 1)[-1].strip() or eff_head
                elif not selector and not eff_head and eff_cwd.is_dir():
                    try:
                        sym = subprocess.run(
                            [
                                "git",
                                "-C",
                                str(eff_cwd),
                                "symbolic-ref",
                                "--quiet",
                                "--short",
                                "HEAD",
                            ],
                            capture_output=True,
                            text=True,
                            encoding="utf-8",
                            check=False,
                            timeout=3.0,
                            **no_window_kwargs(),
                        )
                        if sym.returncode == 0 and sym.stdout.strip():
                            eff_head = sym.stdout.strip()
                    except (OSError, subprocess.SubprocessError):
                        pass
                _, _, _, _, local_pr = core.resolve_source_and_agent_records(
                    eff_slug,
                    head_branch=eff_head,
                    target_host=eff_dest_host,
                    cwd=eff_cwd,
                )
                if (
                    local_pr is not None
                    and isinstance(local_pr.number, int)
                    and local_pr.number > 0
                ):
                    pr_num = local_pr.number
                else:
                    repo_spec = f"{eff_host}/{eff_slug}" if eff_host else eff_slug
                    view_cmd = [gh_executable, "pr", "view"]
                    if selector:
                        view_cmd.append(selector)
                    view_cmd.extend(["--repo", repo_spec, "--json", "number"])
                    try:
                        v_proc = _run_bounded_gh_read(view_cmd, env=env, runner=run_fn)
                        if v_proc.returncode == 0:
                            v_obj = json.loads(v_proc.stdout or "")
                            if isinstance(v_obj, dict) and isinstance(v_obj.get("number"), int):
                                pr_num = int(v_obj["number"])
                    except (ValueError, OSError, subprocess.SubprocessError):
                        pass
            final_body = core.stamp_body(
                body_text,
                eff_slug,
                pr_number=pr_num,
                head_branch=eff_head,
                target_host=eff_dest_host,
                cwd=eff_cwd,
            )

        temp = _write_temp_body(final_body, cleanup)
        if group == "pr" and verb == "create" and fill_mode is not None:
            stripped_tail = adjust_fill_flags(
                stripped_tail, _CLI_VALUED_FLAGS, has_title=has_title
            )
        tail = _insert_options_before_delimiter(stripped_tail, ["--body-file", str(temp)])
        return [*global_prefix, group, verb, *tail], cleanup
    except Exception:
        for p in cleanup:
            p.unlink(missing_ok=True)
        raise
