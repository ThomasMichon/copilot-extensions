"""Session-listing and maintenance commands for ``agent-bridge``."""

from __future__ import annotations

import argparse
import sys
from types import ModuleType
from typing import Any

_TRANSCRIPT_UNCONSULTED = "no transcript session id recorded; transcript not consulted"
_PEEK_SELECTOR_HELP = (
    "Bridge or registered live session ID (or unique ID prefix), worktree ID, "
    "or agent name (e.g. codespace:<name>)"
)
_TERMINAL_SESSION_STATUSES = frozenset({
    "stopped", "ended", "failed", "expired", "taken-over", "closed",
})


class _FatalPeekError(SystemExit):
    """A lookup failure or ambiguous selector must fail even in multi-target usage."""


def _is_active_session(session: dict[str, Any]) -> bool:
    return str(session.get("status") or "").lower() not in _TERMINAL_SESSION_STATUSES


def _core() -> ModuleType:
    from . import __main__ as core

    return core


def _cmd_gc(args: argparse.Namespace) -> None:
    from .cli_ensure import resolve_ensure
    from .client import BridgeClientError

    core = _core()
    client = core._get_client(ensure=resolve_ensure(args, default=True))
    try:
        res = client.gc()
    except BridgeClientError as exc:
        print(f"[FAIL] {exc.detail}", file=sys.stderr)
        sys.exit(1)

    if args.json:
        core._json_out(res)
        return

    if not res.get("enabled", True):
        print("GC is disabled in config (retention.enabled = false).")
        return

    pruned = res.get("pruned_count", 0)
    msg = f"GC complete: pruned {pruned} session(s)"
    if res.get("vacuumed"):
        msg += f", reclaimed {res.get('reclaimed_bytes', 0) / 1e6:.1f} MB (vacuumed)"
    print(msg)


def _cmd_sessions(args: argparse.Namespace) -> None:
    from .cli_ensure import resolve_ensure

    ensure = resolve_ensure(args, default=False)
    raw_fmt = getattr(args, "out_format", None)
    if raw_fmt is not None:
        from .cli_convergence import (
            convergence_enabled,
            emit_catalog_formatted,
            emit_sessions_formatted,
        )

        if not convergence_enabled():
            print("[FAIL] --format is disabled by killswitch.", file=sys.stderr)
            sys.exit(2)
        if not getattr(args, "owned_only", False) and (
            not args.json or getattr(args, "all_sources", False)
        ):
            from .target_resolution_cli import collect_target_catalog

            catalog = collect_target_catalog(args, include_local=True, ensure=ensure)
            emit_catalog_formatted(catalog, raw_fmt)
            return
        sessions = _core()._get_client(ensure=ensure).list_sessions(status=args.status)
        emit_sessions_formatted(sessions, raw_fmt)
        return
    if not getattr(args, "owned_only", False) and (
        not args.json or getattr(args, "all_sources", False)
    ):
        from .target_resolution_cli import command

        command(args, include_local=True, ensure=ensure)
        return
    core = _core()
    client = core._get_client(ensure=ensure)
    sessions = client.list_sessions(status=args.status)
    if args.json:
        core._json_out(sessions)
        return
    if not sessions:
        print("No sessions")
        return

    for i, s in enumerate(sessions):
        if i > 0:
            print()
        sid = s.get("session_id", "")
        name = s.get("name", "")
        status = s.get("status", "")
        agent = s.get("agent_name") or "(none)"
        caller = s.get("caller_id") or ""
        turns = s.get("turn_count", 0)
        updated = core._short_dt(s.get("updated_at"))

        ctx_size = s.get("context_size")
        ctx_used = s.get("context_used")
        if ctx_size and ctx_used is not None:
            pct = round(ctx_used / ctx_size * 100)
            context = f"{ctx_used // 1000}k/{ctx_size // 1000}k ({pct}%)"
        else:
            context = ""

        print(f"  {sid}  ({name})  [{status}]")
        print(f"    Agent:   {agent}")
        if s.get("elevated"):
            mode = "elevated (persisted)" if s.get("read_only") else "elevated"
            print(f"    Mode:    {mode}")
        if caller:
            print(f"    Caller:  {caller}")
        if context:
            print(f"    Context: {context}")
        print(f"    Turns:   {turns}    Updated: {updated}")
        live = core._liveness_line(s)
        if live:
            print(f"    Liveness: {live}")


def _peek_iso(ts: object) -> str:
    s = str(ts or "")
    return s[:19].replace("T", " ") if s else "-"


def _peek_session_id(session: dict[str, Any]) -> str:
    return str(session.get("session_id") or session.get("id") or "")


def _peek_identity(session: dict[str, Any]) -> str:
    return str(session.get("acp_session_id") or session.get("durable_session_id")
               or _peek_session_id(session))


def _peek_ids(session: dict[str, Any]) -> tuple[str, ...]:
    return (_peek_session_id(session), str(session.get("acp_session_id") or ""),
            str(session.get("durable_session_id") or ""))


def _resolve_worktree_owner(
    client: Any,
    target: str,
    sessions: list[dict[str, Any]],
) -> dict[str, Any] | None:
    from .client import BridgeClientError, BridgeConnectionError

    resolver = getattr(client, "resolve_bridge", None)
    if resolver is None:
        return None
    try:
        resolved = resolver(target, local_only=True, all_projects=True)
    except BridgeConnectionError:
        raise
    except BridgeClientError as exc:
        if exc.status == 404:
            return None
        print(f"[FAIL] peek worktree lookup error: {exc.detail}", file=sys.stderr)
        raise _FatalPeekError(1) from exc
    except Exception as exc:
        print(f"[FAIL] peek worktree lookup error: {exc}", file=sys.stderr)
        raise _FatalPeekError(1) from exc
    row = resolved.get("bridge") if isinstance(resolved, dict) else None
    if not isinstance(row, dict):
        return None
    for key in ("managed_session_id", "registered_session_id", "session_id", "retained_managed_session_id"):
        owner_id = row.get(key)
        if isinstance(owner_id, str) and owner_id:
            matched = next((s for s in sessions if owner_id in _peek_ids(s)), None)
            if matched is not None:
                return matched
    return None


def _prefer_active_live(
    session: dict[str, Any], live: dict[str, Any] | None,
) -> dict[str, Any]:
    """Never report an active registered live session as ``[ended]`` from a stale bridge row."""
    if live is None or not _is_active_session(live) or _is_active_session(session):
        return session
    merged = {
        **session,
        **live,
        "agent_name": live.get("agent_name") or session.get("agent_name") or "",
    }
    live_sid = _peek_session_id(live)
    bridge_acp = session.get("acp_session_id")
    if bridge_acp and live_sid and bridge_acp != live_sid:
        merged["acp_session_id"] = None
    return merged


def _resolve_peek_session(client: Any, target: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
    from .client import BridgeClientError, BridgeConnectionError
    from .target_exec import codespace_name

    def lookup(method: str, *args: str) -> Any:
        read = getattr(client, method, None)
        if read is None:
            return None
        try:
            return read(*args)
        except BridgeConnectionError:
            raise
        except BridgeClientError as exc:
            if exc.status == 404:
                return None
            print(f"[FAIL] peek session lookup error ({method}): {exc.detail}", file=sys.stderr)
            raise _FatalPeekError(1) from exc
        except Exception as exc:
            print(f"[FAIL] peek session lookup error ({method}): {exc}", file=sys.stderr)
            raise _FatalPeekError(1) from exc

    bridge = lookup("get_session", target)
    live = lookup("get_live_session", target)
    if target and bridge and target in _peek_ids(bridge):
        # The bridge can resolve an escrow ID for a live session registered
        # under its native ID. Check for its venue before reading any transcript.
        identity = _peek_identity(bridge)
        if identity != target and not live:
            live = lookup("get_live_session", identity)
        if not live:
            live = next((s for s in lookup("list_live_sessions") or []
                         if _peek_identity(s) == identity), None)
        return _prefer_active_live(bridge, live), live
    if target and live and (target in _peek_ids(live) or _is_active_session(live)):
        return live, live

    owned = ([bridge] if bridge else []) + (lookup("list_sessions") or [])
    registered = ([live] if live else []) + (lookup("list_live_sessions") or [])
    live_by_id = {ident: s for s in reversed(registered) if (ident := _peek_identity(s))}
    sessions = owned + registered
    prioritized = [s for s in sessions if _is_active_session(s)] + [
        s for s in sessions if not _is_active_session(s)
    ]
    if target:
        exact = next((s for s in prioritized if target in _peek_ids(s)), None)
        if exact is None and any(s.get("worktree_id") == target for s in sessions):
            exact = _resolve_worktree_owner(client, target, prioritized)
            if exact is None:
                exact = next((s for s in prioritized if s.get("worktree_id") == target), None)
        if exact is None:
            exact = next((s for s in prioritized if s.get("agent_name") == target), None)
        if exact is None:
            name = target.removeprefix("codespace:")
            exact = next((s for s in prioritized if name and codespace_name(s) == name), None)
        if exact is not None:
            matched_live = live_by_id.get(_peek_identity(exact))
            return _prefer_active_live(exact, matched_live), matched_live

        matches: dict[str, dict[str, Any]] = {}
        for s in prioritized:
            if any(sid.startswith(target) for sid in _peek_ids(s)):
                matches.setdefault(_peek_identity(s), s)
        if len(matches) == 1:
            identity, session = next(iter(matches.items()))
            matched_live = live_by_id.get(identity)
            return _prefer_active_live(session, matched_live), matched_live
        if matches:
            print(f"[FAIL] ambiguous session prefix '{target}' (matches {', '.join(sorted(matches))})",
                  file=sys.stderr)
            raise _FatalPeekError(1)
    print(f"[FAIL] no session found for '{target}' (pass a session ID, worktree ID, or agent name)",
          file=sys.stderr)
    sys.exit(1)


def _overlay_live_stream(
    client: Any,
    live: dict[str, Any] | None,
    snap: dict[str, Any],
    args: argparse.Namespace,
) -> dict[str, Any]:
    """Best-effort merge of live ``driver-core`` represented events over disk peek."""
    from . import peek_snapshot as ps

    if live is None or not _is_active_session(live):
        return snap
    reader = getattr(client, "get_live_result_snapshot", None)
    if not callable(reader):
        return snap
    live_sid = _peek_session_id(live)
    if not live_sid:
        return snap
    recent = int(getattr(args, "recent", ps.DEFAULT_RECENT_MESSAGES))
    msg_chars = int(getattr(args, "message_chars", ps.DEFAULT_MESSAGE_CHARS))
    try:
        live_result = reader(
            live_sid,
            max_items=max(20, recent * 4),
            max_text_chars=12000,
        )
    except Exception:
        return snap
    if not isinstance(live_result, dict) or not live_result:
        return snap
    return ps.merge_live_represented_snapshot(
        snap,
        live_result,
        live_registration=live,
        recent_messages=recent,
        message_chars=msg_chars,
    )


def _peek_target(args: argparse.Namespace) -> tuple[dict[str, Any], str, str, str | None, dict[str, Any] | None]:
    """Return ``(session, session_id, agent, transcript_id, snapshot)``.

    The snapshot is None only when there was no transcript ID to consult.
    """
    from . import peek_snapshot as ps
    from . import target_exec as tx
    from .cli_ensure import resolve_ensure

    client = _core()._get_client(ensure=resolve_ensure(args, default=False))
    session, live = _resolve_peek_session(client, args.target)
    sid = _peek_session_id(session)
    agent = session.get("agent_name") or ""
    durable = session.get("durable_session_id")
    transcript_id = session.get("acp_session_id") or None
    if live is not None and _is_active_session(live):
        live_sid = _peek_session_id(live)
        if live_sid and (not transcript_id or (not _is_active_session(session) and transcript_id != live_sid)):
            transcript_id = live_sid
    if not transcript_id:
        if live is not None or session.get("mode") == "cli":
            native = live if live is not None else session
            transcript_id = durable or native.get("durable_session_id") or _peek_session_id(native) or None
        elif durable and durable != sid:
            transcript_id = durable
    if not transcript_id:
        return session, sid, agent, None, None

    target = live if live is not None and live.get("venue") is not None else session
    try:
        kind = tx.target_kind(target)
        if kind == "local":
            snap = ps.snapshot_local(
                transcript_id, tail_lines=args.tail, recent_messages=args.recent,
                message_chars=args.message_chars,
            )
        elif kind == "codespace":
            cmd = ps.build_peek_command(
                transcript_id, tail_lines=args.tail, recent_messages=args.recent,
                message_chars=args.message_chars,
            )
            out = tx.exec_bash_on_target(target, cmd, timeout=float(args.timeout))
            snap = ps.parse_peek_result(out)
        else:
            raise tx.TargetExecError(f"unsupported target transport: {kind!r}")
    except tx.TargetExecError as exc:
        print(f"[FAIL] peek transport error: {exc}", file=sys.stderr)
        sys.exit(1)
    snap = _overlay_live_stream(client, live, snap, args)
    return session, sid, agent, transcript_id, snap


def _cmd_peek(args: argparse.Namespace) -> None:
    from . import peek_snapshot as ps

    core = _core()
    session, sid, agent, transcript_id, snap = _peek_target(args)
    acp = session.get("acp_session_id") or None
    if snap is None:
        msg = f"session {sid} ({agent}): {_TRANSCRIPT_UNCONSULTED}"
        if args.json:
            core._json_out({"ok": False, "reason": msg, "session_id": sid, "agent": agent})
        else:
            print(f"[peek] {msg}")
        return
    verdict, reason = ps.reuse_verdict(snap, stale_after_seconds=float(args.stale_hours) * 3600)

    if args.json:
        snapshot = {**snap, "acp_session_id": acp} if "acp_session_id" in snap else snap
        core._json_out({"session_id": sid, "agent": agent, "acp_session_id": acp, "verdict": verdict, "verdict_reason": reason, "snapshot": snapshot})
        return

    print(f"  {sid}  ({agent})  [{session.get('status', '')}]")
    print(f"    acp:     {acp}" if acp else f"    transcript: {transcript_id}")
    print(f"    reuse:   {verdict.upper()} -- {reason}")
    if not snap.get("ok"):
        print(f"    (no snapshot: {snap.get('reason', '?')})")
        return
    life = snap.get("lifecycle") or {}
    usage = snap.get("usage") or {}
    print(f"    turns:   {snap.get('turns')}    model: {snap.get('model') or '?'}    size: {(snap.get('size_bytes') or 0) // 1024}k")
    print(f"    life:    started={_peek_iso(life.get('started_at'))}  resumed={_peek_iso(life.get('resumed_at'))}  shutdown={(life.get('last_shutdown') or {}).get('type') or 'none'}")
    print(f"    usage:   {_usage_line(usage)}")
    recent = snap.get("recent_messages") or []
    if recent:
        print("    recent:")
        for m in recent:
            role = (m.get("role") or "?")[:9].ljust(9)
            text = " ".join((m.get("text") or "").split())
            print(f"      {role} {text[:140]}")
    tools = snap.get("recent_tool_calls") or []
    if tools:
        print("    tools:   " + ", ".join(str(t.get("title", "?")) for t in tools[:6]))


def _cmd_presence(args: argparse.Namespace) -> None:
    """What a session is doing now, from its own transcript (see ``peek_snapshot``'s
    "Presence"): busy | awaiting_input | idle | absent | unknown."""
    core = _core()
    session, sid, agent, _, snap = _peek_target(args)
    if snap is None:
        presence = {"state": "unknown", "confidence": "scanned",
                    "reason": _TRANSCRIPT_UNCONSULTED}
    elif not snap.get("ok"):
        presence = {"state": "unknown", "confidence": "scanned",
                    "reason": snap.get("reason", "the transcript couldn't be read")}
    else:
        presence = snap.get("presence") or {"state": "unknown", "confidence": "scanned",
                                            "reason": "the transcript reader reported no presence"}
    if args.json:
        core._json_out({"session_id": sid, "agent": agent, "acp_session_id": session.get("acp_session_id") or None, "presence": presence,
                        "observed_at": snap.get("mtime") if snap else None})
        return
    when = f" since {_peek_iso(presence.get('last_event_at'))}" if presence.get("last_event_at") else ""
    mode = f", {presence['mode']}" if presence.get("mode") else ""
    print(f"  {sid}  ({agent}): {presence.get('state')}{when} -- {presence.get('reason')}{mode}")


def _usage_line(usage: dict[str, Any]) -> str:
    if not usage.get("reported"):
        return f"not reported ({usage.get('reason') or 'no usage in the transcript'})"
    def shown(value: Any) -> Any:
        return "not reported" if value is None else value
    tokens = usage.get("tokens")
    toks = (", tokens " + " ".join(f"{k}={shown(v)}" for k, v in tokens.items())) if tokens else ""
    newest = (usage.get("reported_at"), usage.get("source"))
    older = [f"{label} as of {_peek_iso(o.get('at'))}, {o.get('source')}"
             for key, label in (("premium_requests", "premium"), ("nano_aiu", "nanoAiu"))
             if (o := (usage.get("from") or {}).get(key)) and (o.get("at"), o.get("source")) != newest]
    return (f"premium={shown(usage.get('premium_requests'))} nanoAiu={shown(usage.get('nano_aiu'))}"
            f"{toks} (as of {_peek_iso(newest[0])}, {newest[1]}{''.join('; ' + n for n in older)})")


def _cmd_usage(args: argparse.Namespace) -> None:
    """What sessions reported spending, from their own transcripts (cumulative over each
    session's life). Unreported is shown as such, never as zero; the rollup sums only
    what was reported and says how many sessions that covers."""
    core = _core()
    rows = []
    for target in args.targets:
        args.target = target
        try:
            session, sid, agent, _, snap = _peek_target(args)
        except _FatalPeekError:
            raise
        except SystemExit:  # its reason is already on stderr; the other targets still count
            rows.append({"session_id": "", "agent": target, "acp_session_id": None, "usage": {
                "reported": False, "reason": "the session or its transcript couldn't be found or read"}})
            continue
        if snap is None:
            usage = {"reported": False, "reason": _TRANSCRIPT_UNCONSULTED}
        elif not snap.get("ok"):
            usage = {"reported": False, "reason": snap.get("reason", "the transcript couldn't be read")}
        else:
            usage = snap.get("usage") or {"reported": False, "reason": "the transcript reader reported no usage"}
        rows.append({"session_id": sid, "agent": agent, "acp_session_id": session.get("acp_session_id") or None, "usage": usage})
    reported = [r["usage"] for r in rows if r["usage"].get("reported")]

    def total(key: str) -> dict[str, Any]:
        values = [u.get(key) for u in reported if u.get(key) is not None]
        return {"value": sum(values) if values else None, "coverage": f"{len(values)}/{len(rows)}"}

    rollup: dict[str, Any] = {"premium_requests": total("premium_requests"), "nano_aiu": total("nano_aiu"),
              "sessions": len(rows), "reported": len(reported)}
    if args.json:
        core._json_out({"sessions": rows, "rollup": rollup})
        return
    for r in rows:
        print(f"  {r['session_id']}  ({r['agent']}): {_usage_line(r['usage'])}")
    if len(rows) > 1:
        print(f"  total: premium={rollup['premium_requests']['value']} "
              f"(reported by {rollup['premium_requests']['coverage']} sessions), "
              f"nanoAiu={rollup['nano_aiu']['value']} ({rollup['nano_aiu']['coverage']})")


def _cmd_drain(args: argparse.Namespace) -> None:
    from .client import BridgeClientError

    core = _core()
    client = core._get_client()
    try:
        res = client.drain(timeout=args.timeout, poll=args.poll, force=args.force)
    except BridgeClientError as exc:
        print(f"[FAIL] {exc.detail}", file=sys.stderr)
        sys.exit(1)

    if args.json:
        core._json_out(res)
    else:
        busy = res.get("busy_sessions", [])
        if res.get("clean"):
            print("Drain complete: no busy sessions remain.")
        elif res.get("forced"):
            print(f"[WARN] Drain forced past {len(busy)} busy session(s): {', '.join(busy)}")
        else:
            print(f"[WARN] Drain timed out; {len(busy)} session(s) still busy: {', '.join(busy)}")
    if not res.get("drained"):
        sys.exit(2)


def _cmd_undrain(args: argparse.Namespace) -> None:
    from .client import BridgeClientError

    core = _core()
    client = core._get_client()
    try:
        client.undrain()
    except BridgeClientError as exc:
        print(f"[FAIL] {exc.detail}", file=sys.stderr)
        sys.exit(1)
    print("Drain gate released; accepting new work.")


def _cmd_session_usage(args: argparse.Namespace) -> None:
    from .cli_ensure import resolve_ensure

    core = _core()
    client = core._get_client(ensure=resolve_ensure(args, default=False))
    usage = client.get_session_usage(args.session_id)
    if args.json:
        core._json_out(usage)
        return

    ctx_size = usage.get("context_size")
    ctx_used = usage.get("context_used")
    ctx_pct = usage.get("context_pct")
    model = usage.get("usage_model") or "(unknown)"
    last_at = usage.get("last_usage_at") or ""
    turns = usage.get("turn_count", 0)
    status = usage.get("status", "")

    print(f"Session:  {args.session_id} ({status})")
    print(f"Model:    {model}")
    print(f"Turns:    {turns}")
    if ctx_size and ctx_used is not None:
        print(f"Context:  {ctx_used:,} / {ctx_size:,} tokens ({ctx_pct}%)")
        bar_width = 30
        filled = int(bar_width * ctx_used / ctx_size)
        bar = "#" * filled + "-" * (bar_width - filled)
        print(f"          [{bar}]")
    else:
        print("Context:  (no usage data yet)")
    if last_at:
        print(f"Updated:  {core._short_dt(last_at)}")


def register_session_maintenance_commands(sub: argparse._SubParsersAction[Any]) -> None:
    from .cli_ensure import add_ensure_arguments
    from .target_resolution_cli import command as targets_command

    targets_p = sub.add_parser(
        "targets", help="List registered sessions and every discovered workspace",
        allow_abbrev=False,
    )
    add_ensure_arguments(targets_p, suppress_default=True)
    target_mode = targets_p.add_mutually_exclusive_group()
    target_mode.add_argument("--refresh", action="store_true", help="Refresh workspace discovery")
    target_mode.add_argument(
        "--discover-mux", nargs=2, metavar=("SESSION", "INCARNATION"),
        help="Observe an independent mux pin in the explicitly selected native scope",
    )
    targets_p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    targets_p.set_defaults(func=targets_command)

    sessions_p = sub.add_parser("sessions", help="List sessions, Session Hosts and every discovered worktree")
    add_ensure_arguments(sessions_p, suppress_default=True)
    sessions_p.add_argument("--status", help="Filter by status")
    session_mode = sessions_p.add_mutually_exclusive_group()
    session_mode.add_argument(
        "--owned-only", action="store_true",
        help="Use the legacy ACP-owned session listing and JSON array",
    )
    session_mode.add_argument(
        "--all-sources", action="store_true",
        help="Include every source in JSON output using the typed catalog envelope",
    )
    sessions_p.set_defaults(func=_cmd_sessions)

    peek_p = sub.add_parser(
        "peek",
        help="Copilot-free peek at a target's current session transcript (events.jsonl snapshot + reuse-worthiness) without launching ACP",
    )
    peek_p.add_argument("target", help=_PEEK_SELECTOR_HELP)
    peek_p.add_argument("--tail", type=int, default=400, help="Trailing events.jsonl lines to scan (default 400)")
    peek_p.add_argument("--recent", type=int, default=8, help="Recent user+assistant messages / tool calls to surface (default 8)")
    peek_p.add_argument("--message-chars", dest="message_chars", type=int, default=400, help="Max chars per surfaced message (default 400)")
    peek_p.add_argument("--timeout", type=float, default=90.0, help="Remote read timeout seconds for a codespace target (default 90)")
    peek_p.add_argument("--stale-hours", dest="stale_hours", type=float, default=6.0, help="Age past which a session is 'cold' in the verdict (default 6h)")
    peek_p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON.")
    peek_p.set_defaults(func=_cmd_peek)

    presence_p = sub.add_parser(
        "presence",
        help="What a session is doing now -- busy | awaiting_input | idle | absent | unknown -- "
             "read from its own events.jsonl (never self-reported), without launching ACP",
    )
    presence_p.add_argument("target", help=_PEEK_SELECTOR_HELP)
    presence_p.add_argument("--tail", type=int, default=400, help="Trailing events.jsonl lines to scan (default 400)")
    presence_p.add_argument("--timeout", type=float, default=90.0, help="Remote read timeout seconds for a codespace target (default 90)")
    # SUPPRESS: never overwrite the top-level --json ('agent-bridge --json presence <t>').
    presence_p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON.")
    presence_p.set_defaults(func=_cmd_presence, recent=1, message_chars=1)

    spend_p = sub.add_parser(
        "usage",
        help="What sessions reported spending (premium requests, AIU, and tokens at shutdown), from "
             "their own events.jsonl; unreported is shown as such, never as zero (context-window "
             "use is session-usage)",
    )
    spend_p.add_argument("targets", nargs="+", metavar="target",
                         help=_PEEK_SELECTOR_HELP)
    spend_p.add_argument("--timeout", type=float, default=90.0,
                         help="Remote read timeout seconds per codespace target (default 90)")
    # SUPPRESS: never overwrite the top-level --json ('agent-bridge --json usage <t>').
    spend_p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON.")
    spend_p.set_defaults(func=_cmd_usage, tail=1, recent=1, message_chars=1)

    gc_p = sub.add_parser("gc", help="Garbage-collect aged terminal/disconnected sessions and compact the sessions.db (reclaims freelist bloat)")
    gc_p.set_defaults(func=_cmd_gc)

    drain_p = sub.add_parser("drain", help="Stop accepting new sessions/turns and wait for in-flight work to settle (zero-downtime pre-swap step)")
    drain_p.add_argument("--timeout", type=float, default=300.0, metavar="SECONDS", help="Max seconds to wait for busy sessions to settle (default 300).")
    drain_p.add_argument("--poll", type=float, default=1.0, metavar="SECONDS", help="Poll interval while waiting (default 1.0).")
    drain_p.add_argument("--force", action="store_true", help="Proceed (exit 0) even if busy sessions remain at timeout.")
    drain_p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON.")
    drain_p.set_defaults(func=_cmd_drain)

    undrain_p = sub.add_parser("undrain", help="Release the drain gate -- resume accepting new work (cutover rollback)")
    undrain_p.set_defaults(func=_cmd_undrain)

    usage_p = sub.add_parser("session-usage", help="Show context window usage for a session")
    usage_p.add_argument("session_id", help="Session ID")
    usage_p.set_defaults(func=_cmd_session_usage)
