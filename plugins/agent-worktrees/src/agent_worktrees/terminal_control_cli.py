"""CLI entry point for ``agent-worktrees terminal`` (``terminal-control-v1``)."""

from __future__ import annotations

import argparse
import math
from pathlib import Path
from typing import Any

from . import output, terminal_control


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent-worktrees terminal",
        description=(
            "Inspect and control live terminal tabs/panes via the resident "
            "status-monitor terminal-control-v1 API."
        ),
    )
    parser.add_argument(
        "--direct",
        action="store_true",
        help="Invoke the local terminal backend directly instead of routing through status-monitor",
    )
    parser.add_argument(
        "--driver",
        default=None,
        choices=("auto", *terminal_control.DRIVER_NAMES),
        help="Terminal driver for --direct mode (default: AGENT_WORKTREES_TERMINAL_DRIVER or auto)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=terminal_control.DEFAULT_COMMAND_TIMEOUT_S,
        help="Request timeout in seconds (default: 5.0)",
    )
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output")

    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_cap = sub.add_parser("capabilities", help="Report terminal backend availability and supported ops")
    p_cap.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_list = sub.add_parser("list", help="List live terminal panes")
    p_list.add_argument("--worktree-id", default=None, help="Filter panes by inferred worktree ID")
    p_list.add_argument("--workspace", default=None, help="Filter panes by workspace name")
    p_list.add_argument("--window-id", type=int, default=None, help="Filter panes by window ID")
    p_list.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_open = sub.add_parser("open", help="Open a new terminal tab or window")
    p_open.add_argument("--cwd", default=None, help="Initial working directory")
    p_open.add_argument("--window-id", type=int, default=None, help="Target existing window ID")
    p_open.add_argument("--new-window", action="store_true", help="Open in a new window")
    p_open.add_argument("--workspace", default=None, help="Workspace name (requires --new-window)")
    p_open.add_argument("--tab-title", default=None, help="Tab title to apply after spawn")
    p_open.add_argument("--worktree-id", default=None, help="Worktree ID metadata/default title")
    p_open.add_argument("--operation-key", default=None, help="Idempotency key to coalesce retried opens")
    p_open.add_argument("argv", nargs=argparse.REMAINDER, help="Command argv to execute (prefix with --)")
    p_open.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_focus = sub.add_parser("focus", help="Focus a terminal pane by --pane-id or --worktree-id")
    p_focus.add_argument("--pane-id", type=int, default=None, help="Target pane ID")
    p_focus.add_argument("--worktree-id", default=None, help="Target unambiguous worktree ID")
    p_focus.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_close = sub.add_parser("close", help="Close a terminal pane by --pane-id or --worktree-id")
    p_close.add_argument("--pane-id", type=int, default=None, help="Target pane ID")
    p_close.add_argument("--worktree-id", default=None, help="Target unambiguous worktree ID")
    p_close.add_argument("--operation-key", default=None, help="Idempotency key to prevent duplicate closes on retry")
    p_close.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_title = sub.add_parser("set-title", help="Update a tab title by --pane-id or --worktree-id")
    p_title.add_argument("--pane-id", type=int, default=None, help="Target pane ID")
    p_title.add_argument("--worktree-id", default=None, help="Target unambiguous worktree ID")
    p_title.add_argument("--title", required=True, help="New single-line tab title")
    p_title.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_areg = sub.add_parser("attach-register", help="Register a live terminal attachment lease with status-monitor")
    p_areg.add_argument("--worktree-id", required=True, help="Target worktree ID")
    p_areg.add_argument("--origin-env-id", default="", help="Origin environment ID (e.g. host:wsl)")
    p_areg.add_argument("--machine", default="", help="Origin machine name")
    p_areg.add_argument("--env", default="", help="Origin environment label (windows/wsl/linux)")
    p_areg.add_argument("--tab-title", default="", help="Initial tab title for presentation drivers")
    p_areg.add_argument("--wrapper-pid", type=int, required=True, help="PID of the owning shell/ps1 wrapper")
    p_areg.add_argument("--attachment-id", default="", help="Optional caller-supplied attachment ID")
    p_areg.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_arel = sub.add_parser("attach-release", help="Release a terminal attachment lease on wrapper exit")
    p_arel.add_argument("--attachment-id", required=True, help="Attachment ID returned by attach-register")
    p_arel.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_alist = sub.add_parser("attach-list", help="List live terminal attachment leases (reaping dead PIDs)")
    p_alist.add_argument("--worktree-id", default=None, help="Filter by worktree ID")
    p_alist.add_argument("--origin-env-id", default=None, help="Filter by origin environment ID")
    p_alist.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    return parser


def _build_payload(args: argparse.Namespace) -> dict[str, Any]:
    cmd = str(args.subcommand)
    if cmd == "capabilities":
        return {"op": "capabilities"}
    if cmd == "list":
        payload: dict[str, Any] = {"op": "list"}
        if args.worktree_id is not None:
            payload["worktree_id"] = args.worktree_id
        if args.workspace is not None:
            payload["workspace"] = args.workspace
        if args.window_id is not None:
            payload["window_id"] = args.window_id
        return payload
    if cmd == "open":
        payload = {"op": "open"}
        raw_argv = list(args.argv or [])
        if raw_argv and raw_argv[0] == "--":
            raw_argv = raw_argv[1:]
        if raw_argv:
            payload["argv"] = raw_argv
        if args.cwd is not None:
            payload["cwd"] = str(Path(args.cwd).expanduser().resolve())
        if args.window_id is not None:
            payload["window_id"] = args.window_id
        if args.new_window:
            payload["new_window"] = True
        if args.workspace is not None:
            payload["workspace"] = args.workspace
        if args.tab_title is not None:
            payload["tab_title"] = args.tab_title
        if args.worktree_id is not None:
            payload["worktree_id"] = args.worktree_id
        if args.operation_key is not None:
            payload["operation_key"] = args.operation_key
        return payload
    if cmd in {"focus", "close"}:
        payload = {"op": cmd}
        if args.pane_id is not None:
            payload["pane_id"] = args.pane_id
        if args.worktree_id is not None:
            payload["worktree_id"] = args.worktree_id
        if cmd == "close" and args.operation_key is not None:
            payload["operation_key"] = args.operation_key
        return payload
    if cmd == "attach-register":
        anchor = terminal_control.capture_terminal_anchor()
        payload = {
            "op": "attach_register",
            "worktree_id": args.worktree_id,
            "wrapper_pid": args.wrapper_pid,
            **anchor,
        }
        if args.attachment_id:
            payload["attachment_id"] = args.attachment_id
        if args.origin_env_id:
            payload["origin_env_id"] = args.origin_env_id
        if args.machine:
            payload["machine"] = args.machine
        if args.env:
            payload["env"] = args.env
        if args.tab_title:
            payload["tab_title"] = args.tab_title
        return payload
    if cmd == "attach-release":
        return {"op": "attach_release", "attachment_id": args.attachment_id}
    if cmd == "attach-list":
        payload = {"op": "attach_list"}
        if args.worktree_id is not None:
            payload["worktree_id"] = args.worktree_id
        if args.origin_env_id is not None:
            payload["origin_env_id"] = args.origin_env_id
        return payload
    payload = {"op": "set_title", "title": args.title}
    if args.pane_id is not None:
        payload["pane_id"] = args.pane_id
    if args.worktree_id is not None:
        payload["worktree_id"] = args.worktree_id
    return payload


def _dispatch_direct(
    payload: dict[str, Any],
    *,
    timeout: float,
    driver: str | None = None,
) -> dict[str, Any]:
    backend = terminal_control.resolve_terminal_backend(
        driver=driver,
        timeout_s=timeout,
        strip_pane_hint=False,
    )
    runtime = terminal_control.TerminalControlRuntime(backend=backend)
    runtime.activate()
    wire: dict[str, Any] = {"contract_version": terminal_control.CONTRACT_VERSION, **payload}
    if wire.get("op") in {"open", "close"} and "timeout_s" not in wire:
        wire["timeout_s"] = round(min(60.0, max(0.2, float(timeout))), 3)
    return runtime.handle(wire)


def _print_human(subcommand: str, result: dict[str, Any]) -> None:
    if not result.get("ok"):
        raw_err = result.get("error")
        err: dict[str, Any] = raw_err if isinstance(raw_err, dict) else {}
        code = err.get("code", "error")
        msg = err.get("message", "terminal control request failed")
        output.err(f"[{code}] {msg}")
        return
    if subcommand == "capabilities":
        status = "available" if result.get("available") else "unavailable"
        exe = result.get("executable") or "-"
        ops = ", ".join(result.get("ops") or [])
        drivers = ", ".join(result.get("available_drivers") or [])
        suffix = f" drivers=[{drivers}]" if drivers else ""
        print(f"backend={result.get('backend')} status={status} executable={exe} ops=[{ops}]{suffix}")
        return
    if subcommand == "list":
        panes = result.get("panes") or []
        if not panes:
            print("(no terminal panes)")
            return
        for pane in panes:
            active = "*" if pane.get("is_active") else " "
            wt = pane.get("worktree_id") or "-"
            title = pane.get("tab_title") or pane.get("title") or "-"
            print(f"{active} pane={pane.get('pane_id')} tab={pane.get('tab_id')} win={pane.get('window_id')} wt={wt}  {title}")
        return
    if subcommand == "open":
        print(f"opened pane={result.get('pane_id')} tab={result.get('tab_id')} win={result.get('window_id')}")
        return
    if subcommand == "focus":
        print(f"focused pane={result.get('pane_id')}")
        return
    if subcommand == "close":
        print(f"closed pane={result.get('pane_id')}")
        return
    if subcommand == "attach-register":
        att = result.get("attachment") or {}
        print(f"registered attachment={att.get('attachment_id')} wt={att.get('worktree_id')} pid={att.get('wrapper_pid')}")
        return
    if subcommand == "attach-release":
        print(f"released attachment={result.get('attachment_id')} ok={result.get('released')}")
        return
    if subcommand == "attach-list":
        atts = result.get("attachments") or []
        if not atts:
            print("(no live terminal attachments)")
            return
        for att in atts:
            print(f"{att.get('attachment_id')} pid={att.get('wrapper_pid')} origin={att.get('origin_env_id') or '-'} wt={att.get('worktree_id')} anchor={att.get('anchor_driver') or '-'}:{att.get('anchor_pane_id')}")
        return
    print(f"updated title on pane={result.get('pane_id')}: {result.get('title')}")


def run_terminal_control(argv: list[str]) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if not math.isfinite(args.timeout) or args.timeout <= 0:
        output.err("--timeout must be a positive finite number.")
        return 2

    if args.direct and str(args.subcommand) in {"attach-register", "attach-release", "attach-list"}:
        err = terminal_control.error_envelope(
            "invalid-request",
            f"{args.subcommand} requires the resident status-monitor and cannot be used with --direct",
        )
        if args.json:
            output._json_output(err)
        else:
            _print_human(str(args.subcommand), err)
        return 2

    payload = _build_payload(args)
    if args.direct:
        if payload.get("op") in {"open", "close"} and payload.get("operation_key") is not None:
            err = terminal_control.error_envelope(
                "invalid-request",
                "--operation-key requires the resident status-monitor and cannot be used with --direct",
            )
            if args.json:
                output._json_output(err)
            else:
                _print_human(str(args.subcommand), err)
            return 2
        result = _dispatch_direct(payload, timeout=args.timeout, driver=args.driver)
    else:
        result = terminal_control.call_terminal_control(payload, timeout=args.timeout)

    if args.json:
        output._json_output(result)
    else:
        _print_human(str(args.subcommand), result)
    return 0 if result.get("ok") is True else 1
