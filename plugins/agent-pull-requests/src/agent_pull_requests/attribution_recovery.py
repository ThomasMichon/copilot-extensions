"""Append missing plaintext source attribution with a provider revision fence."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from .attribution_checker_sandbox import check_isolated, reclaim_checker
from .attribution_checker_executable import qualified_git, worktrees_read_env
from .attribution_recovery_ci import checker_code
from .attribution_recovery_proof import (
    FIELD, RecoveryRefusal, mapping, prove, require_missing_source, sha, source_record, target_url, url_key,
)
from .attribution_recovery_status import EditSubject, observe_edit_status
from .attribution_recovery_ledger import opening_from_ledger
from .create_attribution import source_comments
from .github_contract import validate_repo_slug
from .native_command import run_observation_command
from .pr_state_cache_ops import invalidate_pr_state_cache
from .protocol_base import ProtocolError, ResolvedToken, reject_disallowed_mention
from .protocol_gitea import GiteaProtocolDriver
from .repo_config import ResolvedRepoConfig, _find_git_root
from .scoped_config_git import bind_config_git
from .standalone_cli import resolve_pr_target
from .standalone_subscriptions import WatchRequest, resolve_state_root
from .worktree_author import resolve_worktrees_prefix

_RECEIPT_SCHEMA = "agent-pull-requests.attribution-recovery.v1"
_MARKER = re.compile(
    rf"<!-- agent-worktrees:source worktree=({FIELD.pattern}) machine={FIELD.pattern}"
    r" head=([0-9a-f]{40}) -->"
)
_ACTIONS_PRIVATE_USER_FIELDS: dict[str, object] = {
    "email": "", "login_name": "", "source_id": 0, "last_login": "0001-01-01T00:00:00Z",
    "language": "", "is_admin": False, "active": False, "prohibit_login": False,
}


def _read(
    driver: GiteaProtocolDriver, path: str, config: ResolvedRepoConfig, token: ResolvedToken,
) -> dict[str, Any]:
    try:
        status, data = driver._request("GET", path, config=config, token=token)
    except (OSError, RuntimeError, ValueError):
        raise RecoveryRefusal("Gitea did not provide the required recovery metadata") from None
    if status != 200 or not isinstance(data, dict):
        raise RecoveryRefusal(f"Gitea did not provide the required recovery metadata (HTTP {status})")
    return data


def _require_revision_support(version: object) -> None:
    if isinstance(version, str):
        match = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:\+[A-Za-z0-9.-]+)?", version)
        if match:
            # The PR endpoint gained content_version in v1.26.0; upstream
            # changed version numbering after v1.27, and v28.0.0 retains it.
            if (match[1], match[2]) in (("1", "26"), ("1", "27")) or match[1] == "28":
                return
    raise RecoveryRefusal("Gitea does not advertise a qualified PR description revision contract (1.26, 1.27 or 28 series)")


def _live_pr(
    data: dict[str, Any], *, number: int, url: str, repo_id: int, author: dict[str, Any],
) -> tuple[str, int, str, str, str]:
    head, base = mapping(data.get("head")), mapping(data.get("base"))
    poster = mapping(data.get("user"))
    if (
        data.get("state") != "open" or data.get("merged") is not False
        or type(data.get("id")) is not int or data["id"] < 1 or data.get("number") != number
        or url_key(data.get("html_url")) != url_key(url)
        or not isinstance(data.get("created_at"), str) or not data["created_at"]
        or not isinstance(head.get("ref"), str) or not head["ref"]
        or mapping(head.get("repo")).get("id") != repo_id
        or mapping(base.get("repo")).get("id") != repo_id
        or poster.get("id") != author["id"] or poster.get("login") != author["login"]
    ):
        raise RecoveryRefusal("Recovery requires an open same-repository PR owned by the authenticated author")
    if any(mapping(ref.get("repo")).get("private") is not True for ref in (head, base)):
        raise RecoveryRefusal("PR repository visibility is not affirmatively private")
    body, rev, title = data.get("body"), data.get("content_version"), data.get("title")
    if not isinstance(body, str) or type(rev) is not int or rev < 0 or not isinstance(title, str):
        raise RecoveryRefusal("PR title, body or native content revision is unavailable")
    require_missing_source(body)
    return body, rev, sha(head.get("sha")), sha(base.get("sha")), title


def _marker(
    args: argparse.Namespace, root: Path, project: str, repo: str, number: int, opening_head: str,
    *, git: Path,
) -> str:
    try:
        prefix = resolve_worktrees_prefix(
            args, prefix_factory=(None if args.worktrees_command else args.prefix_factory),
            include_project=False,
        )
        command = Path(prefix[0])
        if not command.is_absolute() or command.resolve().is_relative_to(root):
            raise RecoveryRefusal("Use a trusted absolute Worktrees executable outside the source checkout")
        proc = run_observation_command(
            [*prefix, "--project", project, "attribution-prepare", "--json",
             "--recovery-opening-head", opening_head,
             "--recovery-number", str(number), "--recovery-repo", repo,
             *(["--recovery-creation-receipt", str(args.creation_receipt)] if args.creation_receipt else [])],
            cwd=root, timeout=30, max_stdout_bytes=8192,
            exclude_executables_under=root,
            env=worktrees_read_env(root, git),
        )
        prepared = mapping(json.loads(proc.stdout)) if proc.returncode == 0 else {}
    except RecoveryRefusal:
        raise
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        raise RecoveryRefusal("Selected Worktrees runtime cannot prepare a recovery marker") from None
    marker = prepared.get("marker")
    match = _MARKER.fullmatch(marker) if isinstance(marker, str) else None
    if (
        prepared.get("version") != 1 or prepared.get("attributed") is not True
        or prepared.get("opening_plaintext") is not True
        or match is None or match.groups() != (args.worktree, opening_head)
    ):
        raise RecoveryRefusal("Worktrees did not prove PR-specific plaintext policy and the exact opening marker")
    assert isinstance(marker, str)
    return marker


def _required_branch(
    driver: GiteaProtocolDriver, path: str, config: ResolvedRepoConfig, token: ResolvedToken,
    *, base_ref: object, base: str, context: str,
) -> None:
    if not isinstance(base_ref, str) or base_ref != config.default_branch:
        raise RecoveryRefusal("Recovery requires the repository's configured trusted target branch")
    branch = _read(driver, f"{path}/branches/{quote(base_ref, safe='')}", config, token)
    contexts = branch.get("status_check_contexts")
    if (
        branch.get("name") != base_ref or mapping(branch.get("commit")).get("id") != base
        or branch.get("protected") is not True or branch.get("enable_status_check") is not True
        or branch.get("user_can_push") is not False
        or not isinstance(contexts, list) or context not in contexts
    ):
        raise RecoveryRefusal("The observed target branch does not require the selected CI status")


def _actions_actor(value: object) -> dict[str, Any]:
    fields = mapping(value)
    return {**fields, **_ACTIONS_PRIVATE_USER_FIELDS} if fields else {}


def _actions_repo(value: object) -> dict[str, Any]:
    repo = mapping(value)
    return {
        **repo, "owner": _actions_actor(repo.get("owner")),
        "permissions": {"admin": False, "push": False, "pull": False},
    }


def _actions_event(
    pull: dict[str, Any], repository: dict[str, Any], actor: dict[str, Any],
    *, body: str, revision: int, at: str,
) -> dict[str, Any]:
    # The Actions notifier omits webhook-only changes.body.from.
    return {
        "action": "edited", "number": pull["number"], "requested_reviewer": None,
        "pull_request": {
            **pull, "user": _actions_actor(pull.get("user")), "body": body,
            "content_version": revision + 1, "updated_at": at,
            **{
                key: {**ref, "repo": _actions_repo(ref.get("repo"))}
                for key in ("head", "base") if (ref := mapping(pull.get(key)))
            },
        },
        "repository": _actions_repo(repository),
        "sender": _actions_actor(actor),
    }


def _event_digest(event: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(event, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _require_enabled_workflow(
    driver: GiteaProtocolDriver, path: str, config: ResolvedRepoConfig, token: ResolvedToken,
    repository: dict[str, Any], workflow: Path,
) -> None:
    if repository.get("has_actions") is not True:
        raise RecoveryRefusal("Gitea Actions is not enabled for the selected repository")
    info = _read(driver, f"{path}/actions/workflows/{quote(workflow.name, safe='')}", config, token)
    if info.get("state") != "active" or info.get("path") != workflow.as_posix():
        raise RecoveryRefusal("The exact required attribution workflow is not enabled")


def _preview_timestamp(args: argparse.Namespace) -> str:
    if not args.confirm:
        return datetime.now(timezone.utc).isoformat(timespec="seconds")
    stamp = args.preview_at
    try:
        if not isinstance(stamp, str) or datetime.fromisoformat(stamp).astimezone(timezone.utc).isoformat(
            timespec="seconds",
        ) != stamp:
            raise ValueError
    except (ValueError, OverflowError):
        raise RecoveryRefusal("--confirm requires --preview-at from the verified dry run") from None
    return stamp


def _recover(args: argparse.Namespace) -> dict[str, object]:
    if args.confirm and (args.expected_revision is None or not args.confirmation):
        raise RecoveryRefusal("--confirm requires --expected-revision and --confirmation from a verified dry run")
    at = _preview_timestamp(args)
    if bool(args.creation_ledger) != bool(args.creation_key):
        raise RecoveryRefusal("Use --creation-ledger and --creation-key together")
    if args.require_scheduling_proof:
        raise RecoveryRefusal(
            "Pre-edit CI scheduling cannot be proven by the author API: effective Actions permissions and skip policy unavailable",
        )
    cwd = Path.cwd()
    git = qualified_git(_find_git_root(cwd) or cwd)
    with bind_config_git(git, committed_only=True):
        repo, number, config = resolve_pr_target(args, verb="update")
    if config.protocol != "gitea":
        raise RecoveryRefusal("This provider has no supported atomic PR description update; no recovery write is available")
    if (
        config.source_attribution is not True or config.source == "inferred" or config.pr_enabled is not True
        or not config.project or config.has_roles or not config.api_base.startswith("https://")
    ):
        raise RecoveryRefusal("Recovery requires registered plaintext PR attribution policy without unresolved actor roles")
    root, record_path, record = source_record(cwd, args.worktree, config)
    driver = GiteaProtocolDriver()
    token = driver.resolve_token(config)
    path = driver._repo_path(repo)
    _require_revision_support(_read(driver, "/version", config, token).get("version"))
    repository = _read(driver, path, config, token)
    repo_id = repository.get("id")
    if (
        repository.get("private") is not True or type(repo_id) is not int or repo_id < 1
        or str(repository.get("full_name")).casefold() != repo.casefold()
    ):
        raise RecoveryRefusal("Destination is not affirmatively the configured private repository")
    actor = _read(driver, "/user", config, token)
    login = actor.get("login")
    if (
        not isinstance(login, str) or not FIELD.fullmatch(login)
        or type(actor.get("id")) is not int or actor["id"] < 1 or actor.get("is_admin") is not False
    ):
        raise RecoveryRefusal("Recovery requires a verified non-admin forge author")
    url = target_url(config, repo, number)
    pull_path = f"{path}/pulls/{number}"
    live = _read(driver, pull_path, config, token)
    snapshot = _live_pr(live, number=number, url=url, repo_id=repo_id, author=actor)
    body, revision, head, base, title = snapshot
    if args.expected_revision is not None and revision != args.expected_revision:
        raise RecoveryRefusal("PR description revision changed; run a fresh dry run")
    def ledger_evidence() -> tuple[str, str] | None:
        if args.creation_ledger is None:
            return None
        return opening_from_ledger(
            args.creation_ledger, args.creation_key, endpoint=config.api_base, repo=repo, number=number,
            branch=mapping(live["head"]).get("ref"), worktree=args.worktree, url=url,
        )

    evidence = prove(
        record, live, repo=repo, number=number, repo_id=repo_id, url=url, event_path=args.opening_event,
        creation_path=args.creation_receipt, ledger_proof=ledger_evidence(),
    )
    opening_head, proof, fingerprint = evidence
    marker = _marker(args, root, config.project, repo, number, opening_head, git=git)
    edit = hashlib.sha256(json.dumps(
        [url, repo_id, live["id"], revision, head, marker, fingerprint, at], separators=(",", ":"),
    ).encode()).hexdigest()
    audit = (
        f"Source attribution recovered by `{login}` at `{at}`; proof: `{proof}:{fingerprint}`.\n"
        f"<!-- agent-pull-requests:attribution-recovery edit={edit} -->"
    )
    composed = f"{body}\n\n{marker}\n\n{audit}\n" if body else f"{marker}\n\n{audit}\n"
    if source_comments(composed) != [marker]:
        raise RecoveryRefusal("Description cannot expose a standalone recovery marker")
    try:
        reject_disallowed_mention(composed, what="PR description")
    except ProtocolError as exc:
        raise RecoveryRefusal(str(exc)) from None
    base_ref = mapping(live.get("base")).get("ref")
    _required_branch(driver, path, config, token, base_ref=base_ref, base=base, context=args.required_check)
    _require_enabled_workflow(driver, path, config, token, repository, args.checker_workflow)
    checker_bytes, workflow_digest = checker_code(
        driver, config, token, head=head, base=base, workflow=args.checker_workflow,
        checker=args.checker, context=args.required_check,
    )
    endpoint = urlsplit(config.api_base)
    state_root = args.state_root_resolver() if args.state_root_resolver is not None else resolve_state_root()
    event = _actions_event(live, repository, actor, body=composed, revision=revision, at=at)
    event_digest = _event_digest(event)
    checker = check_isolated(
        args.checker_image, checker_bytes, event, source_root=root, head=head, base=base,
        host=endpoint.netloc + endpoint.path.rstrip("/"), checker_path=args.checker, state_root=state_root,
    )
    confirmation = hashlib.sha256(json.dumps([
        _RECEIPT_SCHEMA, url, repo_id, live["id"], args.worktree, actor["id"], login,
        revision, hashlib.sha256(composed.encode()).hexdigest(), title, head, base, evidence,
        args.required_check, args.checker_workflow.as_posix(), workflow_digest, args.checker.as_posix(), checker,
        args.checker_image, event_digest,
    ], separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()
    receipt: dict[str, object] = {
        "schema": _RECEIPT_SCHEMA, "repo": repo, "number": number, "actor": login, "at": at,
        "opening_head": opening_head, "proof": proof, "proof_fingerprint": fingerprint,
        "checker_sha256": checker, "expected_revision": revision, "confirmation": confirmation, "applied": False,
        "required_status": {"state": "not_observed", "head": head, "context": args.required_check, "edit": edit},
    }
    if not args.confirm:
        return receipt
    if args.confirmation != confirmation:
        raise RecoveryRefusal("Recovery verification differs from preview; run a fresh dry run")

    if _marker(args, root, config.project, repo, number, opening_head, git=git) != marker:
        raise RecoveryRefusal("Opening marker or policy changed during verification; no recovery applied")
    fresh_repo = _read(driver, path, config, token)
    if fresh_repo.get("private") is not True or fresh_repo.get("id") != repo_id:
        raise RecoveryRefusal("PR repository changed during verification; no recovery applied")
    _required_branch(driver, path, config, token, base_ref=base_ref, base=base, context=args.required_check)
    _require_enabled_workflow(driver, path, config, token, fresh_repo, args.checker_workflow)
    fresh_actor = _read(driver, "/user", config, token)
    if (
        fresh_actor.get("id") != actor["id"] or fresh_actor.get("login") != login
        or fresh_actor.get("is_admin") is not False
    ):
        raise RecoveryRefusal("Authenticated author changed during verification; no recovery applied")
    fresh = _read(driver, pull_path, config, token)
    if (
        fresh.get("id") != live["id"] or fresh.get("created_at") != live["created_at"]
        or _live_pr(fresh, number=number, url=url, repo_id=repo_id, author=actor) != snapshot
        or mapping(fresh.get("head")).get("ref") != mapping(live.get("head")).get("ref")
        or mapping(fresh.get("base")).get("ref") != base_ref
    ):
        raise RecoveryRefusal("PR changed during verification; no recovery applied")
    if _event_digest(_actions_event(
        fresh, fresh_repo, fresh_actor, body=composed, revision=revision, at=at,
    )) != event_digest:
        raise RecoveryRefusal("Checker-visible event changed during verification; no recovery applied")
    root_after, path_after, record_after = source_record(cwd, args.worktree, config)
    if (
        (root_after, path_after) != (root, record_path)
        or prove(record_after, fresh, repo=repo, number=number, repo_id=repo_id,
                 url=url, event_path=args.opening_event, creation_path=args.creation_receipt,
                 ledger_proof=ledger_evidence()) != evidence
    ):
        raise RecoveryRefusal("PR ownership or opening evidence changed during verification; no recovery applied")
    try:
        result = driver.update_pull(
            repo, number, body=composed, expected_content_version=revision, config=config, token=token,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        if isinstance(exc, ProtocolError) and exc.http_status == 409:
            raise RecoveryRefusal("PR description revision changed; no recovery applied") from None
        raise RecoveryRefusal("Recovery write not confirmed; inspect the PR before retrying") from None
    applied = {**receipt, "applied": True, "content_version": result["content_version"]}
    pending = {"state": "pending", "head": head, "context": args.required_check, "edit": edit}
    print(json.dumps({**applied, "required_status": pending, "cache_invalidation": "not_attempted"},
                     sort_keys=True), file=sys.stderr, flush=True)
    try:
        invalidate_pr_state_cache(
            repo, number, config=config, watch_request=args.watch_request,
            state_root=state_root,
        )
        cache_invalidation = "best_effort"
    except KeyboardInterrupt:
        return {
            **applied, "cache_invalidation": "interrupted",
            "required_status": {**pending, "state": "unverified", "reason": "cache work interrupted after confirmed edit"},
        }
    except (OSError, RuntimeError, ValueError):
        cache_invalidation = "failed"
    branch = mapping(live.get("head"))["ref"]
    try:
        required = observe_edit_status(
            driver, config, token, subject=EditSubject(
                repo_id=repo_id, number=number, pr_id=live["id"], head=head, branch=branch,
                workflow=args.checker_workflow.name, context=args.required_check, edit=edit,
                previous_digest=hashlib.sha256(body.encode()).hexdigest(),
                body_digest=hashlib.sha256(composed.encode()).hexdigest(), revision=result["content_version"],
            ),
            timeout=args.status_timeout,
        )
    except KeyboardInterrupt:
        required = {**pending, "state": "unverified", "reason": "observation interrupted after confirmed edit"}
    return {**applied, "required_status": required, "cache_invalidation": cache_invalidation}


def _cmd(args: argparse.Namespace) -> int:
    try:
        result = _recover(args)
    except RecoveryRefusal as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
        print(json.dumps({"error": "Attribution recovery could not be verified"}), file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    if result["applied"] is True and mapping(result["required_status"]).get("state") != "success":
        return 3
    return 0


def _cmd_reclaim(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    try:
        root = args.state_root_resolver() if args.state_root_resolver is not None else resolve_state_root()
        reclaim_checker(root, _find_git_root(cwd) or cwd, args.owner)
    except RecoveryRefusal as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError, KeyboardInterrupt):
        print(json.dumps({"error": "Checker reclamation could not be verified; custody retained"}), file=sys.stderr)
        return 2
    print(json.dumps({"released": True, "owner": args.owner}))
    return 0


def add_parser(
    sub: argparse._SubParsersAction[argparse.ArgumentParser], *,
    prefix_factory: Callable[[], list[str] | None] | None,
    watch_request: WatchRequest | None,
    state_root_resolver: Callable[[], Path] | None,
) -> None:
    parser = sub.add_parser("recover", allow_abbrev=False, help="Recover missing plaintext PR source attribution")
    parser.add_argument("--repo", type=validate_repo_slug, required=True)
    parser.add_argument("--number", type=int, required=True)
    parser.add_argument("--worktree", required=True, help="Exact ID of the current managed source worktree")
    parser.add_argument("--checker", type=Path, required=True, help="Repository-relative Python checker used by required CI")
    parser.add_argument("--checker-workflow", type=Path, required=True, help="Repository-relative trusted Gitea workflow")
    parser.add_argument("--required-check", required=True, help="Exact branch-protected status posted by that workflow step")
    parser.add_argument("--checker-image", required=True, help="Approved local Linux Python image by sha256 image ID")
    parser.add_argument("--opening-event", type=Path, help="Absolute path to a retained original native PR-opened event")
    parser.add_argument("--creation-receipt", type=Path, help="Absolute path to an original Worktrees create-pr JSON result")
    parser.add_argument("--creation-ledger", type=Path, help="Absolute path to the retained native create idempotency ledger")
    parser.add_argument("--creation-key", help="Exact retained create key for the ledger (not shown in receipts)")
    parser.add_argument("--worktrees-command", help="Absolute command for a compatible Worktrees runtime")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Verify and print a receipt preview (default)")
    mode.add_argument("--confirm", action="store_true", help="Publish using the expected dry-run revision")
    parser.add_argument("--expected-revision", type=int)
    parser.add_argument("--confirmation", help="Confirmation value from the verified dry run")
    parser.add_argument("--preview-at", help="Audit timestamp from the verified dry run")
    parser.add_argument("--status-timeout", type=int, choices=range(1, 121), default=30, metavar="SECONDS",
                        help="Maximum post-edit status observation time (1–120 seconds; default: 30)")
    parser.add_argument("--require-scheduling-proof", action="store_true",
                        help="Refuse unless native policy proves the check will run before the edit")
    def selected_prefix() -> list[str]:
        if prefix_factory is not None and (prefix := prefix_factory()) is not None:
            return prefix
        return resolve_worktrees_prefix(argparse.Namespace(), include_project=False)

    parser.set_defaults(handler=_cmd, prefix_factory=selected_prefix, watch_request=watch_request,
                        state_root_resolver=state_root_resolver)
    reclaim = sub.add_parser("reclaim-checker", allow_abbrev=False, help="Retire an exact checker receipt from a prior boot")
    reclaim.add_argument("--owner", required=True, help="Exact owner token from the local checker receipt")
    reclaim.set_defaults(handler=_cmd_reclaim, state_root_resolver=state_root_resolver)
