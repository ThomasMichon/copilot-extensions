"""``gh api`` REST payload preparation for automatic source attribution."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from urllib.parse import urlsplit

from . import auto_attribution as core
from .gh_pr_fill import _git_stdout, resolve_gh_default_host, split_short_cluster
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
_PLACEHOLDER_TOKEN_RE = re.compile(r"\{(?:owner|repo|branch)\}", re.IGNORECASE)
_API_SHORT_VALUED = frozenset({"X", "H", "q", "t", "p", "f", "F"})
_API_LONG_VALUED_FLAGS = frozenset(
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


def _normalize_gh_api_tokens(gh_args: Sequence[str]) -> list[str]:
    """Expand joined ``-XPATCH`` / ``--raw-field=k=v`` / ``-ifbody=v`` / ``-f=k=v`` tokens."""
    norm: list[str] = []
    after_delim = False
    expect_value = False
    long_valued = (
        "--raw-field=",
        "--field=",
        "--header=",
        "--jq=",
        "--template=",
        "--cache=",
        "--preview=",
    )
    for idx, tok in enumerate(gh_args):
        if idx == 0:
            norm.append(tok)
            continue
        if after_delim:
            norm.append(tok)
            continue
        if expect_value:
            norm.append(tok)
            expect_value = False
            continue
        if tok == "--":
            after_delim = True
            norm.append(tok)
            continue
        matched_long = next((pfx for pfx in long_valued if tok.startswith(pfx)), None)
        if matched_long is not None:
            norm.extend((matched_long[:-1], tok[len(matched_long) :]))
            continue
        if tok in _API_LONG_VALUED_FLAGS:
            norm.append(tok)
            expect_value = True
            continue
        short = split_short_cluster(tok, _API_SHORT_VALUED)
        if short is not None:
            bools, v_short, inline_val = short
            if v_short is None:
                norm.append(tok)
                continue
            if bools:
                norm.append(f"-{''.join(bools)}")
            norm.append(f"-{v_short}")
            if inline_val is not None:
                norm.append(inline_val)
            else:
                expect_value = True
            continue
        norm.append(tok)
    return norm


def _expand_gh_placeholders(
    text: str, slug: str, *, cwd: Path | None = None, expand_colon_segments: bool = False
) -> str:
    owner, sep, repo = slug.partition("/")
    out = text
    if sep and owner and repo:
        out = re.sub(r"\{owner\}", lambda _m: owner, out, flags=re.IGNORECASE)
        out = re.sub(r"\{repo\}", lambda _m: repo, out, flags=re.IGNORECASE)
        if expand_colon_segments:
            segs = [
                owner if s == ":owner" else (repo if s == ":repo" else s)
                for s in out.split("/")
            ]
            out = "/".join(segs)
    if re.search(r"\{branch\}", out, flags=re.IGNORECASE) and cwd is not None and cwd.is_dir():
        br = (_git_stdout(cwd, "symbolic-ref", "--quiet", "--short", "HEAD") or "").strip()
        if br:
            out = re.sub(r"\{branch\}", lambda _m: br, out, flags=re.IGNORECASE)
    return out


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
    resolve_placeholder_slug: Callable[[str], str] | None = None,
    env: Mapping[str, str],
    cwd: Path | None,
    cleanup: list[Path],
    runner: Callable[..., subprocess.CompletedProcess[str]],
    fetch_item_body: Callable[..., tuple[str, int | None, str]],
    run_bounded_read: Callable[..., subprocess.CompletedProcess[str]],
    read_body_spec: Callable[[tuple[str, str]], str],
    write_temp_body: Callable[[str, list[Path]], Path],
    write_temp_bytes: Callable[[bytes, list[Path]], Path],
    insert_options_before_delimiter: Callable[..., list[str]],
) -> list[str]:
    gh_args = _normalize_gh_api_tokens(raw_gh_args)
    method: str | None = None
    default_api_host = resolve_gh_default_host(env)
    hostname = env.get("GH_HOST", "").strip() or default_api_host
    saw_explicit_hostname = False
    has_write_payload = False
    endpoint_idx: int | None = None
    input_idx: int | None = None
    input_path: str | None = None
    body_field_idx: int | None = None
    body_spec: tuple[str, str] | None = None
    body_is_typed_literal = False
    saw_field_review_comments = False
    head_field_idx: int | None = None
    head_spec: tuple[str, str] | None = None
    head_is_typed_literal = False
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
            saw_explicit_hostname = True
            i += 2
            continue
        if tok.startswith("--hostname="):
            hostname = tok.split("=", 1)[1].strip()
            saw_explicit_hostname = True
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
                body_is_typed_literal = False
                if tok in {"-F", "--field"} and raw_v.startswith("@"):
                    body_spec = ("file", raw_v[1:])
                elif tok in {"-F", "--field"} and raw_v == "null":
                    body_spec = ("literal", "")
                else:
                    body_spec = ("literal", raw_v)
                    body_is_typed_literal = tok in {"-F", "--field"}
                body_field_idx = i
            elif sep and (
                field_key == "comments" or field_key.startswith(("comments[", "comments."))
            ):
                saw_field_review_comments = True
            elif sep and field_key == "head":
                head_field_idx = i
                head_is_typed_literal = False
                if tok in {"-F", "--field"} and raw_v.startswith("@"):
                    head_spec = ("file", raw_v[1:])
                    head_field_val = None
                elif tok in {"-F", "--field"} and raw_v == "null":
                    head_spec = None
                    head_field_val = None
                else:
                    head_spec = ("literal", raw_v)
                    head_field_val = raw_v
                    head_is_typed_literal = tok in {"-F", "--field"}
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

    raw_ep_tok = gh_args[endpoint_idx]
    ep_before_q, q_sep, ep_query = raw_ep_tok.partition("?")
    was_abs_url = ep_before_q.startswith(("http://", "https://"))
    if was_abs_url:
        parsed_ep = urlsplit(ep_before_q)
        if parsed_ep.hostname:
            hostname = core._canonicalize_host(
                f"{parsed_ep.scheme}://{parsed_ep.netloc}", provider_name="github"
            )
            ep_path = parsed_ep.path
            if ep_path.startswith("/api/v3/"):
                ep_path = ep_path[len("/api/v3") :]
            ep_before_q = ep_path
    eff_api_host = core._canonicalize_host(hostname or "github.com", provider_name="github")
    needs_ph = (
        _PLACEHOLDER_TOKEN_RE.search(ep_before_q) is not None
        or "/:owner/" in f"/{ep_before_q.lstrip('/')}/"
        or "/:repo/" in f"/{ep_before_q.lstrip('/')}/"
    )
    resolved_ph_slug: str | None = (
        resolve_placeholder_slug(eff_api_host)
        if (needs_ph and resolve_placeholder_slug is not None)
        else None
    )

    def _get_placeholder_slug() -> str:
        nonlocal resolved_ph_slug
        if resolved_ph_slug is None:
            resolved_ph_slug = (
                resolve_placeholder_slug(eff_api_host)
                if resolve_placeholder_slug is not None
                else ""
            )
        return resolved_ph_slug

    endpoint = (
        _expand_gh_placeholders(
            ep_before_q, resolved_ph_slug or "", cwd=cwd, expand_colon_segments=True
        )
        if needs_ph
        else ep_before_q
    )
    if (
        _PLACEHOLDER_TOKEN_RE.search(endpoint) is not None
        or "/:owner/" in f"/{endpoint.lstrip('/')}/"
        or "/:repo/" in f"/{endpoint.lstrip('/')}/"
    ):
        if endpoint.lstrip("/").startswith("repos/"):
            raise ValueError(
                "Unresolved repository placeholder in gh api endpoint; pass -R owner/repo"
            )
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

    if is_pull_review_create and saw_field_review_comments:
        raise ValueError(
            "Field-encoded review comments (-f/-F comments[...]) can reorder bodies; "
            "pass inline review comments via --input JSON"
        )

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
                environ=env,
            )
            if core._safe_published_marker(sanitized_current) is not None:
                return restore_or_preserve_description(sanitized_current, raw_body)
            fallback = core.resolve_fallback_marker(
                slug,
                pr_number=pr_num,
                target_host=eff_api_host,
                cwd=cwd,
                environ=env,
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
                    environ=env,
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
                environ=env,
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
            environ=env,
            include_branch_pr=(not is_item_create),
        )

    replayed_head_stdin = False
    replayed_head_path: Path | None = None
    if is_pr_create and head_spec is not None:
        h_mode, h_val = head_spec
        if h_mode == "file":
            if h_val == "-":
                if input_path != "-" and body_spec != ("file", "-"):
                    raw_h_buf = getattr(sys.stdin, "buffer", None)
                    h_bytes = (
                        raw_h_buf.read()
                        if raw_h_buf is not None
                        else sys.stdin.read().encode("utf-8")
                    )
                    replayed_head_path = write_temp_bytes(h_bytes, cleanup)
                    replayed_head_stdin = True
                    head_field_val = h_bytes.decode("utf-8", errors="replace").strip()
            else:
                h_path = Path(h_val)
                if not h_path.is_absolute() and cwd is not None:
                    cand_h = Path(cwd) / h_path
                    if cand_h.exists():
                        h_path = cand_h
                head_field_val = h_path.read_bytes().decode("utf-8").strip()
        elif (
            head_is_typed_literal
            and head_field_val
            and _PLACEHOLDER_TOKEN_RE.search(head_field_val) is not None
        ):
            head_field_val = _expand_gh_placeholders(
                head_field_val, _get_placeholder_slug(), cwd=cwd
            )

    updated = list(gh_args)
    if replayed_head_stdin and head_field_idx is not None and replayed_head_path is not None:
        updated[head_field_idx] = "-F"
        updated[head_field_idx + 1] = f"head=@{replayed_head_path}"
    if not was_abs_url and endpoint != ep_before_q:
        updated[endpoint_idx] = f"{endpoint}{q_sep}{ep_query}" if q_sep else endpoint
    if not was_abs_url and not saw_explicit_hostname:
        updated = insert_options_before_delimiter(
            updated,
            ["--hostname", eff_api_host],
            valued_flags=_API_LONG_VALUED_FLAGS,
            short_valued=_API_SHORT_VALUED,
        )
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
                                environ=env,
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

    if body_field_idx is not None and body_spec is not None:
        body_val = read_body_spec(body_spec)
        if body_is_typed_literal and _PLACEHOLDER_TOKEN_RE.search(body_val) is not None:
            body_val = _expand_gh_placeholders(
                body_val, _get_placeholder_slug(), cwd=cwd
            )
        new_body = _transform_body(body_val, head_hint=head_field_val)
        temp = write_temp_body(new_body, cleanup)
        updated[body_field_idx] = "-F"
        updated[body_field_idx + 1] = f"body=@{temp}"
        return updated

    if is_item_create:
        synthesized = _transform_body("", head_hint=head_field_val)
        if synthesized:
            temp = write_temp_body(synthesized, cleanup)
            return insert_options_before_delimiter(
                updated,
                ["-F", f"body=@{temp}"],
                valued_flags=_API_LONG_VALUED_FLAGS,
                short_valued=_API_SHORT_VALUED,
            )
    return updated if replayed_head_stdin else raw_gh_args
