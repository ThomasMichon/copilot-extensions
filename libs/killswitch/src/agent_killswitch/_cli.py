"""Command-line parser and status renderer for ``agent_killswitch``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import (
    load_registry,
    normalize_key,
    reset,
    status,
    trip,
    tripped,
)


def build_parser(prog: str = "worktree-manager killswitch") -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=prog,
        description=(
            "Inspect, trip, or reset subsystem and incremental-behavior GUID KillSwitches."
        ),
    )
    sub = parser.add_subparsers(dest="killswitch_verb", required=True)

    p_status = sub.add_parser("status", help="[READ] Show active subsystem and GUID KillSwitches")
    p_status.add_argument("--json", action="store_true")

    p_check = sub.add_parser("check", help="[READ] Exit 0 if key/GUID is tripped, 1 if normal")
    p_check.add_argument("key", help="Subsystem name (e.g. hooks.pre_tool) or UUID4 behavior GUID")
    p_check.add_argument("--json", action="store_true")

    p_guids = sub.add_parser("guids", help="[READ] List registered behavior GUIDs and bake status")
    p_guids.add_argument("--registry", type=Path, default=None)
    p_guids.add_argument("--json", action="store_true")

    p_trip = sub.add_parser("trip", help="[MUTATE] Trip a subsystem or behavior GUID immediately")
    p_trip.add_argument("key", help="Subsystem name or UUID4 behavior GUID")
    p_trip.add_argument("--reason", default="", help="Diagnostic or incident reason")
    p_trip.add_argument(
        "-n", "--dry-run", action="store_true", help="Preview mutation without writing"
    )
    p_trip.add_argument("--json", action="store_true")

    p_reset = sub.add_parser("reset", help="[MUTATE] Reset one KillSwitch key or --all")
    p_reset.add_argument(
        "key", nargs="?", default=None, help="Subsystem name or UUID4 behavior GUID"
    )
    p_reset.add_argument(
        "--all", dest="clear_all", action="store_true", help="Clear all on-disk KillSwitches"
    )
    p_reset.add_argument(
        "-n", "--dry-run", action="store_true", help="Preview reset without writing"
    )
    p_reset.add_argument("--json", action="store_true")

    return parser


def run_cli(
    argv: Sequence[str] | None = None,
    *,
    prog: str = "worktree-manager killswitch",
    registry_path: Path | None = None,
) -> int:
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if not raw_args or raw_args[0] in {"/?", "help"}:
        build_parser(prog=prog).print_help()
        return 0
    parser = build_parser(prog=prog)
    try:
        args = parser.parse_args(raw_args)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    verb: str = args.killswitch_verb
    try:
        if verb == "status":
            info = status(registry_path=registry_path)
            if args.json:
                print(json.dumps(info, indent=2))
            else:
                _print_human_status(info)
            return 0 if info["ok"] else 2
        if verb == "check":
            active = tripped(args.key)
            if args.json:
                print(json.dumps({"key": normalize_key(args.key), "tripped": active}))
            return 0 if active else 1
        if verb == "guids":
            reg_file = args.registry or registry_path
            entries = load_registry(reg_file)
            for item in entries:
                guid = str(item.get("guid", ""))
                item["tripped"] = tripped(guid) if guid else False
            if args.json:
                print(json.dumps({"guids": entries}, indent=2))
            elif not entries:
                print("(no registered behavior GUIDs found)")
            else:
                for item in entries:
                    state_lbl = "TRIPPED" if item.get("tripped") else "normal"
                    bake_lbl = (
                        "baked" if item.get("baked") else f"{item.get('bake_days', '?')}d-bake"
                    )
                    print(
                        f"  {item['guid']}  [{state_lbl}] "
                        f"({item.get('component', '?')}, {bake_lbl}) — {item.get('summary', '')}"
                    )
            return 0
        if verb == "trip":
            res = trip(args.key, reason=args.reason, dry_run=bool(args.dry_run))
            if args.json or args.dry_run:
                print(json.dumps(res, indent=2))
            else:
                print(f"[TRIPPED] {res['key']} ({res['kind']}) -> {res['path']}")
            return 0
        if verb == "reset":
            res = reset(args.key, clear_all=bool(args.clear_all), dry_run=bool(args.dry_run))
            if args.json or args.dry_run:
                print(json.dumps(res, indent=2))
            else:
                print(f"[RESET] {res['target']} (removed={res['removed']}) -> {res['path']}")
            return 0
    except (OSError, ValueError, TimeoutError) as exc:
        if getattr(args, "json", False):
            print(json.dumps({"ok": False, "error": str(exc)}))
        else:
            print(f"[killswitch] error: {exc}", file=sys.stderr)
        return 2
    return 2


def _print_human_status(info: Mapping[str, Any]) -> None:
    subs: Mapping[str, Any] = info.get("subsystems", {})
    eff_subs: Mapping[str, Any] = info.get("effective_subsystems", {})
    legacy_sw: Sequence[Mapping[str, Any]] = info.get("legacy_switches", [])
    guids: Mapping[str, Any] = info.get("tripped_guids", {})
    env_ks: Sequence[str] = info.get("env_killswitches", [])
    bg = bool(info.get("breakglass"))
    err = str(info.get("error", "") or "")
    if (
        not err
        and not subs
        and not eff_subs
        and not legacy_sw
        and not guids
        and not env_ks
        and not bg
    ):
        print(f"All KillSwitches normal (none tripped). Table: {info['path']}")
        return
    print(f"KillSwitch state ({info['path']}):")
    if err:
        print(
            f"  table ERROR: {err} "
            "(lookups fail open; fix the file or run 'worktree-manager killswitch reset --all')"
        )
    if bg:
        print(
            "  CE_BREAKGLASS: ACTIVE "
            "(hooks.pre_tool & hooks.anchor_guard paused; unset CE_BREAKGLASS to clear)"
        )
    if env_ks:
        print(f"  CE_KILLSWITCH env: {', '.join(env_ks)} (unset CE_KILLSWITCH to clear)")
    for k, meta in subs.items():
        reason = meta.get("reason", "") if isinstance(meta, dict) else ""
        src = meta.get("source", "table") if isinstance(meta, dict) else "table"
        if src == "legacy_file":
            continue
        print(f"  subsystem TRIPPED: {k}" + (f" — {reason}" if reason else ""))
    for leg in legacy_sw:
        affected = ", ".join(str(s) for s in leg.get("subsystems", []))
        reason = str(leg.get("reason", ""))
        print(
            f"  legacy switch ACTIVE: {affected} (source: {leg.get('file', '?')})"
            + (f" — {reason}" if reason else "")
        )
        hint = str(leg.get("reset_hint", ""))
        if hint:
            print(f"    reset: {hint}")
    for g, meta in guids.items():
        reason = meta.get("reason", "") if isinstance(meta, dict) else ""
        print(f"  guid TRIPPED:      {g}" + (f" — {reason}" if reason else ""))
