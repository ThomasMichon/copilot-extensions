"""Author-side commands; repository policy and provider effects remain central."""
from __future__ import annotations

import argparse
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from . import config as cfg
from . import git_ops, output, pr_config, pr_publication_labels_cli, repos
from .providers.base import ProviderError

SCHEMA = "agent-worktrees.pr-author-capabilities"


def load_author_config(path: str | Path | None, repository: str, *,
                       claimant: bool = False) -> cfg.Config:
    if path is None:
        return cfg.load_config()
    from .pr_read_context import read_explicit_config

    source = Path(path)
    raw = read_explicit_config(source)
    if "pr-worker" in raw.get("repos", {}) and raw.get("repo_name") != "pr-worker":
        raise ValueError("Explicit worker policy must identify its pr-worker repository")
    if raw.get("repo_name") != "pr-worker":
        return cfg.load_config(source)
    worker = raw.get("repos", {}).get("pr-worker")
    if not isinstance(worker, dict):
        raise ValueError("Explicit worker policy must declare its pr-worker repository")
    policy = cfg._parse_pr(worker.get("pr"))
    if policy.repository != repository:
        raise ValueError("Explicit worker policy addresses another PR target")
    config = cfg.load_config(
        source, include_control_plane_related_pr=False, include_knowledge_preferences=False,
    )
    target = replace(config.default_repo, pr=policy)
    if claimant:
        config = cfg.load_config()
    return replace(config, explicit_pr_target=target)


def add_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    from .pr_thread_resolution import parse_thread_id

    for name in ("pr-author-capabilities", "pr-update", "pr-push", "pr-author-ready",
                 "pr-author-nudge", "pr-thread-resolve", "pr-thread-reopen",
                 "pr-author-comment", "pr-author-review", "pr-author-close"):
        parser = sub.add_parser(name, help={
            "pr-author-capabilities": "Report target-qualified author operations without mutation",
            "pr-update": "Repair existing PR metadata without creating or pushing",
            "pr-push": "Publish an admitted delegated source without managed branch renaming",
            "pr-author-ready": "Move an explicit native draft PR to ready without consent or hold release",
            "pr-author-nudge": "Request the explicit target's configured automated reviewer without a comment",
            "pr-thread-resolve": "Close one native discussion (ADO/GitHub) with exact candidate/thread expectations",
            "pr-thread-reopen": "Reopen one native discussion (ADO/GitHub) with exact candidate/thread expectations",
            "pr-author-comment": "Post one candidate-fenced PR comment (GitHub/Gitea) with receipt readback",
            "pr-author-review": "Submit one candidate-fenced PR review (GitHub/Gitea) with receipt readback",
            "pr-author-close": "Close one explicit open PR (GitHub/Gitea/ADO) with --confirm, candidate fence, and receipt readback",
        }[name], allow_abbrev=False)
        parser.add_argument("--repo", required=True)
        parser.add_argument("--config")
        parser.add_argument("--json", action="store_true")
        if name == "pr-author-capabilities":
            continue
        if name == "pr-author-close":
            parser.add_argument("--number", required=True, type=int)
            parser.add_argument("--expected-head", required=True)
            parser.add_argument("--operation-id", required=True)
            parser.add_argument("--confirm", action="store_true", default=False)
            close_comment = parser.add_mutually_exclusive_group()
            close_comment.add_argument("--comment")
            close_comment.add_argument("--comment-file")
            continue
        if name in ("pr-author-comment", "pr-author-review"):
            parser.add_argument("--number", required=True, type=int)
            parser.add_argument("--expected-head", required=True)
            parser.add_argument("--operation-id", required=True)
            if name == "pr-author-review":
                parser.add_argument("--event", required=True)
            feedback_body = parser.add_mutually_exclusive_group(required=(name == "pr-author-comment"))
            feedback_body.add_argument("--body")
            feedback_body.add_argument("--body-file")
            continue
        if name in ("pr-thread-resolve", "pr-thread-reopen"):
            parser.add_argument("--number", required=True, type=int)
            parser.add_argument("--thread", required=True, type=parse_thread_id)
            parser.add_argument("--expected-candidate", required=True)
            parser.add_argument("--expected-thread", required=True)
            parser.add_argument("--operation-id", required=True)
            continue
        if name in ("pr-author-ready", "pr-author-nudge"):
            parser.add_argument("--number", required=True, type=int)
            continue
        pr_publication_labels_cli.add_options(parser)
        if name == "pr-update":
            parser.add_argument("--number", required=True, type=int)
            parser.add_argument("--title")
            body = parser.add_mutually_exclusive_group()
            body.add_argument("--body")
            body.add_argument("--body-file")
            parser.add_argument("--reviewer", action="append", default=[])
            parser.add_argument("--work-item", action="append", default=[])
        else:
            parser.add_argument("--workspace", required=True)
            parser.add_argument("--branch", required=True)
            parser.add_argument("--expected-head", required=True)
            parser.add_argument("--expected-remote-head",
                                help="Optional exact old remote tip; empty means first push")
            parser.add_argument(
                "--credential-command",
                help="Trusted non-secret JSON argv for typed ADO provider reads; not Git transport credentials",
            )


def _advertisement(pr: cfg.PRConfig, repository: str) -> dict[str, Any]:
    all_providers = pr.enabled and pr.provider in ("azure-devops", "github", "gitea")
    thread_supported = pr.enabled and pr.provider in ("azure-devops", "github")
    feedback_supported = pr.enabled and pr.provider in ("github", "gitea")
    return {
        "schema": SCHEMA, "version": 1, "repo": repository, "provider": pr.provider,
        "shadow_only": bool(getattr(pr, "shadow_only", False)),
        "operations": {
            "qualified-create": all_providers,
            "metadata-update": all_providers,
            "source-push": all_providers, "remote-evidence": False,
            "source-push-diagnostics": all_providers,
            "source-push-observe-credentials": pr.enabled and pr.provider == "azure-devops",
            "worker-policy-config": thread_supported,
            "worker-policy-export": True,
            "draft-ready": thread_supported,
            "reviewer-request": pr.enabled and pr.provider == "github",
            "thread-resolve": thread_supported,
            "thread-reopen": thread_supported,
            "comment-post": feedback_supported,
            "review-submit": feedback_supported,
            "pr-close": all_providers,
            "local-source-complete": all_providers,
        },
        "source_adapter": "reachable-workspace" if all_providers else None,
        "completion_authority": "target-repository-policy",
    }


def capabilities(config: cfg.Config, repository: str) -> dict[str, Any]:
    resolution = pr_config.resolve_repo_config_for_slug(config, repository)
    if not resolution.resolved or resolution.repo_config is None:
        raise ValueError("Author target needs a registered repository PR binding")
    return _advertisement(resolution.repo_config.pr, repository)


def _projectless_capabilities(repository: str, *, explicit_project: str | None = None) -> dict[str, Any]:
    from . import pr_capability_policy

    try:
        entries = repos.list_repos(strict=True)
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError("Repository registry unavailable for author capability discovery") from exc
    matches = [entry for entry in entries if git_ops.slug_from_url(entry.remote) == repository]
    if explicit_project is not None:
        matches = [entry for entry in matches if entry.name == explicit_project]
        if not matches:
            raise ValueError("Explicit project is unavailable for author capability discovery")
    if not matches:
        raise ValueError("Author capability discovery needs a registered PR target or explicit --config")
    if len(matches) != 1:
        raise ValueError("Ambiguous registered PR target; pass an explicit project or --config")
    policy = pr_capability_policy.acquire(matches[0])
    if policy is None:
        result = _advertisement(cfg.PRConfig(), repository)
        result["operations"] = dict.fromkeys(result["operations"], False)
        result["provider"] = None
        result["policy_evidence"] = "incomplete"
        return result
    if policy.repository not in ("", repository):
        raise ValueError("Registered project does not provide the requested PR binding")
    return _advertisement(policy, repository)


def cmd_capabilities(args: argparse.Namespace) -> int:
    from .invocation_project import take_unanchored_author_project

    try:
        project = take_unanchored_author_project()
        if args.config is None and (project is not None or not cfg.active_project()):
            result = _projectless_capabilities(args.repo, explicit_project=project)
        elif project is not None:
            result = _unanchored_config_capabilities(Path(args.config), project, args.repo)
        else:
            result = capabilities(load_author_config(args.config, args.repo), args.repo)
        output._json_output(result) if args.json else print(result)
        return 0
    except (ValueError, OSError, ProviderError) as exc:
        if args.json:
            output._json_output({"schema": SCHEMA, "version": 1, "repo": args.repo, "error": str(exc)})
        else:
            output.err(str(exc))
        return 1


def _unanchored_config_capabilities(path: Path, project: str, repository: str) -> dict[str, Any]:
    from .pr_related_binding import validated_pr_block
    from .repos_configuration_sources import parse_mapping

    raw = parse_mapping(path.read_text(encoding="utf-8"))
    records = raw.get("repos")
    binding = records.get(project) if isinstance(records, dict) else None
    unavailable = "Explicit project is unavailable for author capability discovery"
    if not isinstance(binding, dict) or (raw.get("repo_name") == "pr-worker") != (project == "pr-worker"):
        raise ValueError(unavailable)
    selected = validated_pr_block(binding)
    platform = raw.get("platform") or cfg.detect_platform()
    anchor = binding.get("anchor")
    if platform not in ("windows", "wsl", "linux") or (anchor is not None and not isinstance(anchor, str)):
        raise ValueError(unavailable)
    anchor = anchor or cfg._resolve_anchor_from_registry(project, platform, strict=True)
    if anchor and not Path(anchor).is_dir():
        raise ValueError(unavailable)
    if anchor and project != "pr-worker":
        config = cfg.load_config(path, project=project, project_only=True, strict_inrepo_config=True)
        return capabilities(config, repository)
    policy = cfg._parse_pr(selected)
    if "provider" not in selected or policy.repository != repository or (
        policy.provider != "github" and not policy.api_base
    ):
        raise ValueError(unavailable)
    return _advertisement(policy, repository)


def cmd_ready(args: argparse.Namespace) -> int:
    """Keep admission failure distinct from an attempted provider transition."""
    from . import pr_cli, pr_readiness

    try:
        _, error = pr_cli.require_claimant_worktree("pr-author-ready")
        if error:
            raise ValueError(error)
        config = load_author_config(args.config, args.repo, claimant=True)
        result = pr_readiness.ready(config, args.repo, args.number)
    except (ValueError, OSError, ProviderError) as exc:
        result = pr_readiness.outcome(args.repo, args.number, error=str(exc))
    output._json_output(result) if args.json else print(result)
    return 0 if result["ok"] else 1


def readiness_project_unavailable(argv: list[str], message: str) -> int:
    """Preserve strict readiness syntax and its pre-dispatch failure envelope."""
    from . import pr_readiness

    parser = argparse.ArgumentParser(allow_abbrev=False)
    add_parsers(parser.add_subparsers(dest="command", required=True))
    args = parser.parse_args(argv)
    if args.command in ("pr-thread-resolve", "pr-thread-reopen"):
        from .pr_thread_resolution import outcome
        result = outcome(args.repo, args.number, args.thread, args.operation_id,
                         args.expected_candidate, args.expected_thread,
                         reason="project-unavailable", error=message,
                         reopening=args.command == "pr-thread-reopen")
    elif args.command == "pr-author-nudge":
        from . import pr_reviewer_request
        result = pr_reviewer_request.outcome(args.repo, args.number, error=message)
    elif args.command in ("pr-author-comment", "pr-author-review"):
        from . import pr_author_feedback
        result = pr_author_feedback.outcome(
            "review" if args.command == "pr-author-review" else "comment",
            args.repo, args.number, args.expected_head, args.operation_id,
            event=str(getattr(args, "event", "")),
            reason="project-unavailable", error=message,
        )
    elif args.command == "pr-author-close":
        from . import pr_author_close
        has_comment = getattr(args, "comment", None) is not None or getattr(args, "comment_file", None) is not None
        result = pr_author_close.outcome(
            args.repo, args.number, args.expected_head, args.operation_id,
            comment_status="not-attempted" if has_comment else "skipped",
            reason="project-unavailable", error=message,
        )
    else:
        result = pr_readiness.outcome(args.repo, args.number, error=message)
    output._json_output(result) if args.json else print(result)
    return 1


def cmd_thread_resolve(args: argparse.Namespace) -> int:
    """Keep claimant/policy failure separate from one selected provider effect."""
    return _cmd_thread_status(args, reopening=False)


def cmd_thread_reopen(args: argparse.Namespace) -> int:
    """Reopen one selected discussion without reinterpreting close-only commands."""
    return _cmd_thread_status(args, reopening=True)


def _cmd_thread_status(args: argparse.Namespace, *, reopening: bool) -> int:
    from . import pr_cli, pr_thread_resolution

    try:
        _, error = pr_cli.require_claimant_worktree("pr-thread-reopen" if reopening else "pr-thread-resolve")
        if error:
            raise ValueError(error)
        config = load_author_config(args.config, args.repo, claimant=True)
        result = pr_thread_resolution.resolve(
            config, args.repo, args.number, args.thread, operation_id=args.operation_id,
            expected_candidate=args.expected_candidate, expected_thread=args.expected_thread,
            reopening=reopening,
        )
    except (ValueError, OSError, ProviderError) as exc:
        result = pr_thread_resolution.outcome(
            args.repo, args.number, args.thread, args.operation_id,
            args.expected_candidate, args.expected_thread, error=str(exc), reopening=reopening,
        )
    output._json_output(result) if args.json else print(result)
    return 0 if result["ok"] else 1


def cmd_nudge(args: argparse.Namespace) -> int:
    """Preserve pre-dispatch refusal separately from accepted or uncertain requests."""
    from . import pr_cli, pr_reviewer_request

    try:
        _, error = pr_cli.require_claimant_worktree("pr-author-nudge")
        if error:
            raise ValueError(error)
        config = load_author_config(args.config, args.repo, claimant=True)
        result = pr_reviewer_request.nudge(config, args.repo, args.number)
    except (ValueError, OSError, ProviderError) as exc:
        result = pr_reviewer_request.outcome(args.repo, args.number, error=str(exc))
    output._json_output(result) if args.json else print(result)
    return 0 if result["ok"] else 1


def _read_feedback_body(args: argparse.Namespace) -> str:
    if getattr(args, "body_file", None):
        return Path(args.body_file).read_bytes().decode("utf-8")
    raw = getattr(args, "body", None)
    return "" if raw is None else str(raw)


def cmd_comment(args: argparse.Namespace) -> int:
    """Post one explicit candidate-fenced PR comment without silent fallback."""
    from . import auto_attribution, pr_author_feedback, pr_cli

    try:
        _, error = pr_cli.require_claimant_worktree("pr-author-comment")
        if error:
            raise ValueError(error)
        config = load_author_config(args.config, args.repo, claimant=True)
        body = _read_feedback_body(args)
        if body.strip():
            body = auto_attribution.stamp_body_for_operation(
                body,
                args.repo,
                kind="comment",
                operation_id=args.operation_id,
                pr_number=args.number,
                head_sha=args.expected_head,
                config=config,
            )
        result = pr_author_feedback.post_comment(
            config, args.repo, args.number,
            expected_head=args.expected_head, operation_id=args.operation_id, body=body,
        )
    except (ValueError, OSError, UnicodeDecodeError, ProviderError) as exc:
        result = pr_author_feedback.outcome(
            "comment", args.repo, args.number, args.expected_head, args.operation_id,
            error=str(exc),
        )
    output._json_output(result) if args.json else print(result)
    return 0 if result["ok"] else 1


def cmd_review(args: argparse.Namespace) -> int:
    """Submit one explicit candidate-fenced PR review without silent fallback."""
    from . import auto_attribution, pr_author_feedback, pr_cli

    try:
        _, error = pr_cli.require_claimant_worktree("pr-author-review")
        if error:
            raise ValueError(error)
        config = load_author_config(args.config, args.repo, claimant=True)
        body = _read_feedback_body(args)
        if body.strip():
            body = auto_attribution.stamp_body_for_operation(
                body,
                args.repo,
                kind="review",
                operation_id=args.operation_id,
                pr_number=args.number,
                head_sha=args.expected_head,
                event=str(args.event or ""),
                config=config,
            )
        result = pr_author_feedback.submit_review(
            config, args.repo, args.number,
            expected_head=args.expected_head, operation_id=args.operation_id,
            event=args.event, body=body,
        )
    except (ValueError, OSError, UnicodeDecodeError, ProviderError) as exc:
        result = pr_author_feedback.outcome(
            "review", args.repo, args.number, args.expected_head, args.operation_id,
            event=str(args.event), error=str(exc),
        )
    output._json_output(result) if args.json else print(result)
    return 0 if result["ok"] else 1


def _read_close_comment(args: argparse.Namespace) -> str | None:
    comment_file = getattr(args, "comment_file", None)
    if comment_file is not None:
        if not isinstance(comment_file, str) or not comment_file or "\0" in comment_file:
            raise ValueError("Explicit --comment-file must be a nonempty readable file path")
        return Path(comment_file).read_bytes().decode("utf-8")
    raw = getattr(args, "comment", None)
    return None if raw is None else str(raw)


def cmd_close(args: argparse.Namespace) -> int:
    """Close one explicit open PR with --confirm, candidate fence, and receipt readback."""
    from . import auto_attribution, pr_author_close, pr_cli

    has_comment = getattr(args, "comment", None) is not None or getattr(args, "comment_file", None) is not None
    try:
        _, error = pr_cli.require_claimant_worktree("pr-author-close")
        if error:
            raise ValueError(error)
        config = load_author_config(args.config, args.repo, claimant=True)
        comment = _read_close_comment(args)
        if comment is not None and comment.strip():
            comment = auto_attribution.stamp_body_for_operation(
                comment,
                args.repo,
                kind="close",
                operation_id=args.operation_id,
                pr_number=args.number,
                head_sha=args.expected_head,
                config=config,
            )
        result = pr_author_close.close_pull_request(
            config, args.repo, args.number,
            expected_head=args.expected_head, operation_id=args.operation_id,
            confirm=bool(getattr(args, "confirm", False)),
            comment=comment,
        )
    except (ValueError, OSError, UnicodeDecodeError, ProviderError) as exc:
        result = pr_author_close.outcome(
            args.repo, args.number, args.expected_head, args.operation_id,
            comment_status="not-attempted" if has_comment else "skipped",
            error=str(exc),
        )
    output._json_output(result) if args.json else print(result)
    return 0 if result["ok"] else 1


def cmd_update(args: argparse.Namespace) -> int:
    from . import pr_cli, pr_metadata

    try:
        _, error = pr_cli.require_claimant_worktree("pr-update")
        if error:
            raise ValueError(error)
        config = load_author_config(args.config, args.repo, claimant=True)
        if args.number < 1:
            raise ValueError("--number must be positive")
        body = Path(args.body_file).read_bytes().decode("utf-8") if args.body_file else args.body
        result = pr_metadata.update_metadata(
            config, args.repo, args.number, title=args.title, body=body,
            reviewers=tuple(args.reviewer), work_items=tuple(args.work_item),
            publication_origin=args.publication_origin,
            publication_labels=tuple(args.publication_label),
        )
        output._json_output(result) if args.json else print(result)
        return 0 if result.get("ok") else 1
    except (ValueError, OSError, ProviderError) as exc:
        if args.json:
            return output._json_error(str(exc))
        output.err(str(exc))
        return 1


def cmd_push(args: argparse.Namespace) -> int:
    from . import pr_cli, pr_source_publication, providers
    from . import pr_publication_labels as labels

    try:
        identity, error = pr_cli.require_claimant_worktree("pr-push")
        if error or identity is None:
            raise ValueError(error or "Source publication requires a claimant worktree")
        config = load_author_config(args.config, args.repo, claimant=True)
        config = labels.activate(config, args.publication_origin, args.publication_label)
        origin = labels.selected_for_config(config)
        resolution = pr_config.resolve_repo_config_for_slug(config, args.repo)
        if not resolution.resolved or resolution.repo_config is None:
            raise ValueError("Source target needs a registered repository PR binding")
        prcfg = resolution.repo_config.pr
        if origin is not None:
            labels.validate_policy(prcfg, origin)
        credential_options: dict[str, Any] = {}
        if getattr(args, "credential_command", None) is not None:
            from .pr_credential_command import command_source

            if origin is not None:
                raise ValueError("Typed observation credentials cannot reconcile publication labels")
            if not prcfg.enabled or prcfg.provider != "azure-devops":
                raise ValueError("Typed source-push observation requires an enabled Azure DevOps target")
            credential_options["credential_source"] = command_source(
                args.credential_command, max_acquisitions=2,
            )
        result = pr_source_publication.publish_source(
            identity, config, target_repo=args.repo, workspace=args.workspace,
            branch=args.branch, expected_head=args.expected_head,
            expected_remote_head=args.expected_remote_head,
            **credential_options,
        )
        if result.get("ok") and origin is not None:
            try:
                provider = providers.get_provider(prcfg.provider)
                token = providers.account_token_for_slug(args.repo, prcfg)
                pull = provider.find_pull_by_head(args.repo, args.branch, api_base=prcfg.api_base, token=token)
                if (
                    pull is None or getattr(pull, "merged", False)
                    or getattr(pull, "state", "") not in ("open", "active")
                ):
                    result["publication_labels"] = {
                        "ok": False, "error": (
                            "Source pushed without a confirmed active PR; create or repair the intended PR "
                            "and apply origin labels without repeating the push."
                        ),
                    }
                else:
                    result.update(number=pull.number, url=pull.url)
                    result["publication_labels"] = labels.reconcile(
                        provider, args.repo, pull.number, origin, api_base=prcfg.api_base, token=token,
                    )
                result["ok"] = bool(result["publication_labels"] and result["publication_labels"]["ok"])
            except (ValueError, OSError, ProviderError):
                result["ok"] = False
                result["publication_labels"] = {
                    "ok": False, "error": "Source pushed; origin-label outcome is unconfirmed. Repair metadata only.",
                }
        output._json_output(result) if args.json else print(result)
        return 0 if result.get("ok") else 1
    except (ValueError, OSError, ProviderError) as exc:
        if args.json:
            return output._json_error(str(exc))
        output.err(str(exc))
        return 1


def run_foreign_branch_create_pr(
    args: argparse.Namespace,
    *,
    worktree_id: str,
    config: cfg.Config,
    target_repo_arg: str,
    from_branch: str,
    body: str | None,
    use_json: bool,
    refuse: Callable[[str, int], int],
    warn_publication_labels: Callable[[dict[str, Any]], None],
) -> int:
    """Execute ``create-pr --from-branch`` against a registered foreign repo."""
    if getattr(args, "dry_run", False) or getattr(args, "no_open", False):
        msg = (
            "create-pr: --from-branch opens a real PR immediately "
            "(there is no local squash/push step to preview or "
            "skip) -- --dry-run and --no-open are not meaningful "
            "with it."
        )
        return output._json_error(msg) if use_json else refuse(msg, 2)
    title = (args.title or "").strip()
    if not title:
        msg = (
            "create-pr: --from-branch has no local commit history "
            "to derive a title from (unlike the local path) -- "
            "pass a non-blank --title explicitly."
        )
        return output._json_error(msg) if use_json else refuse(msg, 2)

    from . import pr_foreign_create

    result = pr_foreign_create.create_foreign_pr_from_branch(
        worktree_id,
        config,
        target_repo=target_repo_arg,
        from_branch=from_branch,
        title=title,
        body=body or "",
        draft=getattr(args, "draft", False) or getattr(args, "hold", False),
        attribution=(False if getattr(args, "no_attribution", False) else None),
        new=getattr(args, "new", False),
        publication_origin=getattr(args, "publication_origin", None),
        publication_labels=tuple(getattr(args, "publication_label", ())),
        source_workspace=getattr(args, "source_workspace", None),
        expected_head=getattr(args, "expected_head", None),
    )
    if result.get("error"):
        if use_json:
            output._json_output(result)
        else:
            output.err(str(result["error"]))
        return 2
    if result.get("pr_opened") and (result.get("url") or result.get("number")):
        from . import job_orchestration_cli

        fb = str(result.get("repo") or target_repo_arg or "")
        job_orchestration_cli.record_emergent_pr(result, fallback_repo=fb)
    if result.get("reused"):
        from . import auto_attribution as _aa

        _aa.sync_reused_pr_metadata(
            config,
            result,
            args=args,
            repo=target_repo_arg,
            title=title,
            body=body,
            warn=output.warn,
        )
    if use_json:
        output._json_output(result)
    else:
        verb = "Reused existing" if result.get("reused") else "Opened"
        warn_publication_labels(result)
        output.ok(
            f"{verb} PR #{result.get('number')} via foreign-repo "
            f"create: {result.get('url', '')}"
        )
        print(f"  head/base: {result.get('head')} -> {result.get('base')}")
        if result.get("pr_label_error"):
            output.warn(
                f"PR opened, but a label did not apply: "
                f"{result['pr_label_error']}. Re-apply the label(s) "
                f"via the provider."
            )
        if not result.get("claimed"):
            output.warn(str(result.get("claim_warning", "PR not claimed.")))
    return 0
