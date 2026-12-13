"""``gh api`` REST payload preparation for automatic source attribution."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from . import auto_attribution as core
from .providers.attribution_body import restore_or_preserve_description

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


def _resolve_comment_parent_number(
    gh_executable: str,
    endpoint: str,
    *,
    hostname: str = "",
    env: Mapping[str, str],
    run_bounded_read: Callable[..., subprocess.CompletedProcess[str]],
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> tuple[bool, int | None]:
    """Resolve parent PR/issue number from a ``{pulls,issues}/comments/<id>`` endpoint."""
    cmd = [gh_executable, "api"]
    if hostname:
        cmd.extend(["--hostname", hostname])
    cmd.append(endpoint.lstrip("/"))
    try:
        proc = run_bounded_read(cmd, env=env, runner=runner)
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


def prepare_gh_api_args(
    gh_executable: str,
    raw_gh_args: list[str],
    *,
    env: Mapping[str, str],
    cwd: Path | None,
    cleanup: list[Path],
    runner: Callable[..., subprocess.CompletedProcess[str]],
    fetch_item_body: Callable[..., tuple[str, int | None, str]],
    run_bounded_read: Callable[..., subprocess.CompletedProcess[str]],
    read_body_spec: Callable[[tuple[str, str]], str],
    write_temp_body: Callable[[str, list[Path]], Path],
    write_temp_bytes: Callable[[bytes, list[Path]], Path],
    insert_options_before_delimiter: Callable[[Sequence[str], Sequence[str]], list[str]],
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
    review_comment_fields: list[tuple[int, str, tuple[str, str]]] = []
    saw_unsupported_comments_field = False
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
            field_key, sep, raw_v = spec.partition("=")
            if sep and field_key == "body":
                if tok in {"-F", "--field"} and raw_v.startswith("@"):
                    body_spec = ("file", raw_v[1:])
                elif tok in {"-F", "--field"} and raw_v == "null":
                    body_spec = ("literal", "")
                else:
                    body_spec = ("literal", raw_v)
                body_field_idx = i
            elif sep and re.fullmatch(
                r"comments(?:\[[0-9]*\])+(?:\[body\]|\.body)", field_key
            ):
                if tok in {"-F", "--field"} and raw_v.startswith("@"):
                    c_spec: tuple[str, str] = ("file", raw_v[1:])
                elif tok in {"-F", "--field"} and raw_v == "null":
                    c_spec = ("literal", "")
                else:
                    c_spec = ("literal", raw_v)
                review_comment_fields.append((i, field_key, c_spec))
            elif sep and field_key.startswith("comments") and "body" in field_key.casefold():
                saw_unsupported_comments_field = True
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
                gh_executable,
                endpoint,
                hostname=hostname,
                env=env,
                run_bounded_read=run_bounded_read,
                runner=runner,
            )
            comment_parent_unresolved = not resolved_ok
    elif m := _API_ISSUE_COMMENT_RE.match(endpoint):
        slug = m.group(1)
        pr_num = int(m.group(2)) if m.group(2) else None
        if pr_num is None and eff_method == "PATCH":
            resolved_ok, pr_num = _resolve_comment_parent_number(
                gh_executable,
                endpoint,
                hostname=hostname,
                env=env,
                run_bounded_read=run_bounded_read,
                runner=runner,
            )
            comment_parent_unresolved = not resolved_ok
    else:
        return gh_args

    def _transform_body(raw_body: str, *, head_hint: str | None = None) -> str:
        eff_api_host = core._canonicalize_host(hostname or "github.com", provider_name="github")
        if is_description_rewrite and pr_num is not None:
            _, _, current_body = fetch_item_body(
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
                replay = write_temp_bytes(raw_bytes, cleanup)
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
                temp_json = write_temp_body(json.dumps(payload, ensure_ascii=False), cleanup)
                if updated[input_idx].startswith("--input="):
                    updated[input_idx] = f"--input={temp_json}"
                else:
                    updated[input_idx] = str(temp_json)
                return updated
        if input_path == "-":
            replay = write_temp_bytes(raw_bytes, cleanup)
            if updated[input_idx].startswith("--input="):
                updated[input_idx] = f"--input={replay}"
            else:
                updated[input_idx] = str(replay)
            return updated
        return raw_gh_args

    if is_pull_review_create and saw_unsupported_comments_field:
        raise ValueError(
            "Unsupported inline review comment field syntax; pass inline review comments "
            "via --input JSON or comments[][body]=..."
        )

    field_mutated = False
    if is_pull_review_create and review_comment_fields:
        eff_api_host = core._canonicalize_host(hostname or "github.com", provider_name="github")
        for c_idx, c_key, c_spec in review_comment_fields:
            c_val = read_body_spec(c_spec)
            if c_val.strip():
                new_c = core.stamp_body(
                    c_val,
                    slug,
                    pr_number=pr_num,
                    target_host=eff_api_host,
                    cwd=cwd,
                )
                c_temp = write_temp_body(new_c, cleanup)
                updated[c_idx] = "-F"
                updated[c_idx + 1] = f"{c_key}=@{c_temp}"
                field_mutated = True

    if body_field_idx is not None and body_spec is not None:
        body_val = read_body_spec(body_spec)
        new_body = _transform_body(body_val, head_hint=head_field_val)
        temp = write_temp_body(new_body, cleanup)
        updated[body_field_idx] = "-F"
        updated[body_field_idx + 1] = f"body=@{temp}"
        return updated

    if field_mutated:
        return updated

    if is_item_create:
        synthesized = _transform_body("", head_hint=head_field_val)
        if synthesized:
            temp = write_temp_body(synthesized, cleanup)
            return insert_options_before_delimiter(updated, ["-F", f"body=@{temp}"])
    return raw_gh_args
