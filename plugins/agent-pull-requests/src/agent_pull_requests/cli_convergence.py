"""Wave 4C CLI convergence for ``agent-pull-requests`` onto ``agent-cli-core``.

Adds ``[DATA]`` streaming commands (``list``, ``checks``, ``status --format jsonl``),
``[PROC]`` ``--dry-run`` plans and SQLite-WAL ``--key`` idempotency, in-tool outbound
``@mention`` sanitization, ``MIGRATION_MAP`` real-time ``[CLI-RELEARN]`` forwarding,
and automatic ``$CE_JOB_ID`` emergent-PR recording behind a single revertible
KillSwitch GUID.
"""

from __future__ import annotations

import argparse
import json
import sys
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

from .cli_idempotency import IdempotencyLedger, ReconcileResult
from .cli_mentions import (
    prepare_sanitized_namespace as prepare_sanitized_namespace,
)
from .cli_mentions import (
    sanitize_outbound_mentions as sanitize_outbound_mentions,
)
from .cli_reconcile import (
    capture_github_create_attempt_meta,
    reconcile_github_create,
    reconcile_github_merge,
)
from .github_contract import parse_repo_slug, validate_repo_slug
from .github_peer import graphql_pr_args

AGENT_PR_CONVERGENCE_GUID = "8d4c62f9-1b73-4e85-9a24-7c0f5e3b6190"

MIGRATION_MAP: dict[str, str] = {
    "pr-list": "list",
    "pr-status": "status",
    "pr-checks": "checks",
    "pr-create": "create",
    "create-pr": "create",
    "pr-merge": "merge",
    "pr-watch": "wait",
    "pr-complete": "complete",
    "pr-ready": "ready",
    "pr-nudge": "nudge",
    "pr-abandon": "abandon",
    "pr-diff": "diff",
    "pr-comment": "comment",
    "pr-review": "review",
    "pr-update": "update",
    "pr-push": "push",
    "pr-research": "research",
    "set-pr": "set",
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
    "query($owner: String!, $name: String!, $number: Int!, $cursor: String) { "
    "repository(owner: $owner, name: $name) { "
    "pullRequest(number: $number) { "
    "headRefOid "
    "commits(last: 1) { nodes { commit { statusCheckRollup { "
    "state "
    "contexts(first: 100, after: $cursor) { "
    "pageInfo { hasNextPage endCursor } "
    "nodes { "
    "__typename "
    "... on CheckRun { name status conclusion detailsUrl } "
    "... on StatusContext { context state targetUrl } "
    "} } } } } } "
    "} } }"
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


def _translate_legacy_pr_watch(rest: list[str]) -> tuple[str, list[str]]:
    """Translate ``pr-watch <wait|cursor|diff|threads|status> [<repo>] [<number>] [flags]``."""
    subverbs = {"wait": "wait", "cursor": "cursor", "diff": "diff", "threads": "threads", "status": "status"}
    if not rest:
        return "wait", []
    target_verb = subverbs.get(rest[0])
    tail = rest[1:] if target_verb is not None else list(rest)
    verb = target_verb or "wait"
    translated: list[str] = []
    positionals: list[str] = []
    i = 0
    flags_with_values = {
        "--until", "--since", "--interval", "--timeout", "--repo", "--number",
        "--claimant-dir", "--worktrees-command", "--master-config", "--host", "--token",
    }
    while i < len(tail):
        tok = tail[i]
        if tok.startswith("-"):
            translated.append(tok)
            if tok in flags_with_values and i + 1 < len(tail):
                translated.append(tail[i + 1])
                i += 2
                continue
        elif len(positionals) < 2:
            positionals.append(tok)
        else:
            translated.append(tok)
        i += 1
    if len(positionals) == 2:
        translated = ["--repo", positionals[0], "--number", positionals[1], *translated]
    elif len(positionals) == 1:
        if positionals[0].isdigit():
            translated = ["--number", positionals[0], *translated]
        else:
            translated = ["--repo", positionals[0], *translated]
    return verb, translated


def _translate_single_positional(
    rest: list[str], *, target_flag: str, skip_if_present: set[str], flags_with_values: set[str],
) -> list[str]:
    """Promote one legacy positional operand into ``target_flag`` when absent."""
    if any(tok in skip_if_present or any(tok.startswith(f + "=") for f in skip_if_present) for tok in rest):
        return list(rest)
    translated: list[str] = []
    promoted = False
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok.startswith("-"):
            translated.append(tok)
            if tok in flags_with_values and i + 1 < len(rest):
                translated.append(rest[i + 1])
                i += 2
                continue
        elif not promoted:
            translated.extend([target_flag, tok])
            promoted = True
        else:
            translated.append(tok)
        i += 1
    return translated


def _rewrite_tokens(tokens: list[str]) -> list[str]:
    if not tokens or not convergence_enabled():
        return tokens
    idx = 0
    while idx < len(tokens) and tokens[idx].startswith("-"):
        if tokens[idx] in ("-p", "--project"):
            idx += 2
            continue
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
    if candidate == "pr-watch":
        verb, translated = _translate_legacy_pr_watch(tokens[idx + 1 :])
        return [*tokens[:idx], verb, *translated]
    if candidate == "pr-comment":
        translated = _translate_single_positional(
            tokens[idx + 1 :],
            target_flag="--body",
            skip_if_present={"--body", "--body-file"},
            flags_with_values={"--repo", "--number", "--expected-head", "--operation-id", "--claimant-dir", "--worktrees-command", "--config"},
        )
        return [*tokens[:idx], canonical, *translated]
    if candidate == "pr-research":
        translated = _translate_single_positional(
            tokens[idx + 1 :],
            target_flag="--repo",
            skip_if_present={"--repo"},
            flags_with_values={"--default-branch", "--claimant-dir", "--worktrees-command"},
        )
        return [*tokens[:idx], canonical, *translated]
    updated = list(tokens)
    updated[idx] = canonical
    return updated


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


def graphql_checks_args(repo: str, number: int, *, cursor: str | None = None) -> list[str]:
    gh_args = graphql_pr_args(repo, number, CHECKS_QUERY)
    if cursor:
        gh_args.extend(["-F", f"cursor={cursor}"])
    return gh_args


def checks_page_from_payload(
    repo: str, number: int, payload: Mapping[str, Any]
) -> tuple[list[dict[str, object]], bool, str | None]:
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
    page_info = ctx_container.get("pageInfo") if isinstance(ctx_container, Mapping) else None
    has_next = bool(page_info.get("hasNextPage")) if isinstance(page_info, Mapping) else False
    end_cursor = (
        str(page_info.get("endCursor") or "") or None
        if isinstance(page_info, Mapping)
        else None
    )
    ctx_nodes = ctx_container.get("nodes") if isinstance(ctx_container, Mapping) else []
    rows: list[dict[str, object]] = []
    if not isinstance(ctx_nodes, list):
        return rows, False, None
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
    return rows, has_next, end_cursor


def checks_rows_from_payload(
    repo: str, number: int, payload: Mapping[str, Any]
) -> list[dict[str, object]]:
    rows, _, _ = checks_page_from_payload(repo, number, payload)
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


def build_mutation_dry_run(
    args: argparse.Namespace,
    *,
    extra_step_fields: Mapping[str, object] | None = None,
) -> DryRunPlan:
    cmd = str(getattr(args, "command", "") or "")
    repo = str(getattr(args, "repo", "") or "")
    num = getattr(args, "number", None)
    allow_mentions = bool(getattr(args, "allow_mentions", False))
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
        raw_title = str(getattr(args, "title", "") or "")
        step["head"] = str(getattr(args, "head", "") or "")
        step["base"] = getattr(args, "base", None)
        step["title"] = (
            raw_title if allow_mentions else sanitize_outbound_mentions(raw_title)
        )
        step["draft"] = bool(getattr(args, "draft", False))
    elif cmd == "push":
        step["head"] = str(getattr(args, "head", "") or "")
        step["expected_head"] = str(getattr(args, "expected_head", "") or "")
    elif cmd == "merge":
        step["method"] = str(getattr(args, "method", "squash") or "squash")
        step["consent"] = bool(getattr(args, "consent", False))
    key = getattr(args, "key", None)
    if isinstance(key, str) and key.strip():
        step["idempotency_key"] = key.strip()
    if extra_step_fields:
        step.update(extra_step_fields)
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
    rows: list[dict[str, object]] = []
    cursor: str | None = None
    try:
        for _page in range(50):
            payload = gh_runner(
                args.repo, graphql_checks_args(args.repo, args.number, cursor=cursor)
            )
            page_rows, has_next, next_cursor = checks_page_from_payload(
                args.repo, args.number, payload
            )
            rows.extend(page_rows)
            if not has_next:
                break
            if not next_cursor or next_cursor == cursor:
                raise RuntimeError("GitHub statusCheckRollup pagination stalled without cursor")
            cursor = next_cursor
        else:
            raise RuntimeError("GitHub statusCheckRollup exceeded 5000 check contexts")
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
    is_dry = bool(getattr(args, "dry_run", False))
    raw_key = str(getattr(args, "key", "") or "").strip()
    if is_dry and not convergence_enabled():
        _emit_error(
            "--dry-run on create is disabled by killswitch; refusing to execute a real mutation",
            repo=args.repo,
            json_mode=bool(args.json),
        )
        return 2
    if raw_key and not convergence_enabled():
        _emit_error(
            "--key on create is disabled by killswitch; refusing unkeyed execution",
            repo=args.repo,
            json_mode=bool(args.json),
        )
        return 2

    if args.worktrees_command is not None:
        if is_dry:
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
        try:
            forwarded, cleanup = prepare_sanitized_namespace(args)
        except OSError as exc:
            _emit_error(str(exc), repo=args.repo, json_mode=bool(args.json))
            return 1
        try:
            return native_runner(forwarded)
        finally:
            for tmp in cleanup:
                tmp.unlink(missing_ok=True)

    allow_mentions = bool(getattr(args, "allow_mentions", False))
    eff_title = (
        args.title if allow_mentions else sanitize_outbound_mentions(str(args.title or ""))
    )
    eff_body = (
        args.body if allow_mentions else sanitize_outbound_mentions(str(args.body or ""))
    )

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
    ledger = IdempotencyLedger() if raw_key else None
    if is_dry:
        if ledger is not None:
            try:
                ledger.lookup(scope, raw_key, fp)
            except ValueError as exc:
                _emit_error(str(exc), repo=args.repo, json_mode=bool(args.json))
                return 2
        plan = build_mutation_dry_run(args)
        print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
        return 0

    token = ""
    if ledger is not None:
        def _reconcile_gh_create() -> ReconcileResult:
            return reconcile_github_create(
                args.repo,
                args.head,
                args.base,
                worktree_id=worktree_id,
                claimant_dir=claimant_dir,
                journal_claim=journal_claim,
                raw_key=raw_key,
                attempt_meta=ledger.get_attempt_meta(scope, raw_key),
            )

        try:
            token, cached = ledger.acquire_or_wait(
                scope, raw_key, fp, reconcile_fn=_reconcile_gh_create
            )
        except (ValueError, RuntimeError) as exc:
            _emit_error(str(exc), repo=args.repo, json_mode=bool(args.json))
            return 2
        if cached is not None:
            if args.json:
                print(json.dumps(cached, indent=2, sort_keys=True))
            else:
                print(f"replayed: {cached.get('url', '')}")
            return 0

    try:
        if ledger is not None:
            attempt_meta = capture_github_create_attempt_meta(
                args.repo,
                args.head,
                args.base,
                eff_title,
                eff_body,
                bool(args.draft),
            )
            ledger.mark_dispatched(
                scope, raw_key, token, attempt_meta=attempt_meta
            )
        result = github_create(
            args.repo, args.head, args.base, eff_title, eff_body, bool(args.draft)
        )
    except Exception as exc:
        if ledger is not None:
            ledger.mark_uncertain(scope, raw_key, token, str(exc))
        if isinstance(exc, RuntimeError):
            _emit_error(str(exc), repo=args.repo, json_mode=bool(args.json))
            return 1
        raise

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
        ledger.complete(scope, raw_key, token, {**result, "created": True})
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
    if raw_key and not convergence_enabled():
        _emit_error(
            "--key on merge is disabled by killswitch; refusing unkeyed execution",
            repo=args.repo,
            json_mode=bool(args.json),
            number=args.number,
        )
        return 2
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
    ledger = IdempotencyLedger() if raw_key else None
    token = ""
    if ledger is not None:
        def _reconcile_gh_merge() -> ReconcileResult:
            return reconcile_github_merge(
                args.repo, args.number, args.method, bool(args.auto), raw_key=raw_key
            )

        try:
            token, cached = ledger.acquire_or_wait(
                scope, raw_key, fp, reconcile_fn=_reconcile_gh_merge
            )
        except (ValueError, RuntimeError) as exc:
            _emit_error(str(exc), repo=args.repo, json_mode=bool(args.json), number=args.number)
            return 2
        if cached is not None:
            if args.json:
                print(json.dumps(cached, indent=2, sort_keys=True))
            else:
                print(cached.get("message", "replayed"))
            return 0

    try:
        if ledger is not None:
            ledger.mark_dispatched(scope, raw_key, token)
        result = github_merge(
            args.repo, args.number, args.method, bool(args.auto), bool(args.delete_branch)
        )
    except Exception as exc:
        if ledger is not None:
            ledger.mark_uncertain(scope, raw_key, token, str(exc))
        if isinstance(exc, RuntimeError):
            _emit_error(str(exc), repo=args.repo, json_mode=bool(args.json), number=args.number)
            return 1
        raise
    if ledger is not None:
        ledger.complete(scope, raw_key, token, result)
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
    pr_list.add_argument("--repo", default=None, type=validate_repo_slug, help="owner/name (default: active repo)")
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
    pr_list.add_argument("--claimant-dir", default=None, help="absolute path to tracked claimant worktree")
    from .worktree_author_parsers import add_binding_arguments

    add_binding_arguments(pr_list)
    pr_list.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    pr_list.set_defaults(handler=list_handler)

    pr_checks = subparsers.add_parser(
        "checks",
        help="list commit status and check-run rollups on a pull request",
    )
    pr_checks.add_argument("--repo", default=None, type=validate_repo_slug, help="owner/name (default: active worktree PR)")
    add_binding_arguments(pr_checks)
    pr_checks.add_argument("--number", default=None, type=int, help="pull request number (default: active worktree PR)")
    pr_checks.add_argument("--claimant-dir", default=None, help="absolute path to tracked claimant worktree")
    pr_checks.add_argument("--worktrees-command", default=None, help="attributable Worktrees command")
    pr_checks.add_argument(
        "--format",
        dest="out_format",
        choices=("table", "json", "jsonl"),
        default=None,
        help="output format (table, json, or jsonl)",
    )
    pr_checks.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    pr_checks.set_defaults(handler=checks_handler)
