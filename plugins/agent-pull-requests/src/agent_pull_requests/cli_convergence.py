"""Wave 4C CLI convergence for ``agent-pull-requests`` onto ``agent-cli-core``.

Adds ``[DATA]`` streaming commands (``list``, ``checks``, ``status --format jsonl``),
``[PROC]`` ``--dry-run`` plans and SQLite-WAL ``--key`` idempotency, in-tool outbound
``@mention`` sanitization, ``MIGRATION_MAP`` real-time ``[CLI-RELEARN]`` forwarding,
and automatic ``$CE_JOB_ID`` emergent-PR recording behind a single revertible
KillSwitch GUID.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import re
import sqlite3
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from agent_cli_core import (
    DryRunPlan,
    OutputFormat,
    Tier,
    emit_records,
    format_relearn_card,
    record_emergent_artifact,
)
from agent_killswitch import tripped

from .github_contract import parse_repo_slug, validate_repo_slug
from .github_peer import graphql_pr_args

AGENT_PR_CONVERGENCE_GUID = "8d4c62f9-1b73-4e85-9a24-7c0f5e3b6190"

MIGRATION_MAP: dict[str, str] = {
    "pr-list": "list",
    "pr-status": "status",
    "pr-checks": "checks",
    "pr-create": "create",
    "pr-merge": "merge",
    "reply": "comment",
}

DATA_EXAMPLES: tuple[str, ...] = (
    "list --repo <owner/repo> --format jsonl",
    "status --repo <owner/repo> --number <n> --format jsonl",
    "checks --repo <owner/repo> --number <n> --format jsonl",
)

PROC_EXAMPLES: tuple[str, ...] = (
    "create --repo <owner/repo> --head <branch> --title <t> [--dry-run] [--key <k>]",
    "merge --repo <owner/repo> --number <n> [--dry-run] [--key <k>]",
    "comment --repo <owner/repo> --number <n> --expected-head <sha> --operation-id <id>",
)

LIST_QUERY = (
    "query($owner: String!, $name: String!, $limit: Int!, "
    "$states: [PullRequestState!]) { "
    "repository(owner: $owner, name: $name) { "
    "pullRequests(first: $limit, states: $states, "
    "orderBy: {field: UPDATED_AT, direction: DESC}) { "
    "nodes { "
    "number title url state isDraft mergeable reviewDecision "
    "headRefName baseRefName headRefOid updatedAt "
    "author { login } "
    "} } } }"
)

CHECKS_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!) { "
    "repository(owner: $owner, name: $name) { "
    "pullRequest(number: $number) { "
    "headRefOid "
    "commits(last: 1) { nodes { commit { statusCheckRollup { "
    "state "
    "contexts(first: 100) { nodes { "
    "__typename "
    "... on CheckRun { name status conclusion detailsUrl } "
    "... on StatusContext { context state targetUrl } "
    "} } } } } } "
    "} } }"
)

_PROTECTED_SPAN_RE = re.compile(
    r"(<!--[\s\S]*?-->|```+[\s\S]*?```+|~~~+[\s\S]*?~~~+|(`+)(?!`)[^\n]*?(?<!`)\2(?!`))"
)
_BARE_MENTION_RE = re.compile(
    r"(?<![\w`/.-])@([A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:/[A-Za-z0-9_.-]+)?)"
)


def convergence_enabled() -> bool:
    """Return True unless the ``agent-pull-requests`` subsystem or Wave 4C GUID is tripped."""
    return not (tripped("agent-pull-requests") or tripped(AGENT_PR_CONVERGENCE_GUID))


def rewrite_legacy_argv(argv: Sequence[str] | None) -> list[str] | None:
    """Forward deprecated verb aliases in-place and emit a ``[CLI-RELEARN]`` card on stderr."""
    if argv is None:
        raw = list(sys.argv[1:])
        rewritten = _rewrite_tokens(raw)
        if rewritten != raw:
            sys.argv[1:] = rewritten
        return None
    return _rewrite_tokens(list(argv))


def _rewrite_tokens(tokens: list[str]) -> list[str]:
    if not tokens or not convergence_enabled():
        return tokens
    idx = 0
    while idx < len(tokens) and tokens[idx].startswith("-"):
        idx += 1
    if idx >= len(tokens):
        return tokens
    candidate = tokens[idx]
    canonical = MIGRATION_MAP.get(candidate)
    if canonical is None:
        return tokens
    card, _ = format_relearn_card(
        "agent-pull-requests",
        candidate,
        known_verbs=("list", "status", "checks", "create", "merge", "comment", "watch"),
        migration_map={k: (v,) for k, v in MIGRATION_MAP.items()},
        data_examples=DATA_EXAMPLES,
        proc_examples=PROC_EXAMPLES,
    )
    print(card, file=sys.stderr)
    updated = list(tokens)
    updated[idx] = canonical
    return updated


def sanitize_outbound_mentions(text: str) -> str:
    """Wrap bare ``@user`` / ``@org/team`` mentions in inline code outside code/URLs/emails."""
    if not text or "@" not in text or not convergence_enabled():
        return text
    out: list[str] = []
    pos = 0
    for match in _PROTECTED_SPAN_RE.finditer(text):
        start, end = match.span(1)
        if start > pos:
            out.append(_BARE_MENTION_RE.sub(r"`@\1`", text[pos:start]))
        out.append(match.group(1))
        pos = end
    if pos < len(text):
        out.append(_BARE_MENTION_RE.sub(r"`@\1`", text[pos:]))
    return "".join(out)


def select_output_format(
    raw_fmt: str | None, json_flag: bool, *, default: OutputFormat = "table"
) -> OutputFormat:
    if raw_fmt == "json":
        return "json"
    if raw_fmt == "jsonl":
        return "jsonl"
    if raw_fmt == "table":
        return "table"
    return "json" if json_flag else default


def graphql_list_args(repo: str, *, state: str, limit: int) -> list[str]:
    owner, name = parse_repo_slug(repo)
    if limit < 1 or limit > 100:
        raise ValueError("--limit must be between 1 and 100")
    normalized = state.strip().lower()
    state_map: dict[str, tuple[str, ...]] = {
        "open": ("OPEN",),
        "closed": ("CLOSED", "MERGED"),
        "merged": ("MERGED",),
        "all": ("OPEN", "CLOSED", "MERGED"),
    }
    if normalized not in state_map:
        raise ValueError(f"unsupported --state {state!r}; expected open, closed, merged, or all")
    gh_args = [
        "api",
        "graphql",
        "-F",
        f"owner={owner}",
        "-F",
        f"name={name}",
        "-F",
        f"limit={limit}",
        "-f",
        f"query={LIST_QUERY}",
    ]
    for item in state_map[normalized]:
        gh_args.extend(["-f", f"states[]={item}"])
    return gh_args


def list_rows_from_payload(repo: str, payload: Mapping[str, Any]) -> list[dict[str, object]]:
    data = payload.get("data")
    repository = data.get("repository") if isinstance(data, Mapping) else None
    prs = repository.get("pullRequests") if isinstance(repository, Mapping) else None
    nodes = prs.get("nodes") if isinstance(prs, Mapping) else None
    if not isinstance(nodes, list):
        raise RuntimeError(f"GitHub did not return pull requests for {repo}")
    rows: list[dict[str, object]] = []
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        author_obj = node.get("author")
        author_login = (
            str(author_obj.get("login") or "") if isinstance(author_obj, Mapping) else ""
        )
        rows.append(
            {
                "repo": repo,
                "number": int(node.get("number") or 0),
                "title": str(node.get("title") or ""),
                "state": str(node.get("state") or "").lower(),
                "draft": bool(node.get("isDraft", False)),
                "mergeable": str(node.get("mergeable") or ""),
                "review_decision": str(node.get("reviewDecision") or ""),
                "head_branch": str(node.get("headRefName") or ""),
                "base_branch": str(node.get("baseRefName") or ""),
                "head_sha": str(node.get("headRefOid") or ""),
                "url": str(node.get("url") or ""),
                "author": author_login,
                "updated_at": str(node.get("updatedAt") or ""),
            }
        )
    return rows


def checks_rows_from_payload(
    repo: str, number: int, payload: Mapping[str, Any]
) -> list[dict[str, object]]:
    data = payload.get("data")
    repository = data.get("repository") if isinstance(data, Mapping) else None
    pr = repository.get("pullRequest") if isinstance(repository, Mapping) else None
    if not isinstance(pr, Mapping):
        raise RuntimeError(f"GitHub did not return pull request #{number} for {repo}")
    head_sha = str(pr.get("headRefOid") or "")
    commits = pr.get("commits")
    commit_nodes = commits.get("nodes") if isinstance(commits, Mapping) else None
    rollup: Mapping[str, Any] | None = None
    if isinstance(commit_nodes, list) and commit_nodes and isinstance(commit_nodes[0], Mapping):
        commit_obj = commit_nodes[0].get("commit")
        if isinstance(commit_obj, Mapping):
            cand = commit_obj.get("statusCheckRollup")
            if isinstance(cand, Mapping):
                rollup = cand
    rollup_state = str(rollup.get("state") or "").lower() if rollup is not None else ""
    ctx_container = rollup.get("contexts") if rollup is not None else None
    ctx_nodes = ctx_container.get("nodes") if isinstance(ctx_container, Mapping) else []
    rows: list[dict[str, object]] = []
    if not isinstance(ctx_nodes, list):
        return rows
    for ctx in ctx_nodes:
        if not isinstance(ctx, Mapping):
            continue
        typename = str(ctx.get("__typename") or "")
        if typename == "StatusContext":
            raw_state = str(ctx.get("state") or "")
            rows.append(
                {
                    "repo": repo,
                    "number": number,
                    "head_sha": head_sha,
                    "rollup_state": rollup_state,
                    "name": str(ctx.get("context") or ""),
                    "kind": "status",
                    "status": "COMPLETED" if raw_state.upper() != "PENDING" else "PENDING",
                    "conclusion": raw_state.upper(),
                    "details_url": str(ctx.get("targetUrl") or ""),
                }
            )
        else:
            rows.append(
                {
                    "repo": repo,
                    "number": number,
                    "head_sha": head_sha,
                    "rollup_state": rollup_state,
                    "name": str(ctx.get("name") or ""),
                    "kind": "check_run",
                    "status": str(ctx.get("status") or ""),
                    "conclusion": str(ctx.get("conclusion") or ""),
                    "details_url": str(ctx.get("detailsUrl") or ""),
                }
            )
    return rows


def emit_status_formatted(
    status: dict[str, Any],
    *,
    raw_fmt: str | None,
    json_flag: bool,
    render_fn: Callable[[dict[str, Any]], str],
) -> None:
    if raw_fmt == "jsonl":
        emit_records([status], fmt="jsonl")
        return
    if json_flag or raw_fmt == "json":
        print(json.dumps(status, indent=2, sort_keys=True))
        return
    print(render_fn(status))


def build_mutation_dry_run(args: argparse.Namespace) -> DryRunPlan:
    cmd = str(getattr(args, "command", "") or "")
    repo = str(getattr(args, "repo", "") or "")
    num = getattr(args, "number", None)
    target = f"{repo}#{num}" if isinstance(num, int) and num > 0 else repo
    tier = (
        Tier.DESTRUCTIVE
        if cmd == "close"
        else (Tier.SAFE if cmd in {"ready", "nudge"} else Tier.MUTATE)
    )
    step: dict[str, object] = {"step": f"pr-{cmd}", "repo": repo}
    if isinstance(num, int) and num > 0:
        step["number"] = num
    if cmd == "create":
        step["head"] = str(getattr(args, "head", "") or "")
        step["base"] = getattr(args, "base", None)
        step["title"] = sanitize_outbound_mentions(str(getattr(args, "title", "") or ""))
        step["draft"] = bool(getattr(args, "draft", False))
    elif cmd == "merge":
        step["method"] = str(getattr(args, "method", "squash") or "squash")
        step["consent"] = bool(getattr(args, "consent", False))
    key = getattr(args, "key", None)
    if isinstance(key, str) and key.strip():
        step["idempotency_key"] = key.strip()
    return DryRunPlan(
        action=f"agent-pull-requests {cmd}",
        tier=tier,
        target=target,
        steps=(step,),
    )


def record_created_pr_artifact(repo: str, number: int, url: str) -> None:
    if not convergence_enabled() or number <= 0 or not repo:
        return
    record_emergent_artifact("pr", f"{repo}#{number}", metadata={"url": url})


class IdempotencyLedger:
    """Scoped SQLite-WAL idempotency store for ``agent-pull-requests --key`` mutations."""

    def __init__(self, db_path: Path | None = None) -> None:
        if db_path is None:
            from .watch_daemon import state_dir

            db_path = state_dir() / "idempotency.sqlite3"
        self._db_path = db_path

    def _connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self._db_path), timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS mutation_receipts ("
            "scope TEXT NOT NULL, "
            "idem_key TEXT NOT NULL, "
            "payload_sha256 TEXT NOT NULL, "
            "response_json TEXT NOT NULL, "
            "recorded_at REAL NOT NULL, "
            "PRIMARY KEY (scope, idem_key))"
        )
        return conn

    @staticmethod
    def fingerprint(payload: Mapping[str, object]) -> str:
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def lookup(
        self, scope: str, idem_key: str, payload_sha256: str
    ) -> dict[str, Any] | None:
        clean_key = idem_key.strip()
        if not clean_key:
            return None
        with contextlib.closing(self._connect()) as conn, conn:
            row = conn.execute(
                "SELECT payload_sha256, response_json FROM mutation_receipts "
                "WHERE scope = ? AND idem_key = ?",
                (scope, clean_key),
            ).fetchone()
        if row is None:
            return None
        stored_hash, raw_json = str(row[0]), str(row[1])
        if stored_hash != payload_sha256:
            raise ValueError(
                f"idempotency --key {clean_key!r} was already used for {scope} "
                "with different parameters"
            )
        parsed = json.loads(raw_json)
        if not isinstance(parsed, dict):
            return None
        replay = dict(parsed)
        replay["replayed"] = True
        if "created" in replay or scope.startswith("create:"):
            replay["created"] = False
        return replay

    def store(
        self,
        scope: str,
        idem_key: str,
        payload_sha256: str,
        response: Mapping[str, Any],
    ) -> None:
        clean_key = idem_key.strip()
        if not clean_key:
            return
        serialized = json.dumps(dict(response), sort_keys=True)
        with contextlib.closing(self._connect()) as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO mutation_receipts "
                "(scope, idem_key, payload_sha256, response_json, recorded_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (scope, clean_key, payload_sha256, serialized, time.time()),
            )


def _emit_error(
    message: str, *, repo: str, json_mode: bool, number: int | None = None
) -> None:
    if json_mode:
        payload: dict[str, object] = {"error": message, "repo": repo}
        if number is not None:
            payload["number"] = number
        print(json.dumps(payload))
    else:
        print(f"agent-pull-requests: {message}", file=sys.stderr)


def run_list(
    args: argparse.Namespace,
    *,
    gh_runner: Callable[[str, list[str]], dict[str, Any]],
) -> int:
    fmt = select_output_format(getattr(args, "out_format", None), bool(args.json))
    want_json = fmt in {"json", "jsonl"}
    try:
        gh_args = graphql_list_args(args.repo, state=args.state, limit=args.limit)
        payload = gh_runner(args.repo, gh_args)
        rows = list_rows_from_payload(args.repo, payload)
    except (RuntimeError, ValueError, OSError) as exc:
        _emit_error(str(exc), repo=args.repo, json_mode=want_json)
        return 1
    emit_records(
        rows,
        fmt=fmt,
        columns=("number", "state", "head_branch", "review_decision", "title"),
    )
    return 0


def run_checks(
    args: argparse.Namespace,
    *,
    gh_runner: Callable[[str, list[str]], dict[str, Any]],
) -> int:
    fmt = select_output_format(getattr(args, "out_format", None), bool(args.json))
    want_json = fmt in {"json", "jsonl"}
    if type(args.number) is not int or args.number < 1:
        _emit_error("--number must be positive", repo=args.repo, json_mode=want_json)
        return 2
    try:
        payload = gh_runner(args.repo, graphql_pr_args(args.repo, args.number, CHECKS_QUERY))
        rows = checks_rows_from_payload(args.repo, args.number, payload)
    except (RuntimeError, ValueError, OSError) as exc:
        _emit_error(str(exc), repo=args.repo, json_mode=want_json, number=args.number)
        return 1
    emit_records(
        rows,
        fmt=fmt,
        columns=("name", "kind", "status", "conclusion", "rollup_state"),
    )
    return 0


def run_converged_create(
    args: argparse.Namespace,
    *,
    native_runner: Callable[[argparse.Namespace], int],
    validate_claimant_dir: Callable[[str], Path],
    resolve_claimant: Callable[..., str | None],
    claimant_refusal: str,
    github_create: Callable[[str, str, str | None, str, str, bool], dict[str, Any]],
    journal_claim: Callable[..., str | None],
) -> int:
    allow_mentions = bool(getattr(args, "allow_mentions", False))
    eff_title = (
        args.title if allow_mentions else sanitize_outbound_mentions(str(args.title or ""))
    )
    eff_body = (
        args.body if allow_mentions else sanitize_outbound_mentions(str(args.body or ""))
    )
    if args.worktrees_command is not None:
        if getattr(args, "dry_run", False) and convergence_enabled():
            try:
                from .native_author import claimant_run_kwargs

                if not str(args.head or "").strip():
                    raise ValueError("native create requires a nonempty pushed head branch")
                if args.base is not None:
                    raise ValueError(
                        "native create uses the target's configured base; "
                        "--base is not supported"
                    )
                claimant_run_kwargs(args)
            except ValueError as exc:
                _emit_error(str(exc), repo=args.repo, json_mode=bool(args.json))
                return 2
            plan = build_mutation_dry_run(args)
            print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
            return 0
        forwarded = argparse.Namespace(**vars(args))
        forwarded.title = eff_title
        forwarded.body = eff_body
        return native_runner(forwarded)

    if (
        any(
            getattr(args, field, None)
            for field in ("source_workspace", "expected_head", "body_file")
        )
        or getattr(args, "config", None) is not None
    ):
        message = (
            "Delegated creation requires an explicit --worktrees-command; "
            "no GitHub fallback was attempted."
        )
        _emit_error(message, repo=args.repo, json_mode=bool(args.json))
        return 2

    raw_claimant_dir = getattr(args, "claimant_dir", None)
    claimant_dir: Path | None = None
    if raw_claimant_dir is not None:
        try:
            claimant_dir = validate_claimant_dir(raw_claimant_dir)
        except ValueError as exc:
            _emit_error(str(exc), repo=args.repo, json_mode=bool(args.json))
            return 2

    worktree_id = (
        resolve_claimant(claimant_dir=claimant_dir)
        if claimant_dir is not None
        else resolve_claimant()
    )
    if not worktree_id:
        if args.json:
            print(json.dumps({"error": claimant_refusal, "repo": args.repo}))
        else:
            print(claimant_refusal, file=sys.stderr)
        return 2

    raw_key = str(getattr(args, "key", "") or "").strip()
    scope = f"create:github:{args.repo.casefold()}"
    fp = IdempotencyLedger.fingerprint(
        {
            "repo": args.repo,
            "head": args.head,
            "base": args.base,
            "title": eff_title,
            "body": eff_body,
            "draft": bool(args.draft),
            "worktree_id": worktree_id,
        }
    )
    ledger = IdempotencyLedger() if (raw_key and convergence_enabled()) else None
    if ledger is not None:
        try:
            cached = ledger.lookup(scope, raw_key, fp)
        except ValueError as exc:
            _emit_error(str(exc), repo=args.repo, json_mode=bool(args.json))
            return 2
    else:
        cached = None

    if getattr(args, "dry_run", False) and convergence_enabled():
        plan = build_mutation_dry_run(args)
        print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
        return 0

    if cached is not None:
        if args.json:
            print(json.dumps(cached, indent=2, sort_keys=True))
        else:
            print(f"replayed: {cached.get('url', '')}")
        return 0

    try:
        result = github_create(
            args.repo, args.head, args.base, eff_title, eff_body, bool(args.draft)
        )
    except RuntimeError as exc:
        _emit_error(str(exc), repo=args.repo, json_mode=bool(args.json))
        return 1

    claim_note = f"PR #{result['number']} ({result['repo']})"
    claim_error = (
        journal_claim(worktree_id, result["url"], note=claim_note, claimant_dir=claimant_dir)
        if claimant_dir is not None
        else journal_claim(worktree_id, result["url"], note=claim_note)
    )
    result["claimed_by"] = worktree_id if claim_error is None else None
    if claim_error:
        result["claim_warning"] = (
            f"PR opened, but claiming it onto worktree {worktree_id!r} failed: "
            f"{claim_error}. Run `agent-worktrees claims add pr {result['url']} "
            f"--worktree {worktree_id}` manually."
        )
    record_created_pr_artifact(str(result["repo"]), int(result["number"]), str(result["url"]))
    if ledger is not None:
        ledger.store(scope, raw_key, fp, {**result, "created": True})
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"created:  {result['url']}")
        print(f"repo:     {result['repo']}")
        print(f"number:   #{result['number']}")
        print(f"head/base: {result['head']} -> {result['base'] or '(default)'}")
        if result.get("claimed_by"):
            print(f"claimed:  {result['claimed_by']}")
        elif result.get("claim_warning"):
            print(f"agent-pull-requests: {result['claim_warning']}", file=sys.stderr)
    return 0


def run_converged_merge(
    args: argparse.Namespace,
    *,
    native_runner: Callable[[argparse.Namespace], int],
    github_merge: Callable[[str, int, str, bool, bool], dict[str, Any]],
) -> int:
    if args.worktrees_command is not None:
        return native_runner(args)
    native_only: list[str] = []
    if getattr(args, "claimant_dir", None) is not None:
        native_only.append("--claimant-dir")
    if getattr(args, "consent", False):
        native_only.append("--consent")
    if getattr(args, "dry_run", False):
        native_only.append("--dry-run")
    if native_only:
        flags = ", ".join(native_only)
        message = (
            f"{flags} on merge requires --worktrees-command; "
            "legacy GitHub merge does not support native claimant, consent, or dry-run modes"
        )
        _emit_error(message, repo=args.repo, json_mode=bool(args.json), number=args.number)
        return 2
    if type(args.number) is not int or args.number < 1:
        _emit_error(
            "--number must be positive",
            repo=args.repo,
            json_mode=bool(args.json),
            number=args.number,
        )
        return 2

    raw_key = str(getattr(args, "key", "") or "").strip()
    scope = f"merge:github:{args.repo.casefold()}:{args.number}"
    fp = IdempotencyLedger.fingerprint(
        {
            "repo": args.repo,
            "number": args.number,
            "method": args.method,
            "auto": bool(args.auto),
            "delete_branch": bool(args.delete_branch),
        }
    )
    ledger = IdempotencyLedger() if (raw_key and convergence_enabled()) else None
    if ledger is not None:
        try:
            cached = ledger.lookup(scope, raw_key, fp)
        except ValueError as exc:
            _emit_error(str(exc), repo=args.repo, json_mode=bool(args.json), number=args.number)
            return 2
        if cached is not None:
            if args.json:
                print(json.dumps(cached, indent=2, sort_keys=True))
            else:
                print(cached.get("message", "replayed"))
            return 0

    try:
        result = github_merge(
            args.repo, args.number, args.method, bool(args.auto), bool(args.delete_branch)
        )
    except RuntimeError as exc:
        _emit_error(str(exc), repo=args.repo, json_mode=bool(args.json), number=args.number)
        return 1
    if ledger is not None:
        ledger.store(scope, raw_key, fp, result)
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(result["message"])
    return 0


def register_parsers(
    subparsers: Any,
    *,
    status_parser: argparse.ArgumentParser,
    create_parser: argparse.ArgumentParser,
    merge_parser: argparse.ArgumentParser,
    list_handler: Callable[[argparse.Namespace], int],
    checks_handler: Callable[[argparse.Namespace], int],
) -> None:
    status_parser.add_argument(
        "--format",
        dest="out_format",
        choices=("table", "json", "jsonl"),
        default=None,
        help="output format (table, json, or single-line NDJSON jsonl)",
    )
    create_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="emit a structured DryRunPlan without opening a pull request",
    )
    create_parser.add_argument(
        "--key",
        default=None,
        help="idempotency key preventing duplicate pull-request creation on retry",
    )
    create_parser.add_argument(
        "--allow-mentions",
        action="store_true",
        help="preserve bare @mentions in title/body without inline-code neutralization",
    )
    merge_parser.add_argument(
        "--key",
        default=None,
        help="idempotency key preventing duplicate GitHub merge invocations on retry",
    )

    pr_list = subparsers.add_parser(
        "list",
        help="list pull requests on owner/repo as table, JSON, or composable NDJSON",
    )
    pr_list.add_argument("--repo", required=True, type=validate_repo_slug, help="owner/name")
    pr_list.add_argument(
        "--state",
        default="open",
        choices=("open", "closed", "merged", "all"),
        help="pull-request state filter (default: open)",
    )
    pr_list.add_argument(
        "--limit",
        type=int,
        default=30,
        help="maximum pull requests to return (1..100, default: 30)",
    )
    pr_list.add_argument(
        "--format",
        dest="out_format",
        choices=("table", "json", "jsonl"),
        default=None,
        help="output format (table, json, or jsonl)",
    )
    pr_list.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    pr_list.set_defaults(handler=list_handler)

    pr_checks = subparsers.add_parser(
        "checks",
        help="list commit status and check-run rollups on a pull request",
    )
    pr_checks.add_argument("--repo", required=True, type=validate_repo_slug, help="owner/name")
    pr_checks.add_argument("--number", required=True, type=int, help="pull request number")
    pr_checks.add_argument(
        "--format",
        dest="out_format",
        choices=("table", "json", "jsonl"),
        default=None,
        help="output format (table, json, or jsonl)",
    )
    pr_checks.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    pr_checks.set_defaults(handler=checks_handler)
