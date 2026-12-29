"""Default repository selector and PowerShell ``--json`` diagnostics for ``repos gh``."""

from __future__ import annotations

import re
from collections.abc import Sequence

from . import repos

_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_HOST_SLUG_RE = re.compile(
    r"^[A-Za-z0-9_.:-]*[.:][A-Za-z0-9_.:-]*/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"
)
_URL_PREFIX_RE = re.compile(r"^https?://", re.IGNORECASE)
_JSON_FIELD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
_JSON_FIELD_LIST_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*(?:,[A-Za-z][A-Za-z0-9_]*)*$")
_GH_ARG_ERROR_RE = re.compile(
    r"(?:"
    r'unknown arguments?\s+(?:"[^"]+"|\[[^\]]+\])'
    r'|unknown command\s+"[^"]+"\s+for\s+"gh\b'
    r"|accepts\s+(?:at most\s+|at least\s+|between\s+\d+\s+and\s+)?"
    r"\d+\s+arg\(s\),\s+received\s+\d+"
    r")",
    re.IGNORECASE,
)

_FLAG_SCOPED_GROUPS = frozenset({"pr", "issue", "run", "release", "workflow"})
_URL_SELECTOR_GROUPS = frozenset({"pr", "issue"})
_REPO_NESTED_FLAG_SUBCMDS = frozenset({"autolink", "deploy-key"})
_REPO_DIRECT_FLAG_SUBCMDS = frozenset({"read-dir", "read-file", "rename"})

_SHARED_LONG_VALUED = frozenset({
    "--repo", "--jq", "--json", "--template", "--limit", "--hostname",
})
_PR_ISSUE_LONG_VALUED = _SHARED_LONG_VALUED | frozenset({
    "--body", "--body-file", "--title", "--base", "--head", "--label", "--add-label",
    "--remove-label", "--assignee", "--add-assignee", "--remove-assignee", "--reviewer",
    "--add-reviewer", "--remove-reviewer", "--milestone", "--project", "--add-project",
    "--remove-project", "--recover", "--search", "--state", "--author", "--app",
    "--mention", "--type", "--reason", "--match-head-commit", "--subject",
    "--author-email", "--branch", "--branch-repo", "--interval", "--name",
})
_RUN_LONG_VALUED = _SHARED_LONG_VALUED | frozenset({
    "--branch", "--commit", "--created", "--event", "--status", "--user", "--workflow",
    "--dir", "--name", "--pattern", "--job", "--attempt", "--interval",
})
_RELEASE_LONG_VALUED = _SHARED_LONG_VALUED | frozenset({
    "--discussion-category", "--notes", "--notes-file", "--notes-start-tag", "--target",
    "--title", "--dir", "--output", "--pattern", "--tag", "--format", "--digest-alg",
    "--attestation-file",
})
_WORKFLOW_LONG_VALUED = _SHARED_LONG_VALUED | frozenset({"--ref", "--raw-field", "--field"})
_REPO_FLAG_LONG_VALUED = _SHARED_LONG_VALUED | frozenset({"--ref", "--output", "--title"})
_REPO_VIEW_LONG_VALUED = frozenset({"--branch", "--jq", "--json", "--template"})
_REPO_VIEW_SHORT_VALUED = frozenset({"b", "q", "t"})
_TOP_VALUED_FLAGS = frozenset({"-R", "--repo"})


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


def _short_has_help(tok: str, bools: str, valued_short: str | None) -> bool:
    if "h" not in bools:
        return False
    eq_part = tok.split("=", 1)[1] if (valued_short is None and "=" in tok) else None
    if eq_part is not None and bools[-1] == "h":
        return _parse_pflag_bool(eq_part)
    return True


def _valued_flags_for(group: str, verb: str) -> tuple[frozenset[str], frozenset[str]]:
    if group in {"pr", "issue"}:
        longs = set(_PR_ISSUE_LONG_VALUED)
        shorts = {"R", "q", "t", "L", "b", "F", "B", "H", "l", "m", "p", "T", "S", "A"}
        if verb == "review":
            return frozenset(longs), frozenset(shorts)
        if verb == "merge":
            shorts.discard("m")
            return frozenset(longs), frozenset(shorts)
        if verb in {"list", "ls"}:
            shorts.update({"a", "s"})
        elif verb in {"create", "edit"}:
            shorts.update({"a", "r"})
        elif verb in {"close", "reopen"}:
            longs.add("--comment")
            shorts.update({"c", "r"})
        elif verb == "lock":
            shorts.add("r")
        elif verb == "checks":
            shorts.add("i")
        elif verb == "develop":
            shorts.add("n")
        return frozenset(longs), frozenset(shorts)
    if group == "run":
        shorts = {"R", "q", "t", "L", "b", "c", "e", "s", "u", "D", "n", "p", "j", "i"}
        if verb in {"list", "ls"}:
            shorts.add("w")
        return _RUN_LONG_VALUED, frozenset(shorts)
    if group == "release":
        return _RELEASE_LONG_VALUED, frozenset({"R", "q", "t", "L", "n", "F", "D", "O", "p"})
    if group == "workflow":
        return _WORKFLOW_LONG_VALUED, frozenset({"R", "q", "t", "L", "r", "f", "F"})
    if group == "repo" and verb == "view":
        return _REPO_VIEW_LONG_VALUED, _REPO_VIEW_SHORT_VALUED
    if group == "repo":
        return _REPO_FLAG_LONG_VALUED, frozenset({"R", "q", "t", "L", "o"})
    return _SHARED_LONG_VALUED, frozenset({"R", "q", "t", "L"})


def resolve_target_slug(target: str) -> str | None:
    """Resolve a ``repos gh`` target into a canonical ``[HOST/]OWNER/REPO`` slug."""
    candidate = target.strip()
    if not candidate:
        return None
    if _SLUG_RE.fullmatch(candidate) or _HOST_SLUG_RE.fullmatch(candidate):
        return candidate
    if "/" in candidate:
        return None
    entry = repos.find_repo(candidate)
    if entry is None or not entry.remote:
        return None
    return repos.github_slug(entry.remote)


def _scan_leading_flags(
    args: Sequence[str], start: int,
) -> tuple[int | None, bool, bool]:
    """Advance past flags from *start* to the next subcommand token.

    Returns ``(next_positional_index, saw_repo_flag, saw_help_or_version)``.
    """
    saw_repo = False
    saw_help = False
    i = start
    while i < len(args):
        tok = args[i]
        if tok == "--":
            return None, saw_repo, saw_help
        if not tok.startswith("-"):
            return i, saw_repo, saw_help
        if tok in {"-h", "--help", "--version"}:
            saw_help = True
            i += 1
            continue
        if tok.startswith("--help="):
            saw_help = saw_help or _parse_pflag_bool(tok.split("=", 1)[1])
            i += 1
            continue
        if tok in _TOP_VALUED_FLAGS:
            saw_repo = True
            i += 2 if i + 1 < len(args) else 1
            continue
        if tok.startswith("--repo="):
            saw_repo = True
            i += 1
            continue
        short = _split_short_cluster(tok, frozenset({"R"}))
        if short is not None:
            bools, v_short, inline_val = short
            if _short_has_help(tok, bools, v_short):
                saw_help = True
            if v_short == "R":
                saw_repo = True
                i += 2 if (inline_val is None and i + 1 < len(args)) else 1
                continue
        i += 1
    return None, saw_repo, saw_help


def _scan_tail(
    args: Sequence[str],
    start: int,
    long_valued: frozenset[str],
    short_valued: frozenset[str],
) -> tuple[bool, bool, bool, bool]:
    """Scan *args[start:]* before ``--`` for repo flags, help, URLs, or positionals.

    Returns ``(saw_repo_flag, saw_help, saw_url_positional, saw_any_positional)``.
    """
    saw_repo = False
    saw_help = False
    saw_url = False
    saw_positional = False
    i = start
    while i < len(args):
        tok = args[i]
        if tok == "--":
            for post in args[i + 1 :]:
                saw_positional = True
                if _URL_PREFIX_RE.match(post):
                    saw_url = True
            break
        if tok in {"-h", "--help"}:
            saw_help = True
            i += 1
            continue
        if tok.startswith("--help="):
            saw_help = saw_help or _parse_pflag_bool(tok.split("=", 1)[1])
            i += 1
            continue
        if tok in {"-R", "--repo"}:
            saw_repo = True
            i += 2 if i + 1 < len(args) else 1
            continue
        if tok.startswith("--repo="):
            saw_repo = True
            i += 1
            continue
        if tok in long_valued:
            i += 2 if i + 1 < len(args) else 1
            continue
        if tok.startswith("--"):
            i += 1
            continue
        if tok.startswith("-") and tok != "-":
            short = _split_short_cluster(tok, short_valued)
            if short is not None:
                bools, v_short, inline_val = short
                if _short_has_help(tok, bools, v_short):
                    saw_help = True
                if v_short == "R":
                    saw_repo = True
                if v_short is not None and inline_val is None and i + 1 < len(args):
                    i += 2
                else:
                    i += 1
                continue
            i += 1
            continue
        saw_positional = True
        if _URL_PREFIX_RE.match(tok):
            saw_url = True
        i += 1
    return saw_repo, saw_help, saw_url, saw_positional


def default_repo_args(target: str, gh_args: Sequence[str]) -> list[str]:
    """Supply ``-R <owner/repo>`` (or positional repo for ``repo view``) when omitted."""
    args = list(gh_args)
    group_idx, saw_repo, saw_help = _scan_leading_flags(args, 0)
    if group_idx is None or saw_repo or saw_help:
        return args
    group = args[group_idx]
    if group not in _FLAG_SCOPED_GROUPS and group != "repo":
        return args

    verb_idx, verb_repo, verb_help = _scan_leading_flags(args, group_idx + 1)
    if verb_idx is None or verb_repo or verb_help:
        return args
    verb = args[verb_idx]

    mode: str
    insert_idx: int
    if group in _FLAG_SCOPED_GROUPS:
        mode = "flag"
        insert_idx = verb_idx + 1
    elif verb in _REPO_DIRECT_FLAG_SUBCMDS:
        mode = "flag"
        insert_idx = verb_idx + 1
    elif verb in _REPO_NESTED_FLAG_SUBCMDS:
        subverb_idx, sub_repo, sub_help = _scan_leading_flags(args, verb_idx + 1)
        if subverb_idx is None or sub_repo or sub_help:
            return args
        mode = "flag"
        insert_idx = subverb_idx + 1
    elif verb == "view":
        mode = "positional"
        insert_idx = verb_idx + 1
    else:
        return args

    long_valued, short_valued = _valued_flags_for(group, verb)
    tail_repo, tail_help, tail_url, tail_positional = _scan_tail(
        args, insert_idx, long_valued, short_valued,
    )
    if tail_help or tail_repo:
        return args
    if mode == "flag" and group in _URL_SELECTOR_GROUPS and tail_url:
        return args
    if mode == "positional" and tail_positional:
        return args

    slug = resolve_target_slug(target)
    if not slug:
        return args
    injected = ["-R", slug] if mode == "flag" else [slug]
    return [*args[:insert_idx], *injected, *args[insert_idx:]]


def detect_split_json_fields(gh_args: Sequence[str]) -> tuple[str, ...]:
    """Return fields from a likely PowerShell comma-split ``--json`` value, or ``()``."""
    args = list(gh_args)
    group_idx, _, _ = _scan_leading_flags(args, 0)
    group = args[group_idx] if group_idx is not None else ""
    verb_idx, _, _ = (
        _scan_leading_flags(args, group_idx + 1)
        if group_idx is not None
        else (None, False, False)
    )
    verb = args[verb_idx] if verb_idx is not None else ""
    long_valued, short_valued = _valued_flags_for(group, verb)
    other_long = long_valued - {"--json"}

    i = 0
    while i < len(args):
        tok = args[i]
        if tok == "--":
            break
        first: str | None = None
        next_idx = i + 1
        if tok == "--json" and i + 1 < len(args):
            first = args[i + 1]
            next_idx = i + 2
        elif tok.startswith("--json="):
            first = tok.split("=", 1)[1]
            next_idx = i + 1
        elif tok in other_long:
            i += 2 if i + 1 < len(args) else 1
            continue
        elif tok.startswith("-") and not tok.startswith("--") and tok != "-":
            short = _split_short_cluster(tok, short_valued)
            if (
                short is not None
                and short[1] is not None
                and short[2] is None
                and i + 1 < len(args)
            ):
                i += 2
                continue
            i += 1
            continue

        if first is not None and _JSON_FIELD_LIST_RE.fullmatch(first):
            extra: list[str] = []
            j = next_idx
            while j < len(args) and args[j] != "--" and _JSON_FIELD_RE.fullmatch(args[j]):
                extra.append(args[j])
                j += 1
            if extra:
                return (*first.split(","), *extra)
            i = next_idx
            continue
        i += 1
    return ()


def is_split_json_argument_error(stderr_text: str) -> bool:
    """Return True when *stderr_text* matches a ``gh`` extra-argument error."""
    return bool(stderr_text and _GH_ARG_ERROR_RE.search(stderr_text))


def format_split_json_hint(fields: Sequence[str]) -> str:
    """Format the one-line PowerShell quoting hint for a split ``--json`` value."""
    joined = ",".join(fields) if len(fields) >= 2 else "field1,field2"
    return (
        "Hint: PowerShell splits unquoted comma-separated --json values; "
        f"quote them as --json '{joined}'."
    )
