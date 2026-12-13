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
from . import repos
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
        if not tok.startswith("-"):
            selectors.append(tok)
        out.append(tok)
        i += 1
    return out, body_spec, tuple(selectors), head_branch, base_branch, fill_mode


def _git_stdout(git_dir: Path, *git_args: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "-C", str(git_dir), *git_args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=5.0,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _compose_pr_fill_body(
    fill_mode: str,
    target_slug: str,
    *,
    cwd: Path | None,
    base_branch: str | None,
    head_branch: str | None,
) -> str:
    resolved_cwd = (cwd or Path.cwd()).resolve()
    source_rec, _, _, _, _ = core.resolve_source_and_agent_records(
        target_slug, head_branch=head_branch, cwd=resolved_cwd
    )
    candidates: list[Path] = []
    if source_rec is not None and source_rec.worktree_path:
        candidates.append(Path(source_rec.worktree_path))
    candidates.append(resolved_cwd)
    git_dir = next(
        (
            p
            for p in candidates
            if p.is_dir()
            and (_git_stdout(p, "rev-parse", "--is-inside-work-tree") or "").strip() == "true"
        ),
        None,
    )
    if git_dir is None:
        return ""

    clean_head = head_branch.split(":", 1)[-1].strip() if head_branch else ""
    head_cands = [clean_head, f"origin/{clean_head}", "HEAD"] if clean_head else ["HEAD"]
    head_ref: str | None = None
    head_sha: str | None = None
    for cand in head_cands:
        sha = _git_stdout(git_dir, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}")
        if sha is not None:
            head_ref, head_sha = cand, sha.strip()
            break
    if head_ref is None:
        return ""

    base_ref: str | None = None
    if base_branch:
        for cand in (f"origin/{base_branch}", base_branch):
            if (
                _git_stdout(git_dir, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}")
                is not None
            ):
                base_ref = cand
                break
    else:
        remote_cands: list[str] = []
        sym = _git_stdout(git_dir, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
        if sym and sym.strip().startswith("refs/remotes/"):
            remote_cands.append(sym.strip().removeprefix("refs/remotes/"))
        remote_cands.extend(("origin/main", "origin/master", "origin/dev"))
        for cand in remote_cands:
            if (
                _git_stdout(git_dir, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}")
                is not None
            ):
                base_ref = cand
                break
        if base_ref is None:
            for cand in ("main", "master", "dev"):
                sha = _git_stdout(
                    git_dir, "rev-parse", "--verify", "--quiet", f"{cand}^{{commit}}"
                )
                if sha is not None and sha.strip() != head_sha:
                    base_ref = cand
                    break

    raw_log = (
        _git_stdout(
            git_dir, "log", "--reverse", "--format=%x1e%s%x1f%b", f"{base_ref}..{head_ref}"
        )
        if base_ref is not None
        else _git_stdout(git_dir, "log", "-1", "--format=%x1e%s%x1f%b", head_ref)
    )
    commits: list[tuple[str, str]] = []
    for rec in (raw_log or "").split("\x1e"):
        if "\x1f" not in rec:
            continue
        subj, cbody = rec.split("\x1f", 1)
        if subj.strip() or cbody.strip():
            commits.append((subj.strip(), cbody.strip()))
    if not commits:
        return ""

    def _indent(text: str) -> str:
        return "\n".join(f"  {ln}" if ln.strip() else "" for ln in text.splitlines())

    if len(commits) == 1:
        subj, cbody = commits[0]
        if fill_mode == "fill-verbose":
            return f"- {subj}\n\n{_indent(cbody)}" if cbody else f"- {subj}"
        return cbody
    if fill_mode == "fill-first":
        return commits[0][1]
    if fill_mode == "fill":
        return "\n".join(f"- {subj}" for subj, _ in commits)
    return "\n\n".join(
        f"- {subj}\n\n{_indent(cbody)}" if cbody else f"- {subj}" for subj, cbody in commits
    )


def _adjust_fill_flags(tokens: Sequence[str], *, has_title: bool) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--":
            out.extend(tokens[i:])
            break
        if tok in _CLI_VALUED_FLAGS:
            out.append(tok)
            if i + 1 < len(tokens):
                out.append(tokens[i + 1])
                i += 2
            else:
                i += 1
            continue
        if tok in {"-f", "--fill", "--fill-first", "--fill-verbose"}:
            if not has_title:
                out.append("--fill" if tok == "--fill-verbose" else tok)
            i += 1
            continue
        out.append(tok)
        i += 1
    return out


def _read_body_spec(body_spec: tuple[str, str]) -> str:
    mode, value = body_spec
    if mode == "literal":
        return value
    return sys.stdin.read() if value == "-" else Path(value).read_bytes().decode("utf-8")


def _infer_slug_and_host(
    target: str, tokens: Sequence[str], env: Mapping[str, str]
) -> tuple[str, str]:
    default_host = env.get("GH_HOST", "").strip()
    other_valued = _CLI_VALUED_FLAGS - {"-R", "--repo"}
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            break
        if tok in other_valued:
            idx += 2
            continue
        cand_raw: str | None = None
        if tok in {"-R", "--repo"} and idx + 1 < len(tokens):
            cand_raw = tokens[idx + 1].strip()
            idx += 2
        elif tok.startswith("--repo="):
            cand_raw = tok.split("=", 1)[1].strip()
            idx += 1
        else:
            idx += 1
        if cand_raw:
            parts = [p for p in cand_raw.split("/") if p]
            if len(parts) == 3 and "." in parts[0]:
                slug_cand = f"{parts[1]}/{parts[2]}"
                if _SLUG_RE.fullmatch(slug_cand):
                    return slug_cand, parts[0]
            if _SLUG_RE.fullmatch(cand_raw):
                return cand_raw, default_host
    if _SLUG_RE.fullmatch(target.strip()):
        return target.strip(), default_host
    try:
        reg = repos.read_registry()
        entry = reg.repos.get(target.strip())
        if entry is not None:
            derived = str(repos.github_slug(entry.remote or "") or "")
            host = str(repos.derive_https_host(entry.remote or "") or default_host)
            if derived and _SLUG_RE.fullmatch(derived):
                return derived, host
    except Exception:
        pass
    return "", default_host


def _normalize_gh_api_tokens(gh_args: Sequence[str]) -> list[str]:
    """Expand joined ``--raw-field=k=v`` / ``--field=k=v`` / ``-fk=v`` / ``-Fk=v`` tokens."""
    norm: list[str] = []
    after_delim = False
    for tok in gh_args:
        if after_delim:
            norm.append(tok)
            continue
        if tok == "--":
            after_delim = True
            norm.append(tok)
            continue
        if tok.startswith("--raw-field="):
            norm.extend(("--raw-field", tok.split("=", 1)[1]))
        elif tok.startswith("--field="):
            norm.extend(("--field", tok.split("=", 1)[1]))
        elif len(tok) > 2 and tok[:2] in {"-f", "-F"} and "=" in tok[2:]:
            norm.extend((tok[:2], tok[2:]))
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

    valued = {"-X", "--method", "-H", "--header", "-q", "--jq", "-t", "--template", "--hostname"}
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
    elif m := _API_ISSUE_COMMENT_RE.match(endpoint):
        slug = m.group(1)
        pr_num = int(m.group(2)) if m.group(2) else None
    else:
        return gh_args

    def _transform_body(raw_body: str, *, head_hint: str | None = None) -> str:
        eff_api_host = hostname or "github.com"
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
            if core._safe_published_marker(current_body) is not None:
                return restore_or_preserve_description(current_body, raw_body)
            fallback = core.resolve_publication_marker(
                slug,
                pr_number=(pr_num if fetch_kind == "pr" else None),
                target_host=eff_api_host,
                cwd=cwd,
            )
            if not fallback:
                return core.sanitize_unattributed_body(
                    raw_body,
                    slug,
                    pr_number=(pr_num if fetch_kind == "pr" else None),
                    target_host=eff_api_host,
                    cwd=cwd,
                )
            return restore_or_preserve_description(
                current_body, raw_body, fallback_marker=fallback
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
    if body_field_idx is not None and body_spec is not None:
        body_val = _read_body_spec(body_spec)
        new_body = _transform_body(body_val, head_hint=head_field_val)
        temp = _write_temp_body(new_body, cleanup)
        updated[body_field_idx] = "-F"
        updated[body_field_idx + 1] = f"body=@{temp}"
        return updated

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
            if isinstance(raw_p_body, str) or (
                is_description_rewrite and has_body_key and raw_p_body is None
            ):
                payload["body"] = _transform_body(raw_p_body or "", head_hint=eff_head)
                temp_json = _write_temp_body(json.dumps(payload, ensure_ascii=False), cleanup)
                if updated[input_idx].startswith("--input="):
                    updated[input_idx] = f"--input={temp_json}"
                else:
                    updated[input_idx] = str(temp_json)
                return updated
            if is_item_create and raw_p_body is None:
                synthesized = _transform_body("", head_hint=eff_head)
                if synthesized:
                    payload["body"] = synthesized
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
    if not core.auto_attribution_enabled() or len(args) < 2:
        return args, []
    if seen_opts & {"-h", "--help"}:
        return args, []

    run_fn = subprocess.run if runner is None else runner
    cleanup: list[Path] = []

    try:
        if args[0] == "api":
            return (
                _prepare_gh_api_args(
                    gh_executable, args, env=env, cwd=cwd, cleanup=cleanup, runner=run_fn
                ),
                cleanup,
            )

        group, verb = args[0], args[1]
        if group not in {"pr", "issue"} or verb not in {"create", "edit", "comment", "review"}:
            return args, []
        if seen_opts & {"-w", "--web", "-e", "--editor"}:
            return args, []

        default_slug, default_host = _infer_slug_and_host(target, args[2:], env)
        stripped_tail, body_spec, selectors, head_branch, base_branch, fill_mode = (
            _extract_cli_body_arg(args[2:], allow_fill=(group == "pr" and verb == "create"))
        )
        selector = selectors[0] if selectors else None
        eff_slug, eff_host, sel_num = _resolve_selector_target(
            default_slug, default_host, selector
        )
        if not eff_slug:
            return args, []
        eff_dest_host = eff_host or "github.com"

        has_title = bool(seen_opts & {"-t", "--title"})
        if body_spec is None:
            if group == "issue" and verb == "create" and has_title:
                marker = core.resolve_publication_marker(
                    eff_slug, target_host=eff_dest_host, cwd=cwd
                )
                if marker:
                    temp = _write_temp_body(f"{marker}\n", cleanup)
                    tail = _insert_options_before_delimiter(
                        stripped_tail, ["--body-file", str(temp)]
                    )
                    return [group, verb, *tail], cleanup
            if group == "pr" and verb == "create" and fill_mode is not None:
                marker = core.resolve_publication_marker(
                    eff_slug, head_branch=head_branch, target_host=eff_dest_host, cwd=cwd
                )
                if marker:
                    generated = _compose_pr_fill_body(
                        fill_mode,
                        eff_slug,
                        cwd=cwd,
                        base_branch=base_branch,
                        head_branch=head_branch,
                    )
                    final_fill = restore_or_preserve_description(
                        "", generated, fallback_marker=marker
                    )
                    temp = _write_temp_body(final_fill, cleanup)
                    adjusted = _adjust_fill_flags(stripped_tail, has_title=has_title)
                    tail = _insert_options_before_delimiter(adjusted, ["--body-file", str(temp)])
                    return [group, verb, *tail], cleanup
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
            if core._safe_published_marker(current_body) is not None:
                final_body = restore_or_preserve_description(current_body, body_text)
            else:
                fallback = core.resolve_publication_marker(
                    eff_slug,
                    pr_number=(item_num if group == "pr" else None),
                    head_branch=head_branch,
                    target_host=eff_dest_host,
                    cwd=cwd,
                )
                final_body = (
                    restore_or_preserve_description(
                        current_body, body_text, fallback_marker=fallback
                    )
                    if fallback
                    else core.sanitize_unattributed_body(
                        body_text,
                        eff_slug,
                        pr_number=(item_num if group == "pr" else None),
                        head_branch=head_branch,
                        target_host=eff_dest_host,
                        cwd=cwd,
                    )
                )
        else:
            if verb == "review" and not body_text.strip():
                return args, []
            pr_num = sel_num if group == "pr" else None
            final_body = core.stamp_body(
                body_text,
                eff_slug,
                pr_number=pr_num,
                head_branch=head_branch,
                target_host=eff_dest_host,
                cwd=cwd,
            )

        temp = _write_temp_body(final_body, cleanup)
        if group == "pr" and verb == "create" and fill_mode is not None:
            stripped_tail = _adjust_fill_flags(stripped_tail, has_title=has_title)
        tail = _insert_options_before_delimiter(stripped_tail, ["--body-file", str(temp)])
        return [group, verb, *tail], cleanup
    except Exception:
        for p in cleanup:
            p.unlink(missing_ok=True)
        raise
