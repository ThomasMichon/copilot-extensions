"""CLI entry point for ``worktree-manager terminal`` (WezTerm bridge & tab UX)."""

from __future__ import annotations

import argparse
import json
import math
import os
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any

from . import terminal_bridge, terminal_bridge_cache, wezterm_lua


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
    p_argv.add_argument("--origin-env-id", default=None, help="Origin environment ID (<machine>:<env>) to disambiguate")
    p_argv.add_argument("--parked", action="store_true", help="Return the safe parked recovery prompt argv")
    p_argv.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_jump = sub.add_parser("jump", help="Focus an open tab for a worktree or open it directly")
    p_jump.add_argument("--project", required=True, help="Project name")
    p_jump.add_argument("--worktree-id", required=True, help="Target worktree ID")
    p_jump.add_argument("--origin-env-id", default=None, help="Origin environment ID (<machine>:<env>) to disambiguate")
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
    p_rec.add_argument(
        "--launch",
        action="store_true",
        help="With --apply: cold-launch the active terminal when no window is running yet",
    )
    p_rec.add_argument(
        "--if-active",
        action="store_true",
        help="With --launch: skip cold-launching when zero active CLI agents are running",
    )
    p_rec.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_startup_tabs = sub.add_parser(
        "startup-tabs",
        help="Emit ordered active CLI agent (and parked recovery) tab launch specs for terminal gui-startup",
    )
    p_startup_tabs.add_argument("--project", required=True, help="Project name")
    p_startup_tabs.add_argument("--include-remote", action="store_true", help="Include remote mirrored worktrees")
    p_startup_tabs.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_stale = sub.add_parser(
        "stale-tabs",
        help="List currently open terminal tabs whose worktree is FINAL (finalized/archived/abandoned)",
    )
    p_stale.add_argument("--project", required=True, help="Project name")
    p_stale.add_argument("--include-remote", action="store_true", help="Include remote mirrored worktrees")
    p_stale.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_close_final = sub.add_parser(
        "close-final",
        help="Offer to close open terminal tabs whose worktree is FINAL (requires confirmation or --yes)",
    )
    p_close_final.add_argument("--project", required=True, help="Project name")
    p_close_final.add_argument("--include-remote", action="store_true", help="Include remote mirrored worktrees")
    p_close_final.add_argument("--pane-id", type=int, action="append", default=[], help="Close specific FINAL pane ID (repeatable)")
    p_close_final.add_argument("--all", dest="close_all", action="store_true", help="Target all open FINAL worktree tabs")
    p_close_final.add_argument("--dry-run", "-n", action="store_true", help="Validate targets and preview closes without mutating terminal state")
    p_close_final.add_argument("--yes", action="store_true", help="Skip interactive confirmation prompt")
    p_close_final.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_lua = sub.add_parser("emit-lua", help="Emit the self-contained WezTerm bridge Lua module")
    p_lua.add_argument("--project", required=True, help="Default project name for the Lua bridge")
    p_lua.add_argument("--manager-cmd", default="worktree-manager", help="worktree-manager executable name/path")
    p_lua.add_argument("--jump-key", default="K", help="Fuzzy jump key (default: K)")
    p_lua.add_argument("--jump-mods", default="CTRL|SHIFT", help="Fuzzy jump modifiers (default: CTRL|SHIFT)")
    p_lua.add_argument("--sync-key", default="R", help="Tab sync key (default: R)")
    p_lua.add_argument("--sync-mods", default="CTRL|SHIFT", help="Tab sync modifiers (default: CTRL|SHIFT)")
    p_lua.add_argument("--close-final-key", default="X", help="FINAL-tab close-offer key (default: X)")
    p_lua.add_argument("--close-final-mods", default="CTRL|SHIFT", help="FINAL-tab close-offer modifiers (default: CTRL|SHIFT)")
    p_lua.add_argument(
        "--include-remote",
        action="store_true",
        help="Include mirrored remote worktrees in reconcile and FINAL-tab close offers",
    )
    p_lua.add_argument(
        "--restore-on-startup",
        action="store_true",
        help="Enable gui-startup restoration of parked recovery/reopen-tab worktrees",
    )
    p_lua.add_argument("--cache-file", default=None, help="Snapshot title-cache JSON path for cache-only status refresh")
    p_lua.add_argument("--out", default=None, help="Optional destination path for worktree_manager_bridge.lua")
    p_lua.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_watch = sub.add_parser(
        "watch-cache",
        help="Run the single reusable feed publisher that keeps the WezTerm title cache fresh",
    )
    p_watch.add_argument("--project", required=True, help="Project name")
    p_watch.add_argument("--out", default=None, help="Destination title-cache JSON path")
    p_watch.add_argument("--interval", type=float, default=5.0, help="Backstop refresh interval in seconds (default: 5.0)")
    p_watch.add_argument("--once", action="store_true", help="Publish once and exit")
    p_watch.add_argument(
        "--auto-open",
        action="store_true",
        help="Auto-open tabs in a running terminal when agents are created or resumed",
    )
    p_watch.add_argument(
        "--include-remote",
        action="store_true",
        help="Subscribe to fleet-mirror-feed and include remote mirrored worktrees in --auto-open",
    )
    p_watch.add_argument(
        "--close-cooldown",
        type=float,
        default=terminal_bridge_cache.DEFAULT_CLOSE_COOLDOWN_S,
        help="Cooldown in seconds before reloading a manually closed active CLI agent tab (default: 300)",
    )
    p_watch.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_parked = sub.add_parser(
        "parked-prompt",
        help="Interactive one-key Resume / Shell / Close prompt for a parked recovery tab",
    )
    p_parked.add_argument("--project", required=True, help="Project name")
    p_parked.add_argument("--worktree-id", required=True, help="Worktree ID")
    p_parked.add_argument("--machine", default="", help="Machine label")
    p_parked.add_argument("--origin-env-id", default="", help="Origin environment ID")
    p_parked.add_argument("--remote-env", default="", help="Destination environment (windows/wsl/linux/venue) for remote parked recovery")
    p_parked.add_argument("--ssh-alias", default=None, help="Remote SSH alias for parked remote recovery")
    p_parked.add_argument("--ssh-shell", default=None, help="Remote SSH shell for parked remote recovery")
    p_parked.add_argument(
        "--transport-arg",
        dest="transport_argv",
        action="append",
        default=[],
        help="Repeatable remote SSH/venue transport argv token (e.g. agent-codespaces, copilot, <name>)",
    )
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


def _find_entry(
    snapshot: dict[str, Any],
    worktree_id: str,
    *,
    origin_env_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    raw_entries = snapshot.get("entries")
    if not isinstance(raw_entries, list):
        return None, None
    norm_origin = origin_env_id.strip().lower() if origin_env_id else None
    matches: list[dict[str, Any]] = []
    for entry in raw_entries:
        if not isinstance(entry, dict) or entry.get("worktree_id") != worktree_id:
            continue
        if norm_origin is not None:
            if str(entry.get("origin_env_id") or "").strip().lower() == norm_origin:
                return entry, None
            continue
        matches.append(entry)
    if norm_origin is not None:
        return None, None
    if len(matches) == 1:
        return matches[0], None
    if len(matches) > 1:
        origins = ", ".join(str(m.get("origin_env_id") or "?") for m in matches)
        return None, f"ambiguous worktree_id {worktree_id!r} across origins ({origins}); pass --origin-env-id"
    return None, None


def _is_unsupported_op(resp: Any) -> bool:
    if not isinstance(resp, dict) or resp.get("ok") is True:
        return False
    err = resp.get("error")
    return isinstance(err, dict) and err.get("code") == "unsupported-op"


def _filter_close_eligible_final_tabs(
    snap: dict[str, Any],
    stale_tabs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Exclude remote FINAL tabs belonging to disconnected/stale mirror peers from close eligibility."""
    disconnected_origins: set[str] = set()
    raw_peers = snap.get("peers")
    if isinstance(raw_peers, list):
        for peer in raw_peers:
            if not isinstance(peer, dict):
                continue
            origin = str(peer.get("origin_env_id") or "").strip().lower()
            conn_state = str(peer.get("conn_state") or "").strip().lower()
            if origin and conn_state and conn_state != "live":
                disconnected_origins.add(origin)
    if not disconnected_origins:
        return list(stale_tabs)
    return [
        tab for tab in stale_tabs
        if str(tab.get("origin_env_id") or "").strip().lower() not in disconnected_origins
    ]


def _is_definite_terminal_not_running(resp: Any) -> bool:
    """True only when ``terminal list`` returned a definite not-running / pre-connect error."""
    if not isinstance(resp, dict) or resp.get("ok") is not False:
        return False
    err = resp.get("error")
    if not isinstance(err, dict):
        return False
    code = str(err.get("code") or "").strip().lower()
    if code not in {"command-failed", "unavailable"}:
        return False
    msg = str(err.get("message") or "").lower()
    if not msg or any(bad in msg for bad in ("broken pipe", "timeout", "timed out", "invalid json", "non-list")):
        return False
    return any(
        marker in msg
        for marker in (
            "connection refused",
            "failed to connect",
            "unable to connect",
            "could not connect",
            "not running",
            "no running",
            "no live",
            "no such file or directory",
            "cannot find the file",
            "os error 111",
        )
    )


def _run_jump(
    project: str,
    worktree_id: str,
    *,
    origin_env_id: str | None = None,
    timeout: float,
) -> dict[str, Any]:
    snap = terminal_bridge.read_warm_snapshot(project, timeout=timeout)
    entry, ambig_err = _find_entry(snap, worktree_id, origin_env_id=origin_env_id)
    if ambig_err is not None:
        return {"ok": False, "error": {"code": "ambiguous-target", "message": ambig_err}}
    if entry is None:
        return {
            "ok": False,
            "error": {"code": "not-found", "message": f"worktree {worktree_id!r} not in warm snapshot"},
        }
    panes_resp = terminal_bridge.call_resident_terminal_control(
        {"op": "list", "worktree_id": worktree_id}, timeout=max(timeout, 5.0),
    )
    list_unsupported = _is_unsupported_op(panes_resp)
    if panes_resp.get("ok") is not True and not list_unsupported:
        return {"ok": False, "action": "focus-failed", "worktree_id": worktree_id, "error": panes_resp.get("error")}

    raw_entries = snap.get("entries")
    all_entries: list[Any] = raw_entries if isinstance(raw_entries, list) else []
    duplicate_wt_ids, duplicate_tags = terminal_bridge._origin_collision_sets(
        [e for e in all_entries if isinstance(e, dict)]
    )
    raw_panes_val = panes_resp.get("panes") if not list_unsupported else []
    raw_panes: list[Any] = raw_panes_val if isinstance(raw_panes_val, list) else []
    matching_panes = [
        p for p in raw_panes
        if isinstance(p, dict)
        and terminal_bridge.pane_matches_entry(
            p,
            entry,
            duplicate_wt_ids=duplicate_wt_ids,
            duplicate_tags_for_wt=duplicate_tags,
            explicit_origin=origin_env_id is not None,
        )
    ]
    if matching_panes and type(matching_panes[0].get("pane_id")) is int:
        pane_id = matching_panes[0]["pane_id"]
        focused = terminal_bridge.call_resident_terminal_control(
            {"op": "focus", "pane_id": pane_id}, timeout=max(timeout, 5.0),
        )
        if focused.get("ok") is True:
            return {"ok": True, "action": "focused", "worktree_id": worktree_id, "result": focused}
        if not _is_unsupported_op(focused):
            return {"ok": False, "action": "focus-failed", "worktree_id": worktree_id, "error": focused.get("error")}

    # Never fall back to automatic resume for parked recovery/reopen-tab entries.
    is_parked_target = not entry.get("mux_live") and (
        bool(entry.get("recovery_candidate"))
        or str(entry.get("startup_policy") or "").strip().lower() == "reopen-tab"
    )
    parked_argv = entry.get("parked_resume_argv")
    if is_parked_target:
        if not isinstance(parked_argv, list) or not parked_argv:
            return {
                "ok": False,
                "error": {
                    "code": "unavailable",
                    "message": f"parked recovery resume is unavailable for {worktree_id!r} (refusing automatic resume)",
                },
            }
        argv: Any = parked_argv
    else:
        argv = entry.get("attach_argv")
    if not isinstance(argv, list) or not argv:
        return {
            "ok": False,
            "error": {"code": "unavailable", "message": f"no usable attach command for {worktree_id!r}"},
        }
    if list_unsupported:
        # Open-only drivers replay launch-only acks for matching operation_keys without
        # knowing whether a prior tab was closed; mint a fresh key per explicit jump
        # and use the stable creation title (omitting extra codenames before worktree_id).
        jump_key = f"wt-jump:{secrets.token_hex(8)}"
        creation_title = terminal_bridge_cache._stable_creation_title(
            str(entry.get("tab_title") or worktree_id),
            worktree_id,
            str(entry.get("origin_env_id") or ""),
        )
        opened = terminal_bridge.call_resident_terminal_control(
            {
                "op": "open",
                "argv": list(argv),
                "tab_title": creation_title,
                "worktree_id": worktree_id,
                "operation_key": jump_key,
            },
            timeout=max(timeout, 5.0),
        )
    else:
        opened = terminal_bridge.open_tab_idempotent(
            project=project,
            origin_env_id=str(entry.get("origin_env_id") or ""),
            worktree_id=worktree_id,
            argv=argv,
            tab_title=str(entry.get("tab_title") or worktree_id),
            terminal_caller=lambda payload: terminal_bridge.call_resident_terminal_control(
                payload, timeout=max(timeout, 5.0),
            ),
            entry=entry,
            duplicate_wt_ids=duplicate_wt_ids,
            duplicate_tags_for_wt=duplicate_tags,
            explicit_origin=origin_env_id is not None,
        )
    if opened.get("ok") is True:
        return {"ok": True, "action": "opened", "worktree_id": worktree_id, "result": opened}
    out_err: dict[str, Any] = {"ok": False, "action": "open-failed", "worktree_id": worktree_id, "error": opened.get("error")}
    if type(opened.get("pane_id")) is int:
        out_err["pane_id"] = opened["pane_id"]
    return out_err


def _run_parked_prompt(args: argparse.Namespace) -> int:
    has_alias = args.ssh_alias is not None
    has_shell = args.ssh_shell is not None
    if has_alias != has_shell:
        print("error: --ssh-alias and --ssh-shell must both be provided for remote parked recovery", file=sys.stderr)
        return 2
    if has_alias and (not str(args.ssh_alias).strip() or not str(args.ssh_shell).strip()):
        print("error: --ssh-alias and --ssh-shell must be non-empty", file=sys.stderr)
        return 2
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
        from . import relocated_launch

        transport_argv = [str(tok) for tok in (getattr(args, "transport_argv", None) or ()) if str(tok)]
        is_remote = bool(transport_argv or (args.ssh_alias and args.ssh_shell))
        wrap_script = relocated_launch._relocated_launch_script() if is_remote else None
        target_env = (
            str(getattr(args, "remote_env", "") or "").strip()
            or ("windows" if (not is_remote and os.name == "nt") else "linux")
        )
        argv = terminal_bridge.build_direct_attach_argv(
            project=args.project,
            worktree_id=args.worktree_id,
            is_local=not is_remote,
            env=target_env,
            mux_session=None,
            mux_live=False,
            ssh_alias=args.ssh_alias if is_remote else None,
            ssh_shell=args.ssh_shell if is_remote else None,
            transport_argv=transport_argv or None,
            wrap_remote_script=wrap_script,
            origin_env_id=str(getattr(args, "origin_env_id", "") or ""),
            machine=str(getattr(args, "machine", "") or ""),
            tab_title=str(getattr(args, "title", "") or ""),
        )
        if not argv:
            print("error: no usable resume command for parked worktree", file=sys.stderr)
            return 1
        if is_remote and os.name != "nt":
            os.execvp(argv[0], argv)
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

    if cmd == "watch-cache":
        if not math.isfinite(args.interval) or args.interval <= 0:
            _emit({"ok": False, "error": {"code": "invalid-request", "message": "--interval must be positive"}}, as_json=as_json)
            return 2
        if not math.isfinite(args.close_cooldown) or args.close_cooldown < 0:
            _emit({"ok": False, "error": {"code": "invalid-request", "message": "--close-cooldown must be non-negative"}}, as_json=as_json)
            return 2
        try:
            out_path = Path(args.out).expanduser() if args.out else None
            if bool(args.once):
                res = terminal_bridge_cache.watch_title_cache(
                    args.project,
                    out_path=out_path,
                    interval_s=args.interval,
                    once=True,
                    auto_open=bool(args.auto_open),
                    include_remote=bool(args.include_remote),
                    close_cooldown_s=float(args.close_cooldown),
                )
            else:
                res = terminal_bridge_cache.run_watch_cache_resident(
                    args.project,
                    out_path=out_path,
                    interval_s=args.interval,
                    auto_open=bool(args.auto_open),
                    include_remote=bool(args.include_remote),
                    close_cooldown_s=float(args.close_cooldown),
                )
        except ValueError as exc:
            _emit({"ok": False, "error": {"code": "invalid-request", "message": str(exc)}}, as_json=as_json)
            return 2
        _emit(res, as_json=as_json)
        return 0 if res.get("ok") else 1

    if cmd == "startup-tabs":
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
        plan = terminal_bridge.plan_tab_reconcile(
            snap.get("entries") or [],
            [],
            include_remote=bool(args.include_remote),
            startup_only=False,
        )
        tabs = [*plan.open_background_mux, *plan.open_parked_recovery]
        _emit({"ok": True, "project": args.project, "tabs": tabs}, as_json=as_json)
        return 0

    if cmd == "emit-lua":
        try:
            lua = wezterm_lua.render_wezterm_bridge_lua(
                args.project,
                manager_cmd=args.manager_cmd,
                jump_key=args.jump_key,
                jump_mods=args.jump_mods,
                sync_key=args.sync_key,
                sync_mods=args.sync_mods,
                close_final_key=args.close_final_key,
                close_final_mods=args.close_final_mods,
                include_remote=bool(args.include_remote),
                restore_on_startup=bool(args.restore_on_startup),
                cache_file=args.cache_file,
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
        entry, ambig_err = _find_entry(snap, args.worktree_id, origin_env_id=args.origin_env_id)
        if ambig_err is not None:
            _emit({"ok": False, "error": {"code": "ambiguous-target", "message": ambig_err}}, as_json=as_json)
            return 1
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
        _emit({"ok": True, "worktree_id": args.worktree_id, "origin_env_id": entry.get("origin_env_id"), "tab_title": entry.get("tab_title"), "argv": argv_val}, as_json=as_json)
        return 0

    if cmd == "jump":
        try:
            result = _run_jump(
                args.project,
                args.worktree_id,
                origin_env_id=args.origin_env_id,
                timeout=args.timeout,
            )
        except ValueError as exc:
            _emit({"ok": False, "error": {"code": "invalid-request", "message": str(exc)}}, as_json=as_json)
            return 2
        _emit(result, as_json=as_json)
        return 0 if result.get("ok") else 1

    if cmd in {"stale-tabs", "close-final"}:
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
        if _is_unsupported_op(panes_resp):
            _emit(
                {
                    "ok": True,
                    "project": args.project,
                    "skipped": True,
                    "list_supported": False,
                    "unsupported_ops": ["list"],
                    "stale_final_tabs": [],
                },
                as_json=as_json,
            )
            return 0
        if panes_resp.get("ok") is not True or not isinstance(panes_resp.get("panes"), list):
            _emit(panes_resp, as_json=as_json)
            return 1
        plan = terminal_bridge.plan_tab_reconcile(
            snap.get("entries") or [],
            panes_resp["panes"],
            include_remote=bool(args.include_remote),
        )
        stale_tabs = list(plan.stale_final_tabs)
        eligible_tabs = _filter_close_eligible_final_tabs(snap, stale_tabs)
        if cmd == "stale-tabs":
            eligible_ids = {int(t["pane_id"]) for t in eligible_tabs if type(t.get("pane_id")) is int}
            annotated = [
                {**t, "close_eligible": type(t.get("pane_id")) is int and int(t["pane_id"]) in eligible_ids}
                for t in stale_tabs
            ]
            _emit({"ok": True, "project": args.project, "stale_final_tabs": annotated}, as_json=as_json)
            return 0

        # close-final: exclude remote tabs backed by disconnected/stale peers from close eligibility.
        requested_ids: list[int] = [int(pid) for pid in (getattr(args, "pane_id", None) or ())]
        if requested_ids and bool(getattr(args, "close_all", False)):
            _emit(
                {"ok": False, "error": {"code": "invalid-request", "message": "pass either --pane-id or --all, not both"}},
                as_json=as_json,
            )
            return 2
        if not eligible_tabs and not requested_ids:
            payload_empty: dict[str, Any] = {
                "ok": True,
                "project": args.project,
                "closed": [],
                "errors": [],
                "stale_final_tabs": [],
            }
            if bool(getattr(args, "dry_run", False)):
                payload_empty["dry_run"] = True
                payload_empty["would_close"] = []
            _emit(payload_empty, as_json=as_json)
            return 0
        by_pane = {int(t["pane_id"]): t for t in eligible_tabs if type(t.get("pane_id")) is int}
        if requested_ids:
            non_final = [pid for pid in requested_ids if pid not in by_pane]
            if non_final:
                _emit(
                    {
                        "ok": False,
                        "error": {
                            "code": "not-final",
                            "message": f"pane(s) {non_final} do not belong to a live-confirmed FINAL worktree tab",
                        },
                    },
                    as_json=as_json,
                )
                return 1
            targets = [by_pane[pid] for pid in dict.fromkeys(requested_ids)]
        else:
            targets = eligible_tabs

        if bool(getattr(args, "dry_run", False)):
            _emit(
                {
                    "ok": True,
                    "dry_run": True,
                    "project": args.project,
                    "would_close": targets,
                    "closed": [],
                    "errors": [],
                },
                as_json=as_json,
            )
            return 0

        prompted = False
        if not bool(getattr(args, "yes", False)):
            managed_session = bool(os.environ.get("COPILOT_AGENT_SESSION_ID", "").strip())
            if as_json or managed_session or not sys.stdin.isatty():
                _emit(
                    {
                        "ok": False,
                        "confirmation_required": True,
                        "project": args.project,
                        "stale_final_tabs": targets,
                        "error": {
                            "code": "confirmation-required",
                            "message": f"pass --yes to close {len(targets)} FINAL worktree tab(s)",
                        },
                    },
                    as_json=as_json,
                )
                return 1
            print(f"FINAL worktree tabs ({len(targets)}):")
            for tab in targets:
                print(f"  pane {tab['pane_id']}: {tab['tab_title']} [{tab['status']}]")
            try:
                ans = input(f"Close {len(targets)} FINAL worktree tab(s)? [y/N]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                ans = ""
            if ans not in {"y", "yes"}:
                print("Cancelled; no tabs closed.")
                return 0
            prompted = True

        # After an unbounded interactive confirmation prompt, re-read snapshot + live panes
        # and verify every pane ID still maps to the exact same FINAL (origin, worktree_id).
        close_errors: list[dict[str, Any]] = []
        verified_targets: list[dict[str, Any]] = targets
        if prompted:
            fresh_snap = terminal_bridge.read_warm_snapshot(args.project, timeout=args.timeout)
            fresh_panes_resp = terminal_bridge.call_resident_terminal_control(
                {"op": "list"}, timeout=max(args.timeout, 5.0),
            )
            if (
                not fresh_snap.get("ok")
                or fresh_panes_resp.get("ok") is not True
                or not isinstance(fresh_panes_resp.get("panes"), list)
            ):
                _emit(
                    {
                        "ok": False,
                        "project": args.project,
                        "closed": [],
                        "errors": [{"error": {"code": "revalidation-failed", "message": "could not revalidate FINAL tabs after confirmation"}}],
                    },
                    as_json=as_json,
                )
                return 1
            fresh_plan = terminal_bridge.plan_tab_reconcile(
                fresh_snap.get("entries") or [],
                fresh_panes_resp["panes"],
                include_remote=bool(args.include_remote),
            )
            fresh_eligible = _filter_close_eligible_final_tabs(fresh_snap, list(fresh_plan.stale_final_tabs))
            fresh_by_pane = {
                int(t["pane_id"]): t for t in fresh_eligible if type(t.get("pane_id")) is int
            }
            verified_targets = []
            for tab in targets:
                pid = int(tab["pane_id"])
                cur = fresh_by_pane.get(pid)
                if (
                    cur is None
                    or cur.get("worktree_id") != tab.get("worktree_id")
                    or cur.get("origin_env_id") != tab.get("origin_env_id")
                ):
                    close_errors.append({
                        "pane_id": pid,
                        "worktree_id": tab["worktree_id"],
                        "error": {
                            "code": "stale-target",
                            "message": f"pane {pid} no longer matches FINAL worktree {tab['worktree_id']!r}; skipped close",
                        },
                    })
                else:
                    verified_targets.append(cur)

        closed: list[dict[str, Any]] = []
        for tab in verified_targets:
            res = terminal_bridge.call_resident_terminal_control(
                {"op": "close", "pane_id": int(tab["pane_id"])},
                timeout=max(args.timeout, 5.0),
            )
            if res.get("ok") is True:
                closed.append({"pane_id": tab["pane_id"], "worktree_id": tab["worktree_id"], "origin_env_id": tab["origin_env_id"]})
            else:
                close_errors.append({"pane_id": tab["pane_id"], "worktree_id": tab["worktree_id"], "error": res.get("error")})
        _emit(
            {
                "ok": not close_errors,
                "project": args.project,
                "closed": closed,
                "errors": close_errors,
            },
            as_json=as_json,
        )
        return 0 if not close_errors else 1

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
    list_unsupported = _is_unsupported_op(panes_resp)
    cold_launch = False
    if panes_resp.get("ok") is True and isinstance(panes_resp.get("panes"), list):
        panes = panes_resp["panes"]
    elif list_unsupported:
        panes = []
    elif not dry_run and bool(getattr(args, "launch", False)) and _is_definite_terminal_not_running(panes_resp):
        cap_resp = terminal_bridge.call_resident_terminal_control({"op": "capabilities"}, timeout=max(args.timeout, 5.0))
        if (
            cap_resp.get("ok") is True
            and cap_resp.get("available") is True
            and "open" in (cap_resp.get("ops") or ())
        ):
            panes = []
            cold_launch = True
        else:
            _emit(panes_resp, as_json=as_json)
            return 1
    elif not dry_run:
        _emit(panes_resp, as_json=as_json)
        return 1
    else:
        panes = []

    if list_unsupported:
        empty_plan = terminal_bridge.TabReconcilePlan((), (), ())
        _emit(
            {
                "ok": True,
                "dry_run": dry_run,
                "skipped": True,
                "list_supported": False,
                "unsupported_ops": ["list"],
                "reason": "unsupported-op",
                "message": (
                    "active terminal driver does not support live pane listing; "
                    "skipping tab reconciliation to avoid opening duplicate tabs"
                ),
                "plan": empty_plan.to_dict(),
                "applied": [],
                "errors": [],
            },
            as_json=as_json,
        )
        return 0
    from . import terminal_bridge_sync

    focus_by_win, focus_fallback = (
        terminal_bridge_sync.extract_focused_pane_id(panes_resp, panes)
        if not cold_launch
        else ({}, None)
    )
    resolved_focused_ids: set[int] = set(focus_by_win.values())
    if focus_fallback is not None:
        resolved_focused_ids.add(focus_fallback)
    raw_entries = snap.get("entries") or []
    plan = terminal_bridge.plan_tab_reconcile(
        raw_entries,
        panes,
        include_remote=bool(args.include_remote),
        startup_only=bool(args.startup),
        focused_pane_ids=resolved_focused_ids,
    )
    has_live_cli_agent = any(
        isinstance(e, dict)
        and (bool(e.get("is_local", True)) or bool(args.include_remote))
        and str(e.get("status") or "").strip().lower() not in terminal_bridge._TERMINAL_STATES
        and str(e.get("state") or "").strip().lower() not in terminal_bridge._TERMINAL_STATES
        and terminal_bridge.is_cli_agent_entry(e)
        and bool(e.get("mux_live", False))
        for e in raw_entries
    )
    if cold_launch and bool(getattr(args, "if_active", False)) and not has_live_cli_agent:
        _emit(
            {
                "ok": True,
                "dry_run": False,
                "launched": False,
                "reason": "no-active-cli-agents",
                "plan": plan.to_dict(),
                "applied": [],
                "errors": [],
            },
            as_json=as_json,
        )
        return 0
    term_timeout = max(args.timeout, 15.0) if cold_launch else max(args.timeout, 5.0)
    cold_open_budget_s = min(12.0, max(5.0, term_timeout - 2.0))

    def _reconcile_term_caller(payload: dict[str, Any]) -> dict[str, Any]:
        req = dict(payload)
        if cold_launch and req.get("op") == "open" and "timeout_s" not in req:
            req["timeout_s"] = cold_open_budget_s
        return terminal_bridge.call_resident_terminal_control(req, timeout=term_timeout)

    outcome = terminal_bridge.apply_tab_reconcile(
        plan,
        project=args.project,
        dry_run=dry_run,
        terminal_caller=_reconcile_term_caller,
    )
    if not dry_run and not cold_launch and (plan.open_background_mux or plan.open_parked_recovery):
        closed_ids = {int(c["pane_id"]) for c in plan.close_duplicate_tabs if type(c.get("pane_id")) is int}
        restore_pid = focus_fallback
        if restore_pid is None and len(focus_by_win) == 1:
            restore_pid = next(iter(focus_by_win.values()))
        if restore_pid is not None and restore_pid not in closed_ids:
            try:
                _reconcile_term_caller({"op": "focus", "pane_id": restore_pid})
            except Exception:
                pass
    _emit(outcome, as_json=as_json)
    return 0 if outcome.get("ok") else 1
