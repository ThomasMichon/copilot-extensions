"""Finalize / push / create-pr CLI surface extracted from ``__main__``."""

from __future__ import annotations

import argparse
import json
import secrets
import sys
from datetime import datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import yaml

from . import codename_tracking, config as cfg, finalize as fin, git_ops, output, pr_ops, tracking, worktree_identity
from . import context_cli, pr_break_glass


def _core() -> ModuleType:
    from . import __main__ as core

    return core


def cmd_publication_labels(args: argparse.Namespace) -> int:
    from .pr_publication_labels_cli import cmd_publication_labels as repair
    return repair(args)


def _refuse(message: str, code: int) -> int:
    output.err(message)
    return code


def _warn_publication_labels(result: dict[str, Any]) -> None:
    checks = result.get("publication_checks")
    if checks and not checks.get("ok"):
        output.warn(
            "PR retained, but source qualification is unconfirmed: "
            f"{checks.get('outcome', 'unknown')}. Reconcile this PR; do not recreate or push."
        )
    metadata = result.get("author_metadata")
    if metadata and not metadata.get("ok"):
        output.warn("PR retained, but author metadata needs repair through pr-update; do not recreate or push.")
    status = result.get("publication_labels")
    if status and not status.get("ok"):
        output.warn(f"Publication retained, but origin labels need repair: {status.get('error')}. "
                    "Run pr-publication-labels without another push.")


def add_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    from . import pr_author_cli, pr_publication_labels_cli
    pr_author_cli.add_parsers(sub)
    pr_publication_labels_cli.add_parser(sub)
    p = sub.add_parser("post-exit", help="Post-exit worktree checks (idempotent)")
    p.add_argument("worktree_id", nargs="?", default=None)

    p = sub.add_parser(
        "finalize",
        help="Validate the branch's content is on upstream; prune the worktree only when idle",
    )
    p.add_argument("worktree_id", nargs="?", default=None)
    p.add_argument(
        "--worktree-id",
        dest="worktree_id_flag",
        default=None,
        help="Worktree ID to finalize (explicit automation form)",
    )
    p.add_argument("--dry-run", action="store_true")
    p.add_argument(
        "--retain-checkout", action="store_true",
        help="Complete normal finalization without removing the checkout or branch; cleanup stays separate",
    )
    p.add_argument(
        "--recover-retired-owner", metavar="OWNER",
        help="Explicitly recover finalization of a legacy child with an absent archived "
        "original parent; preserve normal source, ownership and cleanup gates",
    )
    p.add_argument(
        "--abandon",
        action="store_true",
        help="Finalize past the obligation gate even when the worktree "
        "still owns unsettled outbound resources; requires an "
        "operator-directed --handoff-to recipient/flow.",
    )
    p.add_argument(
        "--handoff-to",
        default=None,
        help="With --abandon, affirmative recipient or cleanup flow "
        "that accepts responsibility for every re-homed resource",
    )
    p.add_argument(
        "--force-open-pr",
        action="store_true",
        help="Finalize past the backup open-PR gate even when a tracked PR "
        "is, per a live re-check just performed, still genuinely open. "
        "Only for a confirmed superseded/abandoned PR -- there is no soft "
        "env-var bypass for this gate.",
    )
    p.add_argument(
        "--explain-landing",
        action="store_true",
        help="Read-only: report what finalize tests to decide whether a PR-mode "
        "worktree's work landed (the content ref, every base -- the default "
        "branch and the PR's own base -- and each check's verdict); finalizes nothing.",
    )
    p.add_argument("--json", action="store_true", help="JSON output mode (stdout is JSON only)")
    p.add_argument("--config", default=None)
    p.add_argument("--dispatch-task-id", help="Finalize only the invoking declined Dispatch worker")
    p.add_argument("--dispatch-reservation-key")
    p.add_argument("--dispatch-native-id")

    p = sub.add_parser("push-changes", help="Push worktree changes to remote default branch")
    pr_publication_labels_cli.add_options(p)
    p.add_argument("--rewrite-pr", action="store_true",
                   help="Intentionally publish rewritten owned PR history using its recorded exact head lease")
    p.add_argument(
        "--break-glass-reason", default=None, metavar="REASON",
        help="Recover the owning worktree's existing PR despite incomplete historical ownership. "
        "Line-of-business for the author; binds the current preview and preserves exact-head "
        "leases, hooks and merge gates. Combine with --dry-run to preview.",
    )
    p.add_argument(
        "--confirm-break-glass", default=None, metavar="PREVIEW_FINGERPRINT",
        help="Optionally pin a previously previewed operation; refuses if the preview changed.",
    )
    p.add_argument("worktree_id", nargs="?", default=None)
    p.add_argument("--title", default=None, help="Set worktree title")
    p.add_argument(
        "--title-only",
        action="store_true",
        help="Set title without pushing (worktree stays active)",
    )
    p.add_argument("--dry-run", action="store_true")
    p.add_argument(
        "--allow-unsquashed",
        action="store_true",
        help="If the pre-squash step fails, push the individual "
        "commits instead of aborting. Off by default -- a "
        "squash failure must never silently push every commit "
        "to the shared default branch (issue #783).",
    )
    p.add_argument("--json", action="store_true", help="JSON output mode (stdout is JSON only)")
    p.add_argument("--config", default=None)

    p = sub.add_parser(
        "create-pr",
        aliases=["pr-create"],
        help="Squash worktree commits, create + push a feature branch for a PR "
        "(pr-create is the pr-* family alias)",
    )
    p.add_argument("worktree_id", nargs="?", default=None)
    p.add_argument("--title", default=None, help="Title for the squashed commit / PR slug")
    pr_publication_labels_cli.add_options(p)
    p.add_argument("--branch", default=None, help="Override the generated feature branch name")
    p.add_argument(
        "--topic",
        default=None,
        help="Optional mini-task token folded into the generated default branch name",
    )
    p.add_argument(
        "--repo",
        default=None,
        help="Target repo 'owner/name' for the PR (default: the worktree repo)",
    )
    p.add_argument(
        "--from-branch",
        default=None,
        dest="from_branch",
        help="Open the PR on --repo from a branch ALREADY PUSHED there by "
        "some other process (a container, another host, ...) -- skips the "
        "local squash/push machinery entirely (no local checkout of --repo "
        "needed). Auto-journals a pr-kind claim on THIS worktree. Only valid "
        "with --repo naming a different, registered repo.",
    )
    p.add_argument(
        "--new",
        action="store_true",
        help="Force a brand-new PR (fresh branch) even if a live PR is open",
    )
    p.add_argument("--source-workspace",
                   help="Exact reachable delegated Git root for --from-branch checks")
    p.add_argument("--expected-head",
                   help="Full reviewed source commit for --source-workspace")
    p.add_argument(
        "--body",
        default=None,
        help="PR body text (the repo may append source attribution "
        "when pr.source_attribution is enabled)",
    )
    p.add_argument(
        "--body-file", default=None, dest="body_file", help="Read the PR body from a file"
    )
    p.add_argument(
        "--no-open",
        action="store_true",
        dest="no_open",
        help="Push the branch only; do not auto-open the PR via the provider",
    )
    p.add_argument(
        "--draft",
        action="store_true",
        help="Open the PR as a native DRAFT (not yet ready for "
        "review). 'pr-ready' moves it out of draft. Lets you "
        "iterate on the open PR before requesting review.",
    )
    p.add_argument(
        "--hold",
        action="store_true",
        dest="hold",
        help="Deprecated alias for --draft (the old do-not-merge "
        "label hold is retired in favour of native draft state).",
    )
    p.add_argument(
        "--no-attribution",
        action="store_true",
        dest="no_attribution",
        help="Omit source-worktree attribution even when the repo enables pr.source_attribution",
    )
    p.add_argument(
        "--confirm-fork",
        action="store_true",
        dest="confirm_fork",
        help="Confirm setting up + publishing through a personal fork, when "
        "this repo's resolved role requires it (pr.fork/pr.roles). Without "
        "this flag, create-pr stops and asks for confirmation instead of "
        "forking/pushing anywhere.",
    )
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--json", action="store_true", help="JSON output mode (stdout is JSON only)")
    p.add_argument("--config", default=None)

    p = sub.add_parser(
        "attribution-audit",
        help="Flag this repo's pr.head_pattern for the branch-name leak class "
        "(config-only; does not touch git or a provider)",
    )
    p.add_argument("--json", action="store_true", help="JSON output mode")
    p.add_argument("--config", default=None)

    p = sub.add_parser(
        "mark-complete",
        help=argparse.SUPPRESS,
    )
    p.add_argument("worktree_id", nargs="?", default=None)
    p.add_argument("--title", default=None)
    p.add_argument("--title-only", action="store_true")


def _sweep_orphans_on_exit() -> None:
    core = _core()
    try:
        payload = core.reap_orphan_mux_sessions()
        reaped = payload.get("reaped") or []
        if reaped:
            output.ok(f"Reaped {len(reaped)} idle orphan mux session(s): {', '.join(reaped)}")
    except Exception:
        pass
    try:
        core._sweep_managed_on_exit()
    except Exception:
        pass
    try:
        core._sweep_launcher_shells_on_exit()
    except Exception:
        pass
    try:
        core._sweep_finished_sessions_on_cadence()
    except Exception:
        pass


def _invoke_post_exit_sweep() -> None:
    """Honor ``__main__`` monkeypatch seams without recursing through our re-export."""
    core = _core()
    sweep = getattr(core, "_sweep_orphans_on_exit", None)
    if sweep is _sweep_orphans_on_exit or sweep is None:
        _sweep_orphans_on_exit()
        return
    sweep()


def cmd_post_exit(args: argparse.Namespace) -> int:
    config = cfg.load_config()
    worktree_id = worktree_identity._infer_worktree_id(args.worktree_id, config)
    if not worktree_id:
        output.err(
            "Could not determine worktree ID. Pass it explicitly or run from inside a worktree."
        )
        return 1
    worktree_id = worktree_identity._resolve_worktree_id(worktree_id)

    yaml_path = cfg.tracking_dir() / f"{worktree_id}.yaml"
    if not yaml_path.exists():
        output.warn(f"No tracking record for {worktree_id} -- skipping post-exit.")
        from . import checkout_hydration_auto

        checkout_hydration_auto.run_housekeeping()
        _invoke_post_exit_sweep()
        return 0

    try:
        record = tracking.load_record(yaml_path)
    except Exception as e:
        output.err(f"Failed to load record {worktree_id}: {e}")
        return 1

    from . import checkout_hydration_auto

    if record.status == "finalized":
        output.ok(f"Worktree {worktree_id} already finalized.")
        rc = 0
        checkout_hydration_auto.run_housekeeping()
    else:
        rc = _post_exit_gate(record, config)
        checkout_hydration_auto.after_post_exit(worktree_id, config)

    _invoke_post_exit_sweep()
    return rc


def _post_exit_gate(record: tracking.WorktreeRecord, config: cfg.Config) -> int:
    worktree_id = record.worktree_id

    if record.status in ("complete", "pushed"):
        print(f"Session {worktree_id} ready for finalization -- validating...")
        success = fin.validate_and_finalize(worktree_id, config)
        if success:
            return 0
        output.err(
            f"Finalization failed for {worktree_id}. Run 'agent-worktrees finalize' to retry."
        )
        return 1

    if record.status == "orphaned":
        output.warn(
            f"Session {worktree_id} is orphaned (previous push failed). "
            f"Run 'agent-worktrees push-changes' to retry pushing, "
            f"then 'agent-worktrees finalize' to clean up."
        )
        return 0

    print(f"Session {worktree_id} is still active (not pushed/completed). Skipping finalization.")
    return 0


def _explain_landing(worktree_id: str, config: cfg.Config, use_json: bool) -> int:
    """``finalize --explain-landing``: what finalize would test, read-only."""
    from . import finalize_landing
    try:
        record = tracking.load_record(cfg.tracking_dir() / f"{worktree_id}.yaml")
    except Exception as exc:
        msg = f"No readable tracking record for '{worktree_id}': {exc}"
        if use_json:
            return output._json_error(msg)
        output.err(msg)
        return 1
    repo = config.default_repo
    worktree_path = tracking.resolve_worktree_path(worktree_id, repo.worktree_root)
    report = finalize_landing.explain(record, repo, worktree_path, repo.anchor)
    if use_json:
        output._json_output(report)
        return 0
    created = f" (created from {report['created_from'][:10]})" if report["created_from"] else ""
    print(f"Content: {report['content_ref']}{created}")
    missing = f"  (not fetched: {', '.join(report['missing_bases'])})" if report["missing_bases"] else ""
    print(f"Bases: {', '.join(report['bases'])}{missing}")
    for check in report["checks"]:
        verdicts = ", ".join(f"{k} {({True: 'yes', False: 'no'}).get(check[k], '-')}"
                             for k in ("ancestor", "cherry", "squash", "blobs"))
        print(f"  {check['upstream']}: {'landed' if check['landed'] else 'not landed'} ({verdicts})")
    pr = report["pr"]
    if pr:
        print(f"PR: #{pr['number']} {pr['state'] or '?'} head {(pr['head_sha'] or '?')[:10]}")
    verdict = {True: "landed -- finalize's content check passes",
               None: "undecided here -- the PR isn't confirmed merged; finalize's mode checks decide"}
    print(f"Verdict: {verdict.get(report['landed']) or report['message']}")
    return 0


def cmd_finalize(args: argparse.Namespace) -> int:
    dispatch = tuple(getattr(args, name, None) for name in (
        "dispatch_task_id", "dispatch_reservation_key", "dispatch_native_id",
    ))
    if any(value is not None for value in dispatch):
        if any(value is None for value in dispatch) or any(getattr(args, name, None) for name in (
            "worktree_id", "worktree_id_flag", "config", "dry_run", "abandon",
            "handoff_to", "force_open_pr", "explain_landing",
            "recover_retired_owner", "retain_checkout",
        )):
            return output._json_error(
                "Dispatch closeout requires task, reservation and native IDs without finalize overrides", 2,
            )
        from . import dispatch_worker_closeout
        return dispatch_worker_closeout.main([
            "--task-id", str(dispatch[0]), "--reservation-key", str(dispatch[1]), "--native-id", str(dispatch[2]),
        ])
    use_json = getattr(args, "json", False)
    ctx = output.stdout_to_stderr() if use_json else None
    if ctx is not None:
        ctx.__enter__()

    try:
        try:
            config = cfg.load_config(Path(args.config) if args.config else None)
        except Exception as e:
            if use_json:
                return output._json_error(str(e))
            raise
        positional_id = getattr(args, "worktree_id", None)
        flagged_id = getattr(args, "worktree_id_flag", None)
        if positional_id and flagged_id and positional_id != flagged_id:
            msg = "Conflicting worktree IDs: positional worktree-id and --worktree-id must match."
            if use_json:
                return output._json_error(msg, 2)
            output.err(msg)
            return 2
        worktree_id = worktree_identity._infer_worktree_id(flagged_id or positional_id, config)
        if not worktree_id:
            msg = (
                "Could not determine worktree ID. Pass it explicitly "
                "or run from inside a worktree."
            )
            if use_json:
                return output._json_error(msg)
            output.err(msg)
            return 1
        worktree_id = worktree_identity._resolve_worktree_id(worktree_id)
        if getattr(args, "explain_landing", False):
            if getattr(args, "recover_retired_owner", None) is not None:
                message = "Retired-owner recovery cannot be combined with --explain-landing"
                return output._json_error(message, 2) if use_json else _refuse(message, 2)
            return _explain_landing(worktree_id, config, use_json)
        abandon = getattr(args, "abandon", False)
        handoff_to = (getattr(args, "handoff_to", None) or "").strip()
        if abandon and not handoff_to:
            msg = (
                "--abandon requires --handoff-to <recipient-or-flow>. "
                "The creating agent owns cleanup unless the operator explicitly "
                "directed an affirmative handoff."
            )
            if use_json:
                return output._json_error(msg, 2)
            output.err(msg)
            return 2
        if handoff_to and not abandon:
            msg = "--handoff-to is valid only with --abandon"
            if use_json:
                return output._json_error(msg, 2)
            output.err(msg)
            return 2
        from . import retired_owner_finalization
        from .execution_spaces import ExecutionSpaceError

        recovery_owner = getattr(args, "recover_retired_owner", None)
        if recovery_owner is not None and (abandon or getattr(args, "force_open_pr", False)):
            message = "Retired-owner recovery cannot be combined with finalization overrides"
            return output._json_error(message, 2) if use_json else _refuse(message, 2)
        try:
            with retired_owner_finalization.scope(worktree_id, config, recovery_owner):
                success = fin.validate_and_finalize(
                    worktree_id,
                    config,
                    dry_run=args.dry_run,
                    abandon=abandon,
                    handoff_to=handoff_to or None,
                    force_open_pr=getattr(args, "force_open_pr", False),
                    retain_checkout=getattr(args, "retain_checkout", False),
                )
        except (ExecutionSpaceError, OSError, ValueError, KeyError, TimeoutError, yaml.YAMLError) as exc:
            if recovery_owner is None:
                raise
            message = f"Retired-owner finalization refused: {exc}"
            return output._json_error(message) if use_json else _refuse(message, 1)

        if use_json:
            yaml_path = cfg.tracking_dir() / f"{worktree_id}.yaml"
            final_status = "finalized"
            if yaml_path.exists():
                try:
                    rec = tracking.load_record(yaml_path)
                    final_status = rec.status
                except Exception:
                    pass
            output._json_output(
                {
                    "worktree_id": worktree_id,
                    "success": success,
                    "status": final_status,
                }
            )

        return 0 if success else 1
    finally:
        if ctx is not None:
            ctx.__exit__(None, None, None)


def cmd_push_changes(args: argparse.Namespace) -> int:
    use_json = getattr(args, "json", False)
    ctx = output.stdout_to_stderr() if use_json else None
    if ctx is not None:
        ctx.__enter__()

    try:
        recovery_reason = getattr(args, "break_glass_reason", None)
        confirmation = getattr(args, "confirm_break_glass", None)
        explicit_rewrite = getattr(args, "rewrite_pr", False) or recovery_reason is not None
        if (confirmation is not None and recovery_reason is None) or (
            recovery_reason is not None and (
                getattr(args, "title_only", False) or getattr(args, "title", None)
                or getattr(args, "allow_unsquashed", False)
            )
        ):
            message = "Recovery confirmation requires a reason and cannot be combined with title/squash options."
            return output._json_error(message) if use_json else _refuse(message, 2)
        try:
            config = cfg.load_config(Path(args.config) if args.config else None)
        except Exception as e:
            if use_json:
                return output._json_error(str(e))
            raise
        worktree_id = worktree_identity._infer_worktree_id(args.worktree_id, config)
        if not worktree_id:
            msg = (
                "Could not determine worktree ID. Pass it explicitly "
                "or run from inside a worktree."
            )
            if use_json:
                return output._json_error(msg)
            output.err(msg)
            return 1
        if explicit_rewrite:
            worktree_id = worktree_identity._resolve_worktree_id(worktree_id, project=config.repo_name)
        else:
            worktree_id = worktree_identity._resolve_worktree_id(worktree_id)

        if getattr(args, "title_only", False):
            try:
                tracking.normalize_asserted_title(args.title)
            except ValueError as error:
                return output._json_error(str(error)) if use_json else _refuse(str(error), 1)
            yaml_path = (cfg.tracking_dir(config.repo_name) if getattr(args, "rewrite_pr", False) else cfg.tracking_dir()) / f"{worktree_id}.yaml"
            if not yaml_path.exists():
                output.err(f"Tracking file not found for {worktree_id}")
                return 1
            if args.title:
                with tracking._RecordLock(yaml_path):
                    record = tracking.load_record(yaml_path)
                    tracking.set_disposition(
                        record, title=args.title, save=False, tracking_path=yaml_path.parent,
                    )
                    tracking.save_record(record)
                print(f"[OK] Worktree {worktree_id} title updated: {record.title}")
            else:
                output.err("--title-only requires --title")
                return 1
            return 0

        pr_break_glass.last_preview.set(None)
        try:
            success = fin.push_changes(
                worktree_id,
                config,
                title=args.title,
                dry_run=args.dry_run,
                allow_unsquashed=getattr(args, "allow_unsquashed", False),
                rewrite_pr=getattr(args, "rewrite_pr", False),
                break_glass_reason=recovery_reason,
                confirm_break_glass=confirmation,
                publication_origin=getattr(args, "publication_origin", None),
                publication_labels=tuple(getattr(args, "publication_label", ())),
            )
        except pr_break_glass.ConfirmationRequired as exc:
            if use_json:
                output._json_output({"success": False, "worktree_id": worktree_id, **exc.preview})
            else:
                output.err(str(exc))
                print(json.dumps(exc.preview, sort_keys=True, indent=2))
            return 2
        except ValueError as exc:
            return output._json_error(str(exc)) if use_json else _refuse(str(exc), 1)

        reminder = context_cli._pr_reminder_for(
            config,
            "push-changes",
            ok=bool(success),
        )
        if use_json:
            yaml_path = (cfg.tracking_dir(config.repo_name) if explicit_rewrite else cfg.tracking_dir()) / f"{worktree_id}.yaml"
            final_status = "pushed"
            if yaml_path.exists():
                try:
                    rec = tracking.load_record(yaml_path)
                    final_status = rec.status
                except Exception:
                    pass
            out = {
                "worktree_id": worktree_id,
                "success": success,
                "status": final_status,
            }
            from .pr_publication_labels import last_result
            if success and last_result.get() is not None:
                out["publication_labels"] = last_result.get()
            if success and args.dry_run and recovery_reason is not None:
                preview = pr_break_glass.last_preview.get()
                if preview is not None:
                    out["recovery_preview"] = preview
            if reminder is not None:
                out["reminder"] = reminder.as_dict()
            output._json_output(out)
        elif reminder is not None:
            print(reminder.text(), file=sys.stderr)

        return 0 if success else 1
    finally:
        if ctx is not None:
            ctx.__exit__(None, None, None)


def cmd_create_pr(args: argparse.Namespace) -> int:
    use_json = getattr(args, "json", False)
    ctx = output.stdout_to_stderr() if use_json else None
    if ctx is not None:
        ctx.__enter__()

    try:
        try:
            if getattr(args, "repo", None) and getattr(args, "from_branch", None):
                from .pr_author_cli import load_author_config
                config = load_author_config(args.config, args.repo, claimant=True)
            else:
                config = cfg.load_config(Path(args.config) if args.config else None)
        except Exception as e:
            if use_json:
                return output._json_error(str(e))
            raise

        if not getattr(args, "worktree_id", None):
            # Owning project is always the CWD -- the claimant responsible
            # for this PR's lifetime. An explicit --worktree-id (operating
            # on a named worktree without cd-ing into it) is its own
            # sanctioned pattern and is not re-validated against CWD here;
            # this only closes the "CWD traces to no worktree at all" gap
            # for the common (no --worktree-id) invocation.
            from . import pr_cli as _pr_cli

            _claimant_id, claimant_error = _pr_cli.require_claimant_worktree("create-pr")
            if claimant_error:
                return output._json_error(claimant_error) if use_json else _refuse(claimant_error, 2)

        worktree_id = worktree_identity._infer_worktree_id(args.worktree_id, config)
        if not worktree_id:
            msg = (
                "Could not determine worktree ID. Pass it explicitly "
                "or run from inside a worktree."
            )
            if use_json:
                return output._json_error(msg)
            output.err(msg)
            return 1
        worktree_id = worktree_identity._resolve_worktree_id(worktree_id)

        target_repo_arg = getattr(args, "repo", None)
        from_branch = getattr(args, "from_branch", None)

        body = getattr(args, "body", None)
        body_file = getattr(args, "body_file", None)
        if body_file:
            try:
                body = Path(body_file).read_bytes().decode("utf-8")
            except (OSError, UnicodeError) as e:
                msg = f"Could not read --body-file '{body_file}': {e}"
                return output._json_error(msg) if use_json else _refuse(msg, 1)

        resolution = None
        if target_repo_arg:
            from . import pr_config as _pr_config

            resolution = _pr_config.resolve_repo_config_for_slug(config, target_repo_arg)

        is_foreign_from_branch = bool(
            from_branch and resolution is not None and resolution.resolved
            and not resolution.same_as_active
        )
        if not is_foreign_from_branch and (
            getattr(args, "source_workspace", None) or getattr(args, "expected_head", None)
        ):
            msg = "Delegated source inputs require --repo and foreign --from-branch."
            return output._json_error(msg) if use_json else _refuse(msg, 2)
        if from_branch and not is_foreign_from_branch:
            msg = (
                "create-pr: --from-branch requires --repo naming a "
                "different, registered repo (resolved and not this "
                "worktree's own active repo) -- it has no meaning for the "
                "local-checkout path. Pass --repo <owner/name> alongside "
                "it, or drop --from-branch to use the normal local path."
            )
            return output._json_error(msg) if use_json else _refuse(msg, 2)

        if is_foreign_from_branch:
            assert target_repo_arg and from_branch
            if getattr(args, "dry_run", False) or getattr(args, "no_open", False):
                msg = (
                    "create-pr: --from-branch opens a real PR immediately "
                    "(there is no local squash/push step to preview or "
                    "skip) -- --dry-run and --no-open are not meaningful "
                    "with it."
                )
                return output._json_error(msg) if use_json else _refuse(msg, 2)
            title = (args.title or "").strip()
            if not title:
                msg = (
                    "create-pr: --from-branch has no local commit history "
                    "to derive a title from (unlike the local path) -- "
                    "pass a non-blank --title explicitly."
                )
                return output._json_error(msg) if use_json else _refuse(msg, 2)

            from . import pr_foreign_create

            result = pr_foreign_create.create_foreign_pr_from_branch(
                worktree_id, config,
                target_repo=target_repo_arg, from_branch=from_branch,
                title=title, body=body or "",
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
                    output.err(result["error"])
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
                _warn_publication_labels(result)
                output.ok(
                    f"{verb} PR #{result.get('number')} via foreign-repo "
                    f"create: {result.get('url', '')}"
                )
                print(
                    f"  head/base: {result.get('head')} -> {result.get('base')}"
                )
                if result.get("pr_label_error"):
                    output.warn(
                        f"PR opened, but a label did not apply: "
                        f"{result['pr_label_error']}. Re-apply the label(s) "
                        f"via the provider."
                    )
                if not result.get("claimed"):
                    output.warn(result.get("claim_warning", "PR not claimed."))
            return 0

        if resolution is not None and resolution.resolved and not resolution.same_as_active:
            msg = (
                f"create-pr: --repo {target_repo_arg!r} names a different, "
                f"also-registered repo than this worktree's own "
                f"({config.repo_name!r}) -- create-pr pushes commits from "
                "THIS worktree's own local checkout, which is not a "
                f"checkout of {target_repo_arg!r}. Options: (1) pass "
                f"--from-branch <branch> if that branch is ALREADY PUSHED "
                f"to {target_repo_arg!r} by some other process (skips the "
                "local checkout entirely, auto-claims the PR onto THIS "
                f"worktree), (2) create a worktree of {target_repo_arg!r} "
                "itself and run create-pr from there, or (3) use "
                f"`agent-pull-requests create --repo {target_repo_arg} "
                "--head <branch> --title ...` instead -- that plugin is "
                "built for exactly this (no local checkout required). "
                "Do not fall back to gh/az repos/git directly."
            )
            return output._json_error(msg) if use_json else _refuse(msg, 2)

        try:
            result = pr_ops.create_pr(
                worktree_id,
                config,
                title=args.title,
                branch=args.branch,
                topic=getattr(args, "topic", None),
                target_repo=getattr(args, "repo", None),
                new=getattr(args, "new", False),
                body=body,
                open_pr=(False if getattr(args, "no_open", False) else None),
                hold=getattr(args, "hold", False),
                draft=getattr(args, "draft", False),
                attribution=(False if getattr(args, "no_attribution", False) else None),
                dry_run=args.dry_run,
                confirm_fork=getattr(args, "confirm_fork", False),
                publication_origin=getattr(args, "publication_origin", None),
                publication_labels=tuple(getattr(args, "publication_label", ())),
            )
        except (codename_tracking.CodenameAttributionPolicyError, TimeoutError, ValueError) as e:
            msg = str(e)
            return output._json_error(msg) if use_json else _refuse(msg, 1)

        if result.get("success") and result.get("pr_existing"):
            from . import auto_attribution as _aa
            _aa.sync_reused_pr_metadata(
                config, result, args=args, title=getattr(args, "title", None), body=body, warn=output.warn
            )

        reminder_flow = None
        if result.get("viewer_permission"):
            from . import pr_config

            reminder_prcfg = cfg.resolve_role_pr_config(
                config.default_repo.pr,
                result["viewer_permission"],
            )
            reminder_flow = pr_config._profile_for_pr_config(reminder_prcfg)
        # "created" only when a PR was actually opened: a pushed branch with no PR
        # (--no-open, a dry run, or a provider refusal) has nothing to merge yet.
        opened = bool(result.get("pr_opened"))
        why_not = ("" if opened or result.get("dry_run") else
                   f"the provider refused: {result['pr_open_error']}" if result.get("pr_open_error") else
                   f"the branch was pushed ({result['pr_open_skipped']})" if result.get("pr_open_skipped") else
                   "the branch was pushed")
        reminder = context_cli._pr_reminder_for(
            config,
            "create-pr",
            state=(("created" if opened else "dry-run" if result.get("dry_run") else "pushed")
                   if result.get("success") else ""),
            ok=bool(result.get("success")),
            reason=(why_not if result.get("success") else result.get("error", "")),
            flow=reminder_flow,
        )
        if reminder is not None:
            result["reminder"] = reminder.as_dict()
        if result.get("pr_opened") and result.get("url"):
            from . import job_orchestration_cli

            job_orchestration_cli.record_emergent_pr(
                result, fallback_repo=config.default_repo.pr.repository or ""
            )
            result["pr"] = {
                "ref": result.get("url"),
                "url": result.get("url"),
                "number": result.get("number"),
                "provider": result.get("provider"),
            }
        if use_json:
            output._json_output(result)
        elif result.get("success"):
            _warn_publication_labels(result)
            branch = result.get("branch", "")
            remote = result.get("remote", "")
            provider = result.get("provider", "")
            output.ok(f"Dry run: would push feature branch '{branch}' to {remote}." if result.get("dry_run")
                      else f"Feature branch '{branch}' pushed to {remote}.")
            if result.get("history_action"):
                output.ok(str(result["history_action"]))
            if result.get("topic_note"):
                output.warn(result["topic_note"])
            print(
                f"  base: {result.get('base_sha', '')[:10]}  "
                f"head: {result.get('head_sha', '')[:10]}"
            )
            if result.get("pr_opened"):
                output.ok(
                    f"PR #{result.get('number')} is already open via '{provider}': {result.get('url')}"
                    if result.get("pr_existing") else
                    f"Opened PR #{result.get('number')} via '{provider}': {result.get('url')}"
                )
                if result.get("draft"):
                    output.warn(
                        f"PR #{result.get('number')} opened as a DRAFT "
                        f"(not yet ready for review). Run "
                        f"'agent-worktrees pr-ready' to move it out of draft."
                    )
                if result.get("pr_label_error"):
                    output.warn(
                        f"PR opened, but a label did not apply: "
                        f"{result.get('pr_label_error')}. Re-apply the label(s) "
                        f"via the '{provider}' provider."
                    )
                if result.get("self_merge_note"):
                    output.ok(result["self_merge_note"])
            elif result.get("pr_open_error"):
                output.warn(f"Branch pushed, but auto-open failed: {result.get('pr_open_error')}")
                print(
                    f"Open the PR via the '{provider}' provider, then record it:\n"
                    f"  agent-worktrees set-pr {worktree_id} --url <URL> --number <N>"
                )
            elif not result.get("dry_run"):  # a dry run pushed nothing: no branch to open from
                print(
                    f"Next: delegate PR creation to the '{provider}' provider, "
                    f"then record it with:\n"
                    f"  agent-worktrees set-pr {worktree_id} --url <URL> --number <N>"
                )
        elif result.get("needs_confirmation"):
            output.warn(result.get("message", "Confirmation needed before continuing."))
        else:
            output.err(result.get("error", "create-pr failed."))

        if not use_json and reminder is not None:
            print(reminder.text(), file=sys.stderr)
        return 0 if result.get("success") else 1
    finally:
        if ctx is not None:
            ctx.__exit__(None, None, None)


def cmd_attribution_audit(args: argparse.Namespace) -> int:
    use_json = getattr(args, "json", False)
    try:
        config = cfg.load_config(Path(args.config) if args.config else None)
    except Exception as e:
        return output._json_error(str(e)) if use_json else _refuse(str(e), 1)
    findings = pr_ops.audit_attribution_risk(config)
    if use_json:
        output._json_output({"success": True, "findings": findings})
        return 0
    if not findings:
        output.ok("No branch-name leak-class risk found in this repo's PR config.")
        return 0
    for finding in findings:
        output.warn(finding)
    return 1


def cmd_mark_complete(args: argparse.Namespace) -> int:
    try:
        full_title = tracking.normalize_asserted_title(args.title)
    except ValueError as error:
        output.err(str(error))
        return 1
    config = cfg.load_config()
    worktree_id = worktree_identity._infer_worktree_id(args.worktree_id, config)

    if not worktree_id:
        output.err(
            "Could not determine worktree ID. Pass it explicitly or run from inside a worktree."
        )
        return 1
    worktree_id = worktree_identity._resolve_worktree_id(worktree_id)

    yaml_path = cfg.tracking_dir() / f"{worktree_id}.yaml"

    if not yaml_path.exists():
        output.warn(f"Tracking file not found at {yaml_path}")
        print("Creating minimal tracking file...")
        record = tracking.WorktreeRecord(
            worktree_id=worktree_id,
            branch=git_ops.get_current_branch("."),
            worktree_path=str(Path.cwd()),
            repo=cfg.project_name(),
            machine="",
            platform="",
            started_at=datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            last_resumed_at=datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            resume_count=0,
            title=full_title,
            title_asserted=full_title is not None,
            status="active" if args.title_only else "complete",
            completed_at=None if args.title_only else datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
            creation_nonce=secrets.token_hex(8),
        )
        if args.title:
            tracking.set_disposition(
                record, title=args.title, save=False, tracking_path=yaml_path.parent,
            )
        tracking.save_record(record, yaml_path)
    else:
        if (not args.title_only) or args.title:
            with tracking._RecordLock(yaml_path):
                record = tracking.load_record(yaml_path)
                if args.title:
                    tracking.set_disposition(
                        record, title=args.title, save=False, tracking_path=yaml_path.parent,
                    )
                if not args.title_only:
                    tracking.update_status(record, "complete", save=False)
                tracking.save_record(record)

    if args.title_only:
        print(f"[OK] Worktree {worktree_id} title updated: {full_title}")
        return 0

    msg = f"[OK] Worktree {worktree_id} marked complete (status flag only)."
    if args.title:
        msg += f" Title: {full_title}"
    print(msg)
    print(
        "NOTE: This only sets the tracking flag. Content has NOT been pushed. "
        "For normal sign-off, use 'agent-worktrees push-changes' + "
        "'agent-worktrees finalize' instead."
    )
    return 0
