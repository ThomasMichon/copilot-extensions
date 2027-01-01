"""Parser registration for the supervise CLI family."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from typing import Any

from .loop_commands import _resolve_cli_module
from .registrations import RegistrationKind


def register_supervise_commands(
    sub: Any, *, handler: Callable[..., int] | None = None, reservations: bool = True,
) -> None:
    if handler is None:
        handler = _resolve_cli_module()._cmd_supervise
    p = sub.add_parser(
        "supervise",
        help="embody spawn supervisor: turn queued (label-gated) tasks into host embody autopilots, exactly once each, via atomic spawn reservations",
    )
    supervise_scope = p.add_mutually_exclusive_group()
    supervise_scope.add_argument("--repo", help="lane to supervise (default: the calling repo)")
    supervise_scope.add_argument("--all-repos", action="store_true", help="supervise every lane (no repo scope)")
    p.add_argument("--label", action="append", help="only spawn queued tasks carrying this label (repeatable; opt-in gate)")
    p.add_argument("--reject-label", action="append", metavar="LABEL", help="never spawn a queued task carrying this label (repeatable)")
    p.add_argument("--max-concurrent", "--max-active-processes", dest="max_concurrent", type=int, default=1, help="pool-local cap on live/launching worker processes (default: 1)")
    p.add_argument("--max-attempts", type=int, default=3, help="dead-letter a task after this many failed spawn attempts (default: 3; 0 = retry forever)")
    p.add_argument("--label-max-attempts", action="append", metavar="LABEL=N", help="per-label override of --max-attempts (repeatable), e.g. --label-max-attempts code-review=3 so raising one label's bound doesn't revive another label's stale tasks (N=0 = retry forever for that label)")
    p.add_argument("--no-heartbeat", action="store_true", help="don't hold the lease of confirmed-alive embodied workers")
    p.add_argument("--writer-epoch", type=int, help="owner-selected committed writer epoch for a local headless v2 lane")
    p.add_argument("--embody-backend", choices=["headless", "cli", "script"], default="headless")
    p.add_argument("--headless-label", action="append", metavar="LABEL")
    p.add_argument("--cli-label", action="append", metavar="LABEL")
    p.add_argument("--script-label", action="append", metavar="LABEL")
    p.add_argument("--disposable-cli-label", action="append", metavar="LABEL")
    p.add_argument(
        "--idle-nudge-exempt-label",
        action="append",
        metavar="LABEL",
        help="never send the generic idle-confirm nudge to a task carrying this label (repeatable) -- for a task type that owns its own resume path (an in-process evaluator, or an external one driven entirely through this CLI), an idle STARTED task with no new activity is its correct resting state, not an unfinished turn",
    )
    p.add_argument(
        "--idle-nudge-interval",
        type=float,
        default=None,
        metavar="SECONDS",
        help="seconds between periodic idle re-check wakes (default: 60)",
    )
    p.add_argument(
        "--wake-filter-command",
        default=None,
        metavar="JSON",
        help="JSON command argv invoked before waking an idle task; receives task JSON on stdin and returns {\"wake\": bool, \"reason\": str, \"message\"?: str}",
    )
    p.add_argument("--no-pair", action="store_true")
    p.add_argument("--headless-agent", default="task-worker", metavar="AGENT", help="agent-bridge agent for headless bodies (default: task-worker); with --pool, '@host' targets the agent named after each selected pool host")
    p.add_argument("--charter", metavar="AGENT", help="optional .github/agents/<charter>.agent.md behavior overlay -- passed as Copilot's own --agent flag on the launched session, independent of the venue targeted by --headless-agent")
    p.add_argument("--model", default=None, metavar="MODEL", help="optional model override applied per spawned session (e.g. gpt-6.2-sol)")
    p.add_argument("--reasoning-effort", default=None, metavar="EFFORT", help="optional reasoning-effort override applied per spawned session (e.g. low|medium|high)")
    p.add_argument("--ci-repair-bindings", metavar="JSON", help="explicit allowed CI repair venue/charter/workspace selections")
    p.add_argument("--restricted-worker", metavar="JSON", help="trusted provider command and pinned dispatch-only container projection")
    p.add_argument("--ci-repair-admission-command", metavar="JSON", help="independent launch-time CI provenance/policy/auth admission argv")
    p.add_argument("--verify-timeout", type=int, default=0)
    p.add_argument("--interval", type=float, default=30.0)
    p.add_argument("--no-reactive", action="store_true")
    p.add_argument("--reactive-interval", type=float, default=2.0)
    p.add_argument("--supervisor-id", help=argparse.SUPPRESS)
    p.add_argument("--registration-machine", help=argparse.SUPPRESS)
    p.add_argument("--registration-env", help=argparse.SUPPRESS)
    p.add_argument("--once", action="store_true")
    p.add_argument("--pool")
    p.add_argument("--origin")
    p.add_argument("--placement-provider", metavar="JSON", help="fleet placement declaration {name, hosts}; the argv and timeout come from the host's trusted placement-providers.json")
    p.add_argument("--headless", action="store_true")
    p.add_argument("--evaluator", metavar="SPEC")
    p.add_argument("--evaluator-ref")
    p.set_defaults(func=handler)
    sup_sub = p.add_subparsers(dest="supervise_command")
    rp = sup_sub.add_parser("register", help="add a durable supervision registration and RETURN its handle (does not run the loop; the singleton supervisor runs it)")
    rp.add_argument("--kind", choices=sorted(RegistrationKind.DIRECT), default="supervised-lane")
    rp.add_argument("--id")
    rp.add_argument("--spec", metavar="JSON|@FILE")
    rp.add_argument("--machine")
    rp.add_argument("--env")
    rp.add_argument("--repo")
    rp.add_argument("--all-repos", action="store_true")
    rp.add_argument("--label", action="append")
    rp.add_argument("--max-concurrent", "--max-active-processes", dest="max_concurrent", type=int, default=1)
    rp.add_argument("--max-attempts", type=int, default=3)
    rp.add_argument("--label-max-attempts", action="append", metavar="LABEL=N")
    rp.add_argument("--embody-backend", choices=["headless", "cli", "script"], default="headless")
    rp.add_argument("--headless-label", action="append", metavar="LABEL")
    rp.add_argument("--cli-label", action="append", metavar="LABEL")
    rp.add_argument("--script-label", action="append", metavar="LABEL")
    rp.add_argument("--disposable-cli-label", action="append", metavar="LABEL")
    rp.add_argument("--idle-nudge-exempt-label", action="append", metavar="LABEL")
    rp.add_argument("--idle-nudge-interval", type=float, default=None, metavar="SECONDS")
    rp.add_argument("--wake-filter-command", default=None, metavar="JSON")
    rp.add_argument(
        "--steering-disallowed-label",
        action="append",
        metavar="LABEL",
        help="forbid a task carrying this label from posting a request_input steering card at all (repeatable) -- enforced coordinator-side; default is permissive, so name a label here only for a task type with no human to hand a card to (an evaluator-owned auto-reviewer, a batch log writer, an Adjudication Board worker)",
    )
    rp.add_argument("--headless-agent", metavar="AGENT")
    rp.add_argument("--restricted-worker", metavar="JSON")
    rp.add_argument("--charter", metavar="AGENT")
    rp.add_argument("--model", default=None, metavar="MODEL")
    rp.add_argument("--reasoning-effort", default=None, metavar="EFFORT")
    rp.add_argument("--evaluator", metavar="SPEC")
    rp.add_argument("--evaluator-ref")
    rp.add_argument("--interval", type=float, default=30.0)
    rp.add_argument("--ensure", action="store_true")
    rp.set_defaults(func=handler)
    rp = sup_sub.add_parser("status", help="query a registration by its handle")
    rp.add_argument("id")
    rp.set_defaults(func=handler)
    rp = sup_sub.add_parser("list", help="list registrations")
    rp.add_argument("--kind", choices=sorted(RegistrationKind.ALL))
    rp.add_argument("--machine")
    rp.add_argument("--env")
    rp.add_argument("--active", action="store_true")
    rp.set_defaults(func=handler)
    rp = sup_sub.add_parser("remove", help="remove a registration by its handle")
    rp.add_argument("id")
    rp.set_defaults(func=handler)
    rp = sup_sub.add_parser("serve", help="run the singleton supervisor daemon (foreground)")
    rp.add_argument(
        "--lane-writer-epoch", action="append", metavar="REGISTRATION=GENERATION",
        help="owner-selected writer epoch for a newly launched registered local V2 lane; does not retire live lanes",
    )
    rp.add_argument("--machine")
    rp.add_argument("--env")
    rp.add_argument("--interval", type=float, default=5.0)
    rp.add_argument("--once", action="store_true")
    rp.add_argument("--no-single-instance", action="store_true")
    rp.add_argument("--no-declared", action="store_true")
    rp.add_argument("--legacy-env", action="store_true")
    rp.add_argument("--source-candidate", help=argparse.SUPPRESS)
    rp.set_defaults(func=handler)
    rp = sup_sub.add_parser("daemon-status", help="show whether a supervisor daemon holds this (machine, env) scope and the registrations it would run")
    rp.add_argument("--machine")
    rp.add_argument("--env")
    rp.set_defaults(func=handler)
    op = sup_sub.add_parser("override", help="operator kill-switch: locally disable/enable one supervised unit")
    op_sub = op.add_subparsers(dest="override_command")
    od = op_sub.add_parser("disable", help="disable a supervised unit now")
    od.add_argument("id")
    od.add_argument("--reason")
    od.add_argument(
        "--machine",
        help=(
            "apply the override on this machine's own store instead of the "
            "local one, over SSH (the machine's SSH alias) -- the override "
            "store is per-machine, so a cross-machine toggle must genuinely "
            "run there"
        ),
    )
    od.set_defaults(func=handler)
    oe = op_sub.add_parser("enable", help="clear a unit's override")
    oe.add_argument("id")
    oe.add_argument(
        "--machine",
        help=(
            "clear the override on this machine's own store instead of the "
            "local one, over SSH (the machine's SSH alias)"
        ),
    )
    oe.set_defaults(func=handler)
    ol = op_sub.add_parser("list", help="list the current operator overrides")
    ol.set_defaults(func=handler)
    op.set_defaults(func=handler)
    if reservations:
        from .producers_cli import register_reservations_command

        register_reservations_command(sub)


def build_profile_parser() -> argparse.ArgumentParser:
    from .supervise_cli import _cmd_supervise

    parser = argparse.ArgumentParser(prog="agent-dispatch", allow_abbrev=False)
    parser.set_defaults(url=None, token=None, control_token=None, shared=False, local=False)
    register_supervise_commands(
        parser.add_subparsers(dest="command", required=True),
        handler=_cmd_supervise, reservations=False,
    )
    return parser


def parse_supervisor_arguments(arguments: Sequence[str]) -> argparse.Namespace:
    if list(arguments[:1]) == ["supervise"]:
        return build_profile_parser().parse_args(arguments)
    namespace: argparse.Namespace = _resolve_cli_module().build_parser().parse_args(arguments)
    return namespace
