"""CLI verbs for worktree-level steering cards (`agent-dispatch worktree-steer ...`)."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

from .loop_commands import _resolve_cli_module


def _core() -> Any:
    return _resolve_cli_module()


def _parse_kv_fields(raw_fields: list[str] | None) -> dict[str, str] | None:
    parsed: dict[str, str] = {}
    for item in raw_fields or []:
        key, sep, value = item.partition("=")
        if not sep or not key.strip():
            print(
                f"agent-dispatch: --field must be key=value (got {item!r})",
                file=sys.stderr,
            )
            return None
        parsed[key.strip()] = value
    return parsed


def _emit_dry_run(
    action: str, worktree_id: str, repo: str, machine: str, payload: dict[str, Any]
) -> int:
    return int(
        _core()._emit(
            {
                "dry_run": True,
                "action": action,
                "worktree_id": worktree_id,
                "repo": repo,
                "machine": machine,
                "payload": payload,
            }
        )
    )


def _resolve_machine(args: argparse.Namespace) -> str | None:
    explicit = (getattr(args, "machine", None) or "").strip()
    if explicit:
        return explicit
    from . import identity

    resolved = identity.resolve_machine()
    if resolved and resolved.strip():
        return resolved.strip()
    print(
        "agent-dispatch: could not resolve machine identity; pass --machine <name>",
        file=sys.stderr,
    )
    return None


def _cmd_worktree_steer_post(args: argparse.Namespace) -> int:
    from . import steering

    machine = _resolve_machine(args)
    if machine is None:
        return 2
    try:
        fields = steering.parse_request_input(getattr(args, "request_input", None))
    except steering.SteeringError as exc:
        print(f"agent-dispatch: {exc}", file=sys.stderr)
        return 2
    body = args.body
    if body and body.startswith("@"):
        body = Path(body[1:]).expanduser().read_text(encoding="utf-8")
    card = steering.build_card(
        title=args.title,
        status=args.status,
        link=args.link,
        body=body,
        request_input=fields,
    )
    if getattr(args, "dry_run", False):
        return _emit_dry_run(
            "worktree-steer post",
            args.worktree_id,
            args.repo,
            machine,
            {
                "card": card,
                "posture": args.posture,
                "task_id": args.task_id,
                "sender": args.sender or "",
                "supersede": bool(args.supersede),
                "request_id": args.request_id,
            },
        )
    with _core()._client(args) as c:
        return int(
            _core()._emit(
                c.post_worktree_steer(
                    args.worktree_id,
                    repo=args.repo,
                    machine=machine,
                    card=card,
                    posture=args.posture,
                    task_id=args.task_id,
                    sender=args.sender or "",
                    supersede=bool(args.supersede),
                    request_id=args.request_id,
                )
            )
        )


def _cmd_worktree_steer_list(args: argparse.Namespace) -> int:
    with _core()._client(args) as c:
        return int(
            _core()._emit(
                c.list_worktree_steers(
                    status=args.status,
                    machine=args.machine,
                    repo=args.repo,
                    worktree_id=args.worktree_id,
                    limit=args.limit,
                )
            )
        )


def _cmd_worktree_steer_show(args: argparse.Namespace) -> int:
    machine = _resolve_machine(args)
    if machine is None:
        return 2
    with _core()._client(args) as c:
        return int(
            _core()._emit(
                c.get_worktree_steer(
                    args.worktree_id,
                    repo=args.repo,
                    machine=machine,
                    steer_id=args.steer_id,
                )
            )
        )


def _cmd_worktree_steer_draft_save(args: argparse.Namespace) -> int:
    machine = _resolve_machine(args)
    if machine is None:
        return 2
    fields = _parse_kv_fields(args.field)
    if fields is None:
        return 2
    if getattr(args, "dry_run", False):
        return _emit_dry_run(
            "worktree-steer draft-save",
            args.worktree_id,
            args.repo,
            machine,
            {
                "fields": fields,
                "expected_revision": args.expected_revision,
                "expected_draft_revision": args.expected_draft_revision,
            },
        )
    with _core()._client(args) as c:
        return int(
            _core()._emit(
                c.save_worktree_steer_draft(
                    args.worktree_id,
                    repo=args.repo,
                    machine=machine,
                    fields=fields,
                    expected_revision=args.expected_revision,
                    expected_draft_revision=args.expected_draft_revision,
                )
            )
        )


def _cmd_worktree_steer_draft_clear(args: argparse.Namespace) -> int:
    machine = _resolve_machine(args)
    if machine is None:
        return 2
    if getattr(args, "dry_run", False):
        return _emit_dry_run(
            "worktree-steer draft-clear",
            args.worktree_id,
            args.repo,
            machine,
            {
                "expected_revision": args.expected_revision,
                "expected_draft_revision": args.expected_draft_revision,
            },
        )
    with _core()._client(args) as c:
        return int(
            _core()._emit(
                c.clear_worktree_steer_draft(
                    args.worktree_id,
                    repo=args.repo,
                    machine=machine,
                    expected_revision=args.expected_revision,
                    expected_draft_revision=args.expected_draft_revision,
                )
            )
        )


def _cmd_worktree_steer_submit(args: argparse.Namespace) -> int:
    machine = _resolve_machine(args)
    if machine is None:
        return 2
    fields = _parse_kv_fields(args.field)
    if fields is None:
        return 2
    if getattr(args, "dry_run", False):
        return _emit_dry_run(
            "worktree-steer submit",
            args.worktree_id,
            args.repo,
            machine,
            {
                "fields": fields,
                "expected_revision": args.expected_revision,
                "sender": args.sender or "",
                "request_id": args.request_id,
                "wake": bool(args.wake),
            },
        )
    with _core()._client(args) as c:
        return int(
            _core()._emit(
                c.submit_worktree_steer(
                    args.worktree_id,
                    repo=args.repo,
                    machine=machine,
                    fields=fields,
                    expected_revision=args.expected_revision,
                    sender=args.sender or "",
                    request_id=args.request_id,
                    wake=bool(args.wake),
                )
            )
        )


def _cmd_worktree_steer_take(args: argparse.Namespace) -> int:
    machine = _resolve_machine(args)
    if machine is None:
        return 2
    exact = {}
    if args.steer_id is not None or args.expected_revision is not None:
        exact = {"steer_id": args.steer_id, "expected_revision": args.expected_revision}
        if not all((args.steer_id, args.expected_revision, args.request_id)):
            print("Exact take requires --steer-id, --expected-revision and --request-id.", file=sys.stderr)
            return 2
    if getattr(args, "dry_run", False):
        return _emit_dry_run(
            "worktree-steer take",
            args.worktree_id,
            args.repo,
            machine,
            {
                "consumer": args.consumer or "",
                "request_id": args.request_id,
                **exact,
            },
        )
    with _core()._client(args) as c:
        return int(
            _core()._emit(
                c.take_worktree_steer(
                    args.worktree_id,
                    repo=args.repo,
                    machine=machine,
                    consumer=args.consumer or "",
                    request_id=args.request_id,
                    **exact,
                )
            )
        )


def _cmd_worktree_steer_withdraw(args: argparse.Namespace) -> int:
    machine = _resolve_machine(args)
    if machine is None:
        return 2
    if getattr(args, "dry_run", False):
        return _emit_dry_run(
            "worktree-steer withdraw",
            args.worktree_id,
            args.repo,
            machine,
            {
                "expected_revision": args.expected_revision,
                "reason": args.reason or "",
                "request_id": args.request_id,
            },
        )
    with _core()._client(args) as c:
        return int(
            _core()._emit(
                c.withdraw_worktree_steer(
                    args.worktree_id,
                    repo=args.repo,
                    machine=machine,
                    expected_revision=args.expected_revision,
                    reason=args.reason or "",
                    request_id=args.request_id,
                )
            )
        )


def _add_dry_run_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-n",
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="preview the mutation payload without contacting or starting a coordinator",
    )


def register_worktree_steering_subcommands(sub: Any) -> None:
    """Attach the ``worktree-steer`` subcommand group to the CLI subparsers."""
    ws = sub.add_parser(
        "worktree-steer",
        help="post, inspect, draft, submit, consume, or withdraw worktree-level steering cards",
    )
    wsub = ws.add_subparsers(dest="worktree_steer_cmd", required=True)

    p = wsub.add_parser("post", help="post an active steering card to a worktree")
    p.add_argument("worktree_id")
    p.add_argument("--repo", required=True, help="canonical project/repository lane")
    p.add_argument("--title", required=True)
    p.add_argument("--status")
    p.add_argument("--link")
    p.add_argument("--body", help="Markdown context body or @path/to/file.md")
    p.add_argument("--request-input", dest="request_input", help="request_input field spec")
    p.add_argument(
        "--posture",
        choices=("suspended_idle", "background_working"),
        default="suspended_idle",
    )
    p.add_argument("--machine", default="")
    p.add_argument("--task-id", dest="task_id")
    p.add_argument("--sender", default="")
    p.add_argument("--supersede", action="store_true")
    p.add_argument("--request-id", dest="request_id", help="stable idempotency key for retries")
    _add_dry_run_flag(p)
    p.set_defaults(func=_cmd_worktree_steer_post)

    ls = wsub.add_parser("list", help="list worktree steering cards")
    ls.add_argument("--status", default="awaiting_steer")
    ls.add_argument("--machine")
    ls.add_argument("--repo")
    ls.add_argument("--worktree-id", dest="worktree_id")
    ls.add_argument("--limit", type=int, default=200)
    ls.set_defaults(func=_cmd_worktree_steer_list)

    sh = wsub.add_parser("show", help="show the active or latest steering card for a worktree")
    sh.add_argument("worktree_id")
    sh.add_argument("--repo", required=True, help="canonical project/repository lane")
    sh.add_argument("--machine", default="")
    sh.add_argument("--steer-id", dest="steer_id")
    sh.set_defaults(func=_cmd_worktree_steer_show)

    ds = wsub.add_parser("draft-save", help="save a CAS-fenced operator draft")
    ds.add_argument("worktree_id")
    ds.add_argument("--repo", required=True, help="canonical project/repository lane")
    ds.add_argument("--field", action="append", metavar="KEY=VALUE")
    ds.add_argument("--expected-revision", required=True)
    ds.add_argument("--expected-draft-revision", type=int, required=True)
    ds.add_argument("--machine", default="")
    _add_dry_run_flag(ds)
    ds.set_defaults(func=_cmd_worktree_steer_draft_save)

    dc = wsub.add_parser("draft-clear", help="clear a CAS-fenced operator draft")
    dc.add_argument("worktree_id")
    dc.add_argument("--repo", required=True, help="canonical project/repository lane")
    dc.add_argument("--expected-revision", required=True)
    dc.add_argument("--expected-draft-revision", type=int, required=True)
    dc.add_argument("--machine", default="")
    _add_dry_run_flag(dc)
    dc.set_defaults(func=_cmd_worktree_steer_draft_clear)

    sm = wsub.add_parser("submit", help="submit a CAS-fenced operator answer")
    sm.add_argument("worktree_id")
    sm.add_argument("--repo", required=True, help="canonical project/repository lane")
    sm.add_argument("--field", action="append", metavar="KEY=VALUE")
    sm.add_argument("--expected-revision", required=True)
    sm.add_argument("--machine", default="")
    sm.add_argument("--sender", default="")
    sm.add_argument("--request-id", dest="request_id")
    sm.add_argument("--no-wake", dest="wake", action="store_false")
    _add_dry_run_flag(sm)
    sm.set_defaults(func=_cmd_worktree_steer_submit, wake=True)

    tk = wsub.add_parser(
        "take", help="consume an answered steering response as the worktree agent"
    )
    tk.add_argument("worktree_id")
    tk.add_argument("--repo", required=True, help="canonical project/repository lane")
    tk.add_argument("--machine", default="")
    tk.add_argument("--consumer", default="")
    tk.add_argument("--request-id", dest="request_id", help="stable idempotency key for retries")
    tk.add_argument("--steer-id", help="consume this exact card, not the latest answer")
    tk.add_argument("--expected-revision", help="original answered card revision for an exact take")
    _add_dry_run_flag(tk)
    tk.set_defaults(func=_cmd_worktree_steer_take)

    wd = wsub.add_parser("withdraw", help="withdraw an active worktree steering card")
    wd.add_argument("worktree_id")
    wd.add_argument("--repo", required=True, help="canonical project/repository lane")
    wd.add_argument("--expected-revision", required=True)
    wd.add_argument("--machine", default="")
    wd.add_argument("--reason", default="")
    wd.add_argument("--request-id", dest="request_id", help="stable idempotency key for retries")
    _add_dry_run_flag(wd)
    wd.set_defaults(func=_cmd_worktree_steer_withdraw)
