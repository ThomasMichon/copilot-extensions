"""Early lazy-import entry and read-only classifier for ``repos gh``.

Keeps ``agent-worktrees repos gh`` out of ``__main__.py`` and skips
``auto_attribution`` / ``installation_cli`` initialization for provably
read-only ``gh`` verbs while retaining every repository-scoped authentication,
attribution, and publication gate (ThomasMichon/copilot-extensions#17695).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence

_TOP_VALUED_FLAGS = frozenset({"-R", "--repo"})
_CLI_VALUED_FLAGS = frozenset({
    "-R", "--repo", "-b", "--body", "-F", "--body-file", "-t", "--title",
    "-B", "--base", "-H", "--head", "-l", "--label", "--add-label",
    "--remove-label", "-a", "--assignee", "--add-assignee", "--remove-assignee",
    "-r", "--reviewer", "--add-reviewer", "--remove-reviewer", "-m", "--milestone",
    "-p", "--project", "--add-project", "--remove-project", "-T", "--template",
    "--recover",
})
_CLI_SHORT_VALUED = frozenset({"b", "F", "t", "B", "H", "R", "l", "a", "r", "m", "p", "T"})
_PR_ISSUE_WRITE_VERBS = frozenset({"create", "edit", "comment", "review"})
_API_WRITE_METHODS = frozenset({"POST", "PATCH"})
_API_WRITE_PAYLOAD_FLAGS = frozenset({"--input", "-f", "--raw-field", "-F", "--field"})
_API_VALUED_FLAGS = frozenset({
    "-X", "--method", "-H", "--header", "-q", "--jq", "-t", "--template",
    "--hostname", "--input", "-f", "--raw-field", "-F", "--field", "--cache",
    "-p", "--preview",
})
_API_SHORT_VALUED = frozenset({"X", "H", "q", "t", "p", "f", "F"})


def _parse_pflag_bool(raw_val: str) -> bool:
    return raw_val.strip().lower() in {"1", "t", "true"}


def _split_short_cluster(
    tok: str, short_valued: frozenset[str],
) -> tuple[str, str | None, str | None] | None:
    if not tok.startswith("-") or tok.startswith("--") or len(tok) < 2:
        return None
    body = tok[1:]
    if not body or body[0] == "=" or not body[0].isalpha():
        return None
    bools: list[str] = []
    for idx, ch in enumerate(body):
        if ch == "=":
            return "".join(bools), None, None
        if not ch.isalpha():
            return None
        if ch in short_valued:
            rest = body[idx + 1 :]
            if rest.startswith("="):
                return "".join(bools), ch, rest[1:]
            return "".join(bools), ch, (rest if rest else None)
        bools.append(ch)
    return "".join(bools), None, None


def _strip_no_attribution_and_check_help(
    gh_args: Sequence[str],
) -> tuple[list[str], bool, bool]:
    """Strip ``--no-attribution`` before ``--`` and report ``(cleaned, opt_out, is_help)``."""
    cleaned: list[str] = []
    saw_opt_out = False
    is_help = False
    subcmd: str | None = None
    subverb: str | None = None
    active_valued = _TOP_VALUED_FLAGS
    active_short = frozenset({"R"})
    i = 0
    while i < len(gh_args):
        tok = gh_args[i]
        if tok == "--":
            cleaned.extend(gh_args[i:])
            break
        if tok == "--no-attribution":
            saw_opt_out = True
            i += 1
            continue
        if tok in active_valued:
            cleaned.append(tok)
            if i + 1 < len(gh_args):
                cleaned.append(gh_args[i + 1])
                i += 2
            else:
                i += 1
            continue
        if tok in {"-h", "--help"}:
            is_help = True
        elif tok.startswith("--help="):
            is_help = _parse_pflag_bool(tok.split("=", 1)[1])
        elif tok.startswith("-") and not tok.startswith("--"):
            short = _split_short_cluster(tok, active_short)
            if short is not None:
                bools, v_short, inline_val = short
                if "h" in bools:
                    eq_part = tok.split("=", 1)[1] if (v_short is None and "=" in tok) else None
                    is_help = (
                        _parse_pflag_bool(eq_part)
                        if (eq_part is not None and bools[-1] == "h")
                        else True
                    )
                cleaned.append(tok)
                if v_short is not None and inline_val is None and i + 1 < len(gh_args):
                    cleaned.append(gh_args[i + 1])
                    i += 2
                else:
                    i += 1
                continue
        elif not tok.startswith("-"):
            if subcmd is None:
                subcmd = tok
                if subcmd == "api":
                    active_valued = _API_VALUED_FLAGS
                    active_short = _API_SHORT_VALUED
                elif subcmd in {"pr", "issue"}:
                    active_valued = _CLI_VALUED_FLAGS
                    active_short = _CLI_SHORT_VALUED
            elif subcmd in {"pr", "issue"} and subverb is None:
                subverb = tok
                if subcmd == "pr" and subverb == "review":
                    active_valued = _CLI_VALUED_FLAGS - {"-a", "-r"}
                    active_short = _CLI_SHORT_VALUED - {"a", "r"}
        cleaned.append(tok)
        i += 1
    return cleaned, saw_opt_out, is_help


def _split_global_prefix(args: Sequence[str]) -> list[str]:
    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--" or not tok.startswith("-"):
            return list(args[i:])
        if tok in _TOP_VALUED_FLAGS and i + 1 < len(args):
            i += 2
            continue
        short = _split_short_cluster(tok, frozenset({"R"}))
        if short is not None and short[1] == "R" and short[2] is None and i + 1 < len(args):
            i += 2
            continue
        i += 1
    return []


def _api_args_may_write(api_args: Sequence[str]) -> bool:
    """Return True when ``gh api`` args can perform a POST/PATCH or carry a write payload."""
    method: str | None = None
    has_write_payload = False
    i = 0
    while i < len(api_args):
        tok = api_args[i]
        if tok == "--":
            break
        if tok in {"-X", "--method"}:
            if i + 1 < len(api_args):
                method = api_args[i + 1].upper()
                i += 2
                continue
            return True
        if tok.startswith("--method="):
            method = tok.split("=", 1)[1].upper()
            i += 1
            continue
        if tok in _API_WRITE_PAYLOAD_FLAGS or tok.startswith(
            ("--input=", "--raw-field=", "--field=")
        ):
            has_write_payload = True
            if tok in _API_WRITE_PAYLOAD_FLAGS and i + 1 < len(api_args):
                i += 2
            else:
                i += 1
            continue
        if tok in _API_VALUED_FLAGS:
            i += 2 if i + 1 < len(api_args) else 1
            continue
        if tok.startswith("-") and not tok.startswith("--"):
            short = _split_short_cluster(tok, _API_SHORT_VALUED)
            if short is not None:
                _bools, v_short, inline_val = short
                if v_short in {"f", "F"}:
                    has_write_payload = True
                elif v_short == "X":
                    val = (
                        inline_val
                        if inline_val is not None
                        else (api_args[i + 1] if i + 1 < len(api_args) else "")
                    )
                    method = val.upper()
                step = (
                    2
                    if (v_short is not None and inline_val is None and i + 1 < len(api_args))
                    else 1
                )
                i += step
                continue
        i += 1
    eff_method = method or ("POST" if has_write_payload else "GET")
    return eff_method in _API_WRITE_METHODS


def gh_args_need_attribution(gh_args: Sequence[str]) -> tuple[bool, list[str]]:
    """Classify whether ``gh_args`` can require source attribution without heavy imports.

    Returns ``(needs_attribution, effective_args)``. When ``needs_attribution`` is
    ``False``, ``effective_args`` already has ``--no-attribution`` stripped and is
    ready to pass directly to ``gh``. When ``True``, callers must run the full
    ``auto_attribution.prepare_gh_invocation`` gate on the original ``gh_args``.
    """
    cleaned, saw_opt_out, is_help = _strip_no_attribution_and_check_help(gh_args)
    if saw_opt_out or is_help:
        return False, cleaned
    sub_args = _split_global_prefix(cleaned)
    if len(sub_args) < 2:
        return False, cleaned
    group = sub_args[0]
    if group == "api":
        if _api_args_may_write(sub_args[1:]):
            return True, list(gh_args)
        return False, cleaned
    if group in {"pr", "issue"} and sub_args[1] in _PR_ISSUE_WRITE_VERBS:
        return True, list(gh_args)
    return False, cleaned


def select_repos_gh(argv: list[str]) -> Callable[[], int] | None:
    """Select ``repos gh`` invocations without imports or filesystem I/O."""
    if not argv:
        return None
    args = argv[1:] if argv[0] == "agent-worktrees" else argv
    explicit_project: str | None = None
    index = 0
    while index < len(args):
        tok = args[index]
        if tok in ("--project", "-p"):
            if explicit_project is not None or index + 1 >= len(args):
                return None
            value = args[index + 1].strip()
            if not value or value.startswith("-"):
                return None
            explicit_project = value
            index += 2
            continue
        if tok.startswith("--project="):
            if explicit_project is not None:
                return None
            value = tok.split("=", 1)[1].strip()
            if not value or value.startswith("-"):
                return None
            explicit_project = value
            index += 1
            continue
        break
    if index + 2 > len(args) or args[index] != "repos" or args[index + 1] != "gh":
        return None
    rest = tuple(args[index + 2 :])
    if not rest:
        return None
    # Preserve `repos_cli.py`'s existing help handling when `-h`/`--help` appears.
    if "--help" in rest or "-h" in rest:
        return None
    # Decline trailing `--project`/`-p` flags before `--` so the legacy dispatcher
    # extracts them identically to `invocation_project._extract_project_flag`.
    for tok in rest:
        if tok == "--":
            break
        if tok in ("--project", "-p") or tok.startswith("--project="):
            return None
    return lambda: _run_repos_gh(rest, explicit_project)


def _run_repos_gh(rest: tuple[str, ...], explicit_project: str | None) -> int:
    from . import output
    from .repos_gh_cli import run_repos_gh

    output.ensure_utf8_stdio()
    return run_repos_gh(rest, host_mod=None, explicit_project=explicit_project)
