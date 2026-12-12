"""CLI entry point for ``worktree-manager terminal`` (WezTerm bridge & tab UX)."""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import terminal_bridge, wezterm_lua


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="worktree-manager terminal",
        description=(
            "Warm terminal bridge over local status-monitor feeds: dynamic tab titles, "
            "direct mux/SSH attach commands, background/recovery tab reconciliation, "
            "and WezTerm Lua generation."
        ),
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    parser.add_argument(
        "--timeout",
        type=float,
        default=2.0,
        help="Loopback status-monitor request timeout in seconds (default: 2.0)",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_snap = sub.add_parser("snapshot", help="Read unified local + mirrored remote worktrees warmly")
    p_snap.add_argument("--project", required=True, help="Project name")
    p_snap.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_argv = sub.add_parser("attach-argv", help="Print the direct attach or parked resume argv for one worktree")
    p_argv.add_argument("--project", required=True, help="Project name")
    p_argv.add_argument("--worktree-id", required=True, help="Target worktree ID")
    p_argv.add_argument("--parked", action="store_true", help="Return the safe parked recovery prompt argv")
    p_argv.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_jump = sub.add_parser("jump", help="Focus an open tab for a worktree or open it directly")
    p_jump.add_argument("--project", required=True, help="Project name")
    p_jump.add_argument("--worktree-id", required=True, help="Target worktree ID")
    p_jump.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_rec = sub.add_parser(
        "reconcile",
        help="Surface headless background mux sessions, restore parked recovery tabs, and sync tab titles",
    )
    p_rec.add_argument("--project", required=True, help="Project name")
    p_rec.add_argument("--include-remote", action="store_true", help="Include remote mirrored worktrees")
    p_rec.add_argument("--startup", action="store_true", help="Restore only parked recovery/reopen-tab worktrees")
    p_rec.add_argument("--apply", action="store_true", help="Execute via terminal-control-v1 (default: dry-run)")
    p_rec.add_argument("--dry-run", action="store_true", help="Preview plan without mutating terminal state")
    p_rec.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_lua = sub.add_parser("emit-lua", help="Emit the self-contained WezTerm bridge Lua module")
    p_lua.add_argument("--project", required=True, help="Default project name for the Lua bridge")
    p_lua.add_argument("--manager-cmd", default="worktree-manager", help="worktree-manager executable name/path")
    p_lua.add_argument("--jump-key", default="K", help="Fuzzy jump key (default: K)")
    p_lua.add_argument("--jump-mods", default="CTRL|SHIFT", help="Fuzzy jump modifiers (default: CTRL|SHIFT)")
    p_lua.add_argument("--sync-key", default="R", help="Tab sync key (default: R)")
    p_lua.add_argument("--sync-mods", default="CTRL|SHIFT", help="Tab sync modifiers (default: CTRL|SHIFT)")
    p_lua.add_argument(
        "--restore-on-startup",
        action="store_true",
        help="Enable gui-startup restoration of parked recovery/reopen-tab worktrees",
    )
    p_lua.add_argument("--out", default=None, help="Optional destination path for worktree_manager_bridge.lua")
    p_lua.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_parked = sub.add_parser(
        "parked-prompt",
        help="Interactive one-key Resume / Shell / Close prompt for a parked recovery tab",
    )
    p_parked.add_argument("--project", required=True, help="Project name")
    p_parked.add_argument("--worktree-id", required=True, help="Worktree ID")
    p_parked.add_argument("--machine", default="", help="Machine label")
    p_parked.add_argument("--title", default="", help="Worktree title/codename")

    return parser


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False))
        return
    if not payload.get("ok"):
        raw_err = payload.get("error")
        err: dict[str, Any] = raw_err if isinstance(raw_err, dict) else {}
        print(f"error [{err.get('code', 'error')}]: {err.get('message', 'request failed')}", file=sys.stderr)
        return
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def _find_entry(snapshot: dict[str, Any], worktree_id: str) -> dict[str, Any] | None:
    raw_entries = snapshot.get("entries")
    if not isinstance(raw_entries, list):
        return None
    for entry in raw_entries:
        if isinstance(entry, dict) and entry.get("worktree_id") == worktree_id:
            return entry
    return None


def _run_jump(project: str, worktree_id: str, *, timeout: float) -> dict[str, Any]:
    snap = terminal_bridge.read_warm_snapshot(project, timeout=timeout)
    entry = _find_entry(snap, worktree_id)
    if entry is None:
        return {
            "ok": False,
            "error": {"code": "not-found", "message": f"worktree {worktree_id!r} not in warm snapshot"},
        }
    focused = terminal_bridge.call_resident_terminal_control(
        {"op": "focus", "worktree_id": worktree_id}, timeout=max(timeout, 5.0),
    )
    if focused.get("ok") is True:
        return {"ok": True, "action": "focused", "worktree_id": worktree_id, "result": focused}

    raw_err = focused.get("error")
    err_code = raw_err.get("code") if isinstance(raw_err, dict) else None
    if err_code not in {"not-found"}:
        return {"ok": False, "action": "focus-failed", "worktree_id": worktree_id, "error": raw_err}

    argv = entry.get("parked_resume_argv") if (
        entry.get("recovery_candidate") and not entry.get("mux_live") and entry.get("parked_resume_argv")
    ) else entry.get("attach_argv")
    if not isinstance(argv, list) or not argv:
        return {
            "ok": False,
            "error": {"code": "invalid-entry", "message": f"no attach command for {worktree_id!r}"},
        }
    opened = terminal_bridge.call_resident_terminal_control(
        {
            "op": "open",
            "argv": argv,
            "tab_title": str(entry.get("tab_title") or worktree_id),
            "worktree_id": worktree_id,
        },
        timeout=max(timeout, 5.0),
    )
    if opened.get("ok") is True:
        return {"ok": True, "action": "opened", "worktree_id": worktree_id, "result": opened}
    return {"ok": False, "action": "open-failed", "worktree_id": worktree_id, "error": opened.get("error")}


def _run_parked_prompt(args: argparse.Namespace) -> int:
    label = f"{args.worktree_id}" + (f" ({args.title})" if args.title else "")
    host = f" on {args.machine}" if args.machine else ""
    print()
    print(f"  Parked recovery tab: {label}{host}")
    print(f"  Project: {args.project}")
    print("  [Enter / r] Resume session   [s] Open shell   [q] Close tab")
    print()
    try:
        choice = input("  Choice [r]: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        return 0
    if choice in {"q", "quit", "exit"}:
        return 0
    if choice in {"s", "shell"}:
        shell_cmd = os.environ.get("SHELL") or ("pwsh" if os.name == "nt" else "/bin/sh")
        return subprocess.call([shell_cmd])
    if choice in {"", "r", "resume"}:
        argv = terminal_bridge.build_direct_attach_argv(
            project=args.project,
            worktree_id=args.worktree_id,
            is_local=True,
            env="windows" if os.name == "nt" else "linux",
            mux_session=None,
            mux_live=False,
        )
        return subprocess.call(argv)
    return 0


def main(argv: list[str]) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    if not math.isfinite(args.timeout) or args.timeout <= 0:
        print("error: --timeout must be a positive finite number", file=sys.stderr)
        return 2

    cmd = str(args.subcommand)
    as_json = bool(getattr(args, "json", False))

    if cmd == "parked-prompt":
        return _run_parked_prompt(args)

    if cmd == "emit-lua":
        try:
            lua = wezterm_lua.render_wezterm_bridge_lua(
                args.project,
                manager_cmd=args.manager_cmd,
                jump_key=args.jump_key,
                jump_mods=args.jump_mods,
                sync_key=args.sync_key,
                sync_mods=args.sync_mods,
                restore_on_startup=bool(args.restore_on_startup),
            )
        except ValueError as exc:
            _emit({"ok": False, "error": {"code": "invalid-request", "message": str(exc)}}, as_json=as_json)
            return 2
        if args.out:
            out_path = Path(args.out).expanduser()
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(lua, encoding="utf-8", newline="\n")
            _emit({"ok": True, "path": str(out_path), "bytes": len(lua)}, as_json=as_json)
        elif as_json:
            _emit({"ok": True, "lua": lua}, as_json=True)
        else:
            sys.stdout.write(lua)
        return 0

    if cmd == "snapshot":
        try:
            snap = terminal_bridge.read_warm_snapshot(args.project, timeout=args.timeout)
        except ValueError as exc:
            _emit({"ok": False, "error": {"code": "invalid-request", "message": str(exc)}}, as_json=as_json)
            return 2
        _emit(snap, as_json=as_json)
        return 0 if snap.get("ok") else 1

    if cmd == "attach-argv":
        try:
            snap = terminal_bridge.read_warm_snapshot(args.project, timeout=args.timeout)
        except ValueError as exc:
            _emit({"ok": False, "error": {"code": "invalid-request", "message": str(exc)}}, as_json=as_json)
            return 2
        entry = _find_entry(snap, args.worktree_id)
        if entry is None:
            _emit(
                {"ok": False, "error": {"code": "not-found", "message": f"worktree {args.worktree_id!r} not found"}},
                as_json=as_json,
            )
            return 1
        argv_val = entry.get("parked_resume_argv") if args.parked else entry.get("attach_argv")
        if not isinstance(argv_val, list) or not argv_val:
            _emit(
                {"ok": False, "error": {"code": "unavailable", "message": "requested command is not available"}},
                as_json=as_json,
            )
            return 1
        _emit({"ok": True, "worktree_id": args.worktree_id, "tab_title": entry.get("tab_title"), "argv": argv_val}, as_json=as_json)
        return 0

    if cmd == "jump":
        try:
            result = _run_jump(args.project, args.worktree_id, timeout=args.timeout)
        except ValueError as exc:
            _emit({"ok": False, "error": {"code": "invalid-request", "message": str(exc)}}, as_json=as_json)
            return 2
        _emit(result, as_json=as_json)
        return 0 if result.get("ok") else 1

    # reconcile
    if args.apply and args.dry_run:
        print("error: pass either --apply or --dry-run, not both", file=sys.stderr)
        return 2
    dry_run = not args.apply
    try:
        snap = terminal_bridge.read_warm_snapshot(args.project, timeout=args.timeout)
    except ValueError as exc:
        _emit({"ok": False, "error": {"code": "invalid-request", "message": str(exc)}}, as_json=as_json)
        return 2
    if not snap.get("ok"):
        _emit(
            {"ok": False, "error": {"code": "monitor-unavailable", "message": "warm status-monitor snapshot unavailable"}},
            as_json=as_json,
        )
        return 1
    panes_resp = terminal_bridge.call_resident_terminal_control({"op": "list"}, timeout=max(args.timeout, 5.0))
    if panes_resp.get("ok") is True and isinstance(panes_resp.get("panes"), list):
        panes = panes_resp["panes"]
    elif not dry_run:
        _emit(panes_resp, as_json=as_json)
        return 1
    else:
        panes = []

    plan = terminal_bridge.plan_tab_reconcile(
        snap.get("entries") or [],
        panes,
        include_remote=bool(args.include_remote),
        startup_only=bool(args.startup),
    )
    outcome = terminal_bridge.apply_tab_reconcile(plan, dry_run=dry_run)
    _emit(outcome, as_json=as_json)
    return 0 if outcome.get("ok") else 1
