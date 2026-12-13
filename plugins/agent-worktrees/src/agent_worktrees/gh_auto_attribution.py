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
    infer_slug_and_host,
    resolve_gh_default_host,
    resolve_pr_fill_body_and_base,
    split_global_gh_prefix,
    split_short_cluster,
)
from .providers.attribution_body import restore_or_preserve_description

_FULL_ITEM_URL_RE = re.compile(
    r"^https?://([^/\s?#]+)/([^/\s?#]+/[^/\s?#]+)/(?:pull|pulls|issues)/([0-9]+)(?:[/?#]|$)"
)
_PR_OR_ISSUE_URL_RE = re.compile(r"/(?:pull|pulls|issues)/([0-9]+)(?:[/?#]|$)")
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
    tokens: Sequence[str],
    extra_opts: Sequence[str],
    *,
    valued_flags: frozenset[str] = _CLI_VALUED_FLAGS,
    short_valued: frozenset[str] = CLI_SHORT_VALUED,
) -> list[str]:
    items = list(tokens)
    i = 0
    while i < len(items):
        tok = items[i]
        if tok == "--":
            return [*items[:i], *extra_opts, *items[i:]]
        if tok in valued_flags:
            i += 2
            continue
        if tok.startswith("-") and not tok.startswith("--"):
            short = split_short_cluster(tok, short_valued)
            if short is not None and short[1] is not None and short[2] is None:
                i += 2
                continue
        i += 1
    return [*items, *extra_opts]


def _subcmd_flag_sets(
    group: str | None, verb: str | None
) -> tuple[frozenset[str], frozenset[str]]:
    if group == "pr" and verb == "review":
        return (_CLI_VALUED_FLAGS - {"-a", "-r"}), (CLI_SHORT_VALUED - {"a", "r"})
    return _CLI_VALUED_FLAGS, CLI_SHORT_VALUED


_BOOL_BYPASS_ALIASES: dict[str, str] = {
    "-h": "help",
    "--help": "help",
    "-w": "web",
    "--web": "web",
    "-e": "editor",
    "--editor": "editor",
}


def _parse_pflag_bool(raw_val: str) -> bool:
    norm = raw_val.strip().lower()
    if norm in {"1", "t", "true"}:
        return True
    if norm in {"0", "f", "false"}:
        return False
    return False


def _scan_gh_options(
    args: Sequence[str],
) -> tuple[list[str], bool, set[str], dict[str, bool]]:
    """Strip ``--no-attribution`` and collect seen flags + effective boolean bypass state."""
    cleaned: list[str] = []
    saw_opt_out = False
    seen_opts: set[str] = set()
    active_bools: dict[str, bool] = {}
    subcmd: str | None = None
    subverb: str | None = None
    active_valued = _TOP_VALUED_FLAGS
    active_short_valued = CLI_SHORT_VALUED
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
        if subcmd is None and tok.startswith("-") and not tok.startswith("--"):
            if len(tok) > 2 and tok.startswith("-R"):
                seen_opts.add("-R")
                cleaned.append(tok)
                i += 1
                continue
            top_short = split_short_cluster(tok, frozenset({"R"}))
            if top_short is not None and top_short[1] is None:
                t_bools = top_short[0]
                eq_part = tok.split("=", 1)[1] if "=" in tok else None
                for idx_b, ch in enumerate(t_bools):
                    opt = f"-{ch}"
                    val = (
                        _parse_pflag_bool(eq_part)
                        if (eq_part is not None and idx_b == len(t_bools) - 1)
                        else True
                    )
                    if val:
                        seen_opts.add(opt)
                    alias_key = _BOOL_BYPASS_ALIASES.get(opt)
                    if alias_key is not None:
                        active_bools[alias_key] = val
                cleaned.append(tok)
                i += 1
                continue
        if subcmd in {"pr", "issue"} and tok.startswith("-") and not tok.startswith("--"):
            short = split_short_cluster(tok, active_short_valued)
            if short is not None:
                bools, v_short, inline_val = short
                eq_part = tok.split("=", 1)[1] if (v_short is None and "=" in tok) else None
                for idx_b, ch in enumerate(bools):
                    opt = f"-{ch}"
                    val = (
                        _parse_pflag_bool(eq_part)
                        if (eq_part is not None and idx_b == len(bools) - 1)
                        else True
                    )
                    if val:
                        seen_opts.add(opt)
                    alias_key = _BOOL_BYPASS_ALIASES.get(opt)
                    if alias_key is not None:
                        active_bools[alias_key] = val
                if v_short is not None:
                    seen_opts.add(f"-{v_short}")
                    cleaned.append(tok)
                    if inline_val is None and i + 1 < len(args):
                        cleaned.append(args[i + 1])
                        i += 2
                    else:
                        i += 1
                    continue
                cleaned.append(tok)
                i += 1
                continue
        if tok.startswith("-"):
            opt_name, has_eq, eq_val = tok.partition("=")
            alias_key = _BOOL_BYPASS_ALIASES.get(opt_name)
            if alias_key is not None:
                val = _parse_pflag_bool(eq_val) if has_eq else True
                active_bools[alias_key] = val
                if val:
                    seen_opts.add(opt_name)
            else:
                seen_opts.add(opt_name)
            cleaned.append(tok)
            i += 1
            continue
        if subcmd is None:
            subcmd = tok
            if subcmd == "api":
                active_valued = _API_VALUED_FLAGS
            elif subcmd in {"pr", "issue"}:
                active_valued, active_short_valued = _subcmd_flag_sets(subcmd, None)
        elif subcmd in {"pr", "issue"} and subverb is None:
            subverb = tok
            active_valued, active_short_valued = _subcmd_flag_sets(subcmd, subverb)
        cleaned.append(tok)
        i += 1
    return cleaned, saw_opt_out, seen_opts, active_bools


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


def _git_current_branch(cwd: Path | None) -> str | None:
    if cwd is None or not cwd.is_dir():
        return None
    try:
        sym = subprocess.run(
            ["git", "-C", str(cwd), "symbolic-ref", "--quiet", "--short", "HEAD"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=3.0,
            **no_window_kwargs(),
        )
        if sym.returncode == 0 and isinstance(sym.stdout, str) and sym.stdout.strip():
            return sym.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def _verify_selectorless_pr_repo(
    data: dict[str, object], eff_slug: str, eff_host: str
) -> None:
    raw_url = data.get("url")
    if not isinstance(raw_url, str) or not raw_url.strip():
        return
    u_slug, u_host, _ = _resolve_selector_target("", "", raw_url.strip())
    want_h = core._canonicalize_host(
        eff_host or "github.com", provider_name="github"
    ).casefold()
    got_h = core._canonicalize_host(
        u_host or "github.com", provider_name="github"
    ).casefold()
    if not u_slug or u_slug.casefold() != eff_slug.casefold() or got_h != want_h:
        raise ValueError(
            f"Current-branch PR ({raw_url}) does not belong to target repository {eff_slug}"
        )


def _run_bounded_gh_read(
    cmd: list[str],
    *,
    env: Mapping[str, str],
    runner: Callable[..., subprocess.CompletedProcess[str]],
    cwd: Path | None = None,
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
    if cwd is not None and cwd.is_dir():
        kwargs["cwd"] = str(cwd)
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
    cwd: Path | None = None,
) -> tuple[str, int | None, str]:
    eff_slug, eff_host, num = _resolve_selector_target(slug, hostname, selector)
    if num is not None:
        endpoint = f"repos/{eff_slug}/{'pulls' if kind == 'pr' else 'issues'}/{num}"
        cmd = [gh_executable, "api"]
        if eff_host:
            cmd.extend(["--hostname", eff_host])
        cmd.append(endpoint)
        proc = _run_bounded_gh_read(cmd, env=env, runner=runner, cwd=cwd)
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
        cur_branch = _git_current_branch(cwd) if not selector else None
        eff_sel = selector or cur_branch
        proc_view: subprocess.CompletedProcess[str] | None = None
        used_selectorless = False
        if eff_sel:
            cmd = [
                gh_executable,
                "pr",
                "view",
                eff_sel,
                "--repo",
                repo_spec,
                "--json",
                "number,body",
            ]
            proc_view = _run_bounded_gh_read(cmd, env=env, runner=runner, cwd=cwd)
        if not selector and (proc_view is None or proc_view.returncode != 0):
            fb_env = {**env, **({"GH_HOST": eff_host} if eff_host else {})}
            proc_view = _run_bounded_gh_read(
                [gh_executable, "pr", "view", "--json", "number,body,url"],
                env=fb_env,
                runner=runner,
                cwd=cwd,
            )
            used_selectorless = True
        if proc_view is None or proc_view.returncode != 0:
            raise ValueError(
                "Could not read current PR description before rewrite; refusing write"
            )
        try:
            data = json.loads(proc_view.stdout or "")
        except ValueError as exc:
            raise ValueError("Malformed PR view response before rewrite; refusing write") from exc
        if not isinstance(data, dict) or not isinstance(data.get("number"), int):
            raise ValueError("Unavailable PR identity before description rewrite; refusing write")
        if used_selectorless:
            _verify_selectorless_pr_repo(data, eff_slug, eff_host)
        raw_body = data.get("body")
        if raw_body is not None and not isinstance(raw_body, str):
            raise ValueError("Unsupported PR body representation before rewrite")
        return eff_slug, int(data["number"]), (raw_body or "")

    raise ValueError("Issue edit requires an explicit issue number or URL")


def _extract_cli_body_arg(
    tokens: list[str],
    *,
    allow_fill: bool = False,
    cli_valued_flags: frozenset[str] = _CLI_VALUED_FLAGS,
    short_valued: frozenset[str] = CLI_SHORT_VALUED,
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
    valued_flags = cli_valued_flags - {"-b", "--body", "-F", "--body-file"}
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
        short = split_short_cluster(tok, short_valued)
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


def _prepare_gh_api_args(
    gh_executable: str,
    raw_gh_args: list[str],
    *,
    resolve_placeholder_slug: Callable[[str], str] | None = None,
    env: Mapping[str, str],
    cwd: Path | None,
    cleanup: list[Path],
    runner: Callable[..., subprocess.CompletedProcess[str]],
) -> list[str]:
    from . import gh_api_attribution

    return gh_api_attribution.prepare_gh_api_args(
        gh_executable,
        raw_gh_args,
        resolve_placeholder_slug=resolve_placeholder_slug,
        env=env,
        cwd=cwd,
        cleanup=cleanup,
        runner=runner,
        fetch_item_body=_fetch_gh_item_body,
        run_bounded_read=_run_bounded_gh_read,
        read_body_spec=_read_body_spec,
        write_temp_body=_write_temp_body,
        write_temp_bytes=_write_temp_bytes,
        insert_options_before_delimiter=_insert_options_before_delimiter,
    )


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
    args, saw_opt_out, seen_opts, active_bools = _scan_gh_options(gh_args)
    if saw_opt_out:
        return args, []
    if not core.auto_attribution_enabled(environ=env):
        return args, []
    if active_bools.get("help") is True:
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
                gh_executable,
                sub_args,
                resolve_placeholder_slug=lambda api_host: infer_slug_and_host(
                    target,
                    global_prefix,
                    {**env, "GH_HOST": api_host},
                    _TOP_VALUED_FLAGS,
                    cwd=eff_cwd,
                )[0],
                env=env,
                cwd=eff_cwd,
                cleanup=cleanup,
                runner=run_fn,
            )
            return [*global_prefix, *prepared_api], cleanup

        group, verb = sub_args[0], sub_args[1]
        if group not in {"pr", "issue"} or verb not in {"create", "edit", "comment", "review"}:
            return args, []
        if active_bools.get("web") is True or active_bools.get("editor") is True:
            return args, []

        sub_valued, sub_short = _subcmd_flag_sets(group, verb)
        default_slug, default_host = infer_slug_and_host(
            target,
            [*global_prefix, *sub_args[2:]],
            env,
            sub_valued,
            short_valued=sub_short,
            cwd=eff_cwd,
        )
        stripped_tail, body_spec, selectors, head_branch, base_branch, fill_mode = (
            _extract_cli_body_arg(
                sub_args[2:],
                allow_fill=(group == "pr" and verb == "create"),
                cli_valued_flags=sub_valued,
                short_valued=sub_short,
            )
        )
        selector = selectors[0] if selectors else None
        eff_slug, eff_host, sel_num = _resolve_selector_target(
            default_slug, default_host, selector
        )
        if not eff_slug:
            return args, []
        eff_dest_host = core._canonicalize_host(
            eff_host or resolve_gh_default_host(env), provider_name="github"
        )

        has_title = bool(seen_opts & {"-t", "--title"})
        needs_repo_pin = (
            not (seen_opts & {"-R", "--repo"})
            and not env.get("GH_REPO", "").strip()
            and "://" not in (selector or "")
        )
        pinned_repo_opts = (
            ["--repo", f"{eff_dest_host}/{eff_slug}"] if needs_repo_pin else []
        )
        if body_spec is None:
            if group == "pr" and verb == "create" and fill_mode is not None:
                marker = core.resolve_publication_marker(
                    eff_slug,
                    head_branch=head_branch,
                    target_host=eff_dest_host,
                    cwd=eff_cwd,
                    environ=env,
                    include_branch_pr=False,
                )
                if marker:
                    generated, resolved_base = resolve_pr_fill_body_and_base(
                        fill_mode,
                        eff_slug,
                        cwd=eff_cwd,
                        base_branch=base_branch,
                        head_branch=head_branch,
                        target_host=eff_dest_host,
                        gh_executable=gh_executable,
                        env=env,
                        runner=run_fn,
                    )
                    final_fill = restore_or_preserve_description(
                        "", generated, fallback_marker=marker
                    )
                    temp = _write_temp_body(final_fill, cleanup)
                    adjusted = adjust_fill_flags(
                        stripped_tail, _CLI_VALUED_FLAGS, has_title=has_title
                    )
                    pinned_base_opts = (
                        ["--base", resolved_base]
                        if (resolved_base and not base_branch)
                        else []
                    )
                    tail = _insert_options_before_delimiter(
                        adjusted,
                        [*pinned_repo_opts, *pinned_base_opts, "--body-file", str(temp)],
                        valued_flags=sub_valued,
                        short_valued=sub_short,
                    )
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
                hostname=eff_dest_host,
                env=env,
                runner=run_fn,
                cwd=eff_cwd,
            )
            if group == "pr" and selector is None and item_num is not None:
                stripped_tail = [str(item_num), *stripped_tail]
            sanitized_current = core.sanitize_unattributed_body(
                current_body,
                eff_slug,
                pr_number=item_num,
                head_branch=head_branch,
                target_host=eff_dest_host,
                cwd=eff_cwd,
                environ=env,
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
                    environ=env,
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
                        environ=env,
                    )
        else:
            if verb == "review" and not body_text.strip():
                return args, []
            pr_num = (
                sel_num
                if (group == "pr" or (group == "issue" and verb == "comment"))
                else None
            )
            eff_head = head_branch
            include_branch_pr = verb != "create"
            if group == "pr" and verb in {"comment", "review"} and pr_num is None:
                if selector and "://" not in selector:
                    eff_head = selector.split(":", 1)[-1].strip() or eff_head
                elif not selector and not eff_head:
                    eff_head = _git_current_branch(eff_cwd)
                repo_spec = f"{eff_host}/{eff_slug}" if eff_host else eff_slug
                view_sel = selector or eff_head
                if view_sel:
                    view_cmd = [
                        gh_executable,
                        "pr",
                        "view",
                        view_sel,
                        "--repo",
                        repo_spec,
                        "--json",
                        "number",
                    ]
                    try:
                        v_proc = _run_bounded_gh_read(
                            view_cmd, env=env, runner=run_fn, cwd=eff_cwd
                        )
                        if v_proc.returncode == 0:
                            v_obj = json.loads(v_proc.stdout or "")
                            if isinstance(v_obj, dict) and isinstance(
                                v_obj.get("number"), int
                            ):
                                pr_num = int(v_obj["number"])
                    except (ValueError, OSError, subprocess.SubprocessError):
                        pass
                if pr_num is None and not selector:
                    fb_env = {
                        **env,
                        **({"GH_HOST": eff_dest_host} if eff_dest_host else {}),
                    }
                    try:
                        v_proc = _run_bounded_gh_read(
                            [gh_executable, "pr", "view", "--json", "number,url"],
                            env=fb_env,
                            runner=run_fn,
                            cwd=eff_cwd,
                        )
                        if v_proc.returncode == 0:
                            v_obj = json.loads(v_proc.stdout or "")
                            if isinstance(v_obj, dict) and isinstance(
                                v_obj.get("number"), int
                            ):
                                _verify_selectorless_pr_repo(
                                    v_obj, eff_slug, eff_dest_host
                                )
                                pr_num = int(v_obj["number"])
                    except (ValueError, OSError, subprocess.SubprocessError):
                        pass
                if pr_num is None and selector:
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
                        and (local_pr.state or "").strip().casefold() == "open"
                    ):
                        pr_num = local_pr.number
                if selector is None:
                    if pr_num is not None and needs_repo_pin:
                        stripped_tail = [str(pr_num), *stripped_tail]
                    elif pr_num is None:
                        pinned_repo_opts = []
                        include_branch_pr = False
            elif group == "issue" and verb == "comment" and selector is None:
                pinned_repo_opts = []
            final_body = core.stamp_body(
                body_text,
                eff_slug,
                pr_number=pr_num,
                head_branch=eff_head,
                target_host=eff_dest_host,
                cwd=eff_cwd,
                environ=env,
                include_branch_pr=include_branch_pr,
            )

        temp = _write_temp_body(final_body, cleanup)
        if group == "pr" and verb == "create" and fill_mode is not None:
            stripped_tail = adjust_fill_flags(
                stripped_tail, _CLI_VALUED_FLAGS, has_title=has_title
            )
        tail = _insert_options_before_delimiter(
            stripped_tail,
            [*pinned_repo_opts, "--body-file", str(temp)],
            valued_flags=sub_valued,
            short_valued=sub_short,
        )
        return [*global_prefix, group, verb, *tail], cleanup
    except Exception:
        for p in cleanup:
            p.unlink(missing_ok=True)
        raise
