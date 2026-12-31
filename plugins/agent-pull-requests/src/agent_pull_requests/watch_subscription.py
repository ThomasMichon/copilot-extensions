"""CLI registration adapter, negotiating opt-in callback protocol explicitly."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable
from typing import Any

from .watch_contract import ALL_TRANSITIONS, DEFAULT_UNTIL
from .watch_notification import (
    ACKNOWLEDGED_NOTIFICATIONS,
    LEGACY_CALLBACK_CWD,
    SUBSCRIBER_CWD,
    positive_seconds,
    validate_cwd,
    validate_notify,
)
from .watch_provider import (
    CONTINUOUS_NOTIFICATIONS,
    NATIVE_SNAPSHOTS,
    NATIVE_TARGET_MATCH,
    command_path,
    validate_expected_target_id,
)

NOTIFY_CONTEXT_CHOICES = ("caller", "legacy")


def add_subscribe_parser(
    subparsers: Any,
    *,
    repo_type: Callable[[str], str],
    handler: Callable[[argparse.Namespace], int],
) -> argparse.ArgumentParser:
    watch_subscribe: argparse.ArgumentParser = subparsers.add_parser(
        "subscribe",
        help="register interest in a PR; returns immediately (boots the daemon if needed)",
    )
    watch_subscribe.add_argument("--repo", required=True, type=repo_type)
    watch_subscribe.add_argument("--number", required=True, type=int)
    watch_subscribe.add_argument(
        "--subscriber-id", required=True, help="caller-chosen unique id for this registration"
    )
    watch_subscribe.add_argument(
        "--until",
        action="append",
        choices=ALL_TRANSITIONS,
        help="transition(s) to wake on (default: merged, closed); repeatable",
    )
    watch_subscribe.add_argument(
        "--timeout", type=float, default=None, help="also fire (timed_out) after this many seconds"
    )
    watch_subscribe.add_argument(
        "--acknowledged-notifications", action="store_true",
        help="opt in to durable at-least-once callbacks; exit 0 acknowledges the event",
    )
    watch_subscribe.add_argument(
        "--notify-timeout", type=float, default=None,
        help="acknowledged callback deadline in seconds (positive, at most 30; default: 30)",
    )
    watch_subscribe.add_argument(
        "--notify-context",
        choices=NOTIFY_CONTEXT_CHOICES,
        default=None,
        help="callback working-directory context (defaults to 'caller', which captures "
        "the invoking process's absolute cwd and requires subscriber_cwd/v1; "
        "continuous native subscriptions omit cwd by default until explicitly migrated; "
        "'legacy' omits cwd and is suitable only for cwd-independent callbacks)",
    )
    watch_subscribe.add_argument(
        "--notify-argv",
        nargs="+",
        metavar="ARGV",
        help="command to run (no agent-pull-requests-specific meaning; the "
        "fired event is passed as JSON on its stdin) when this fires -- "
        "use an idempotent consumer when opting into acknowledged notifications",
    )
    watch_subscribe.add_argument(
        "--notify-stdin", action="store_true",
        help="read a bounded notify JSON specification from stdin (supports option-looking argv)",
    )
    watch_subscribe.add_argument("--json", action="store_true")
    watch_subscribe.add_argument(
        "--worktrees-command",
        help="absolute attributable command for native configured snapshots",
    )
    watch_subscribe.add_argument(
        "--continuous", action="store_true",
        help="retain native acknowledged subscription through terminal delivery",
    )
    watch_subscribe.add_argument(
        "--expected-target-id",
        help="refuse registration unless the native target_id matches (native_target_match/v1)",
    )
    watch_subscribe.set_defaults(handler=handler)
    return watch_subscribe


def add_qualify_parser(
    subparsers: Any,
    *,
    repo_type: Callable[[str], str],
    handler: Callable[[argparse.Namespace], int],
) -> argparse.ArgumentParser:
    qualify_target: argparse.ArgumentParser = subparsers.add_parser(
        "qualify-target",
        help="compare a native PR target with the running watch owner; never registers or boots",
    )
    qualify_target.add_argument("--repo", required=True, type=repo_type)
    qualify_target.add_argument("--number", required=True, type=int)
    qualify_target.add_argument("--worktrees-command", required=True)
    qualify_target.add_argument("--expected-target-id", required=True)
    qualify_target.add_argument("--json", action="store_true")
    qualify_target.set_defaults(handler=handler)
    return qualify_target


def add_watch_parsers(
    subparsers: Any,
    *,
    repo_type: Callable[[str], str],
    subscribe_handler: Callable[[argparse.Namespace], int],
    unsubscribe_handler: Callable[[argparse.Namespace], int],
    qualify_handler: Callable[[argparse.Namespace], int],
) -> None:
    add_subscribe_parser(subparsers, repo_type=repo_type, handler=subscribe_handler)
    watch_unsubscribe = subparsers.add_parser(
        "unsubscribe", help="cancel a registration or its pending delivery"
    )
    watch_unsubscribe.add_argument("--repo", required=True, type=repo_type)
    watch_unsubscribe.add_argument("--number", required=True, type=int)
    watch_unsubscribe.add_argument("--subscriber-id", required=True)
    watch_unsubscribe.add_argument("--registration-id", help="cancel only this exact registration")
    watch_unsubscribe.add_argument("--worktrees-command")
    watch_unsubscribe.add_argument("--json", action="store_true")
    watch_unsubscribe.set_defaults(handler=unsubscribe_handler)
    add_qualify_parser(subparsers, repo_type=repo_type, handler=qualify_handler)


def qualify(
    args: Any,
    request: Callable[[str, dict[str, Any]], dict[str, Any]],
) -> int:
    expected = ""
    try:
        command = command_path(args.worktrees_command)
        expected = validate_expected_target_id(args.expected_target_id)
        if args.number <= 0:
            raise ValueError("a positive PR number is required")
        health = request("health", {"repo": "", "number": 0})
        capabilities = health.get("capabilities") if isinstance(health, dict) else None
        if not isinstance(capabilities, list) or any(
            name not in capabilities for name in (NATIVE_SNAPSHOTS, NATIVE_TARGET_MATCH)
        ):
            raise ValueError("watch owner lacks native_target_match/v1")
        result = request("qualify_target", {
            "repo": args.repo, "number": args.number, "worktrees_command": command,
            "expected_target_id": expected,
        })
    except ValueError as exc:
        result = {"matched": False, "error": str(exc)}
    print(json.dumps(result, indent=2, sort_keys=True) if args.json else result)
    matched = (
        isinstance(result, dict) and result.get("matched") is True
        and result.get("target_id") == expected and result.get("protocol") == NATIVE_TARGET_MATCH
    )
    return 0 if matched else 1


def _registration_echo_valid(
    result: Any,
    *,
    acknowledged: bool,
    uses_callback_cwd: bool,
    captured_cwd: str | None,
) -> bool:
    if not isinstance(result, dict) or result.get("registered") is not True or "error" in result:
        return False
    if acknowledged and (
        result.get("notification_protocol") != ACKNOWLEDGED_NOTIFICATIONS
        or not isinstance(result.get("registration_id"), str)
        or not result["registration_id"].strip()
    ):
        return False
    if uses_callback_cwd:
        expected_protocol = (
            ACKNOWLEDGED_NOTIFICATIONS if acknowledged else LEGACY_CALLBACK_CWD
        )
        if (
            result.get("notification_protocol") != expected_protocol
            or result.get("callback_context_protocol") != SUBSCRIBER_CWD
            or result.get("callback_cwd") != captured_cwd
        ):
            return False
        if not acknowledged and "registration_id" in result:
            return False
    return True


def subscribe(
    args: Any,
    request: Callable[[str, dict[str, Any]], dict[str, Any]],
) -> int:
    notify: Any = {"argv": args.notify_argv} if args.notify_argv else {}
    acknowledged = bool(getattr(args, "acknowledged_notifications", False))
    callback_timeout = getattr(args, "notify_timeout", None)
    continuous = bool(getattr(args, "continuous", False))
    raw_notify_context = getattr(args, "notify_context", "legacy")
    notify_context = (
        ("legacy" if continuous else "caller")
        if raw_notify_context is None
        else raw_notify_context
    )
    try:
        if notify_context not in NOTIFY_CONTEXT_CHOICES:
            raise ValueError("notify context must be 'caller' or 'legacy'")
        if getattr(args, "notify_stdin", False):
            if args.notify_argv:
                raise ValueError("choose notify stdin or notify argv, not both")
            raw = sys.stdin.read(65_537)
            if len(raw.encode("utf-8")) > 65_536:
                raise ValueError("notify specification exceeds its size budget")
            try:
                notify = json.loads(raw)
            except ValueError:
                raise ValueError("notify stdin must contain one JSON object") from None
            if not isinstance(notify, dict):
                raise ValueError("notify stdin must contain one JSON object")
        if callback_timeout is not None:
            if not isinstance(notify, dict):
                raise ValueError("notify stdin must contain one JSON object")
            notify["timeout"] = callback_timeout
        uses_callback_cwd = (
            notify_context == "caller"
            and isinstance(notify, dict)
            and (acknowledged or notify.get("argv") is not None)
        )
        captured_cwd: str | None = None
        if uses_callback_cwd:
            try:
                captured_cwd = validate_cwd(os.getcwd(), require_existing=True)
            except OSError:
                raise ValueError("caller working directory is unavailable") from None
            if "cwd" in notify:
                supplied_cwd = validate_cwd(notify["cwd"])
                if supplied_cwd != captured_cwd:
                    raise ValueError("notify stdin cwd conflicts with captured caller cwd")
            notify = {**notify, "cwd": captured_cwd}
        notify = validate_notify(
            notify,
            acknowledged,
            callback_cwd=uses_callback_cwd,
            require_existing_cwd=uses_callback_cwd,
        )
        if args.timeout is not None:
            positive_seconds(args.timeout)
        payload: dict[str, Any] = {
            "repo": args.repo, "number": args.number, "subscriber_id": args.subscriber_id,
            "until": list(args.until or DEFAULT_UNTIL), "notify": notify, "timeout": args.timeout,
        }
        command = getattr(args, "worktrees_command", None)
        if command:
            payload["worktrees_command"] = command_path(command)
        expected_target = getattr(args, "expected_target_id", None)
        if expected_target is not None:
            if not command:
                raise ValueError("expected target identity requires a native worktrees command")
            payload["expected_target_id"] = validate_expected_target_id(expected_target)
        if continuous:
            if not command or not acknowledged:
                raise ValueError("continuous subscriptions require native acknowledged snapshots")
            payload["continuous"] = True
        if acknowledged or uses_callback_cwd or expected_target is not None:
            health = request("health", {"repo": "", "number": 0})
            raw_capabilities = health.get("capabilities") if isinstance(health, dict) else None
            capabilities = raw_capabilities if isinstance(raw_capabilities, list) else []
            if acknowledged and ACKNOWLEDGED_NOTIFICATIONS not in capabilities:
                raise ValueError("watch owner lacks acknowledged_notifications/v1")
            if acknowledged and command and NATIVE_SNAPSHOTS not in capabilities:
                raise ValueError("watch owner lacks native_snapshots/v1")
            if expected_target is not None and NATIVE_TARGET_MATCH not in capabilities:
                raise ValueError("watch owner lacks native_target_match/v1")
            if continuous and CONTINUOUS_NOTIFICATIONS not in capabilities:
                raise ValueError("watch owner lacks continuous_notifications/v1")
            if uses_callback_cwd and SUBSCRIBER_CWD not in capabilities:
                raise ValueError(
                    "watch owner lacks subscriber_cwd/v1; rerun with "
                    "--notify-context legacy only if the callback is cwd-independent"
                )
        if acknowledged:
            payload["notification_protocol"] = ACKNOWLEDGED_NOTIFICATIONS
        elif uses_callback_cwd:
            payload["notification_protocol"] = LEGACY_CALLBACK_CWD
        result = request("register", payload)
        is_definite_error = (
            isinstance(result, dict)
            and not result.get("registered")
            and isinstance(result.get("error"), str)
            and bool(result["error"].strip())
        )
        if (
            (acknowledged or uses_callback_cwd)
            and not is_definite_error
            and not _registration_echo_valid(
                result,
                acknowledged=acknowledged,
                uses_callback_cwd=uses_callback_cwd,
                captured_cwd=captured_cwd,
            )
        ):
            result = {
                "error": (
                    "ambiguous watch registration; reconcile subscription "
                    "before retry or fallback"
                ),
                "ambiguous_registration": True,
                "repo": args.repo, "number": args.number, "subscriber_id": args.subscriber_id,
            }
        if command and isinstance(result, dict) and result.get("registered") and (
            result.get("snapshot_protocol") != "agent-worktrees.pr-snapshot/v1"
            or (continuous and result.get("continuous") is not True)
            or (expected_target is not None and result.get("target_id") != expected_target)
        ):
            result = {
                "error": "ambiguous native registration; reconcile before retry",
                "ambiguous_registration": True,
            }
    except ValueError as exc:
        result = {"error": str(exc)}
    print(json.dumps(result, indent=2, sort_keys=True) if args.json else result)
    return 0 if isinstance(result, dict) and result.get("registered") is True else 1
