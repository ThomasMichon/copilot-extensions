"""Session status and inspection presentation for the service CLI."""

from __future__ import annotations

import argparse
import sys
from typing import Any


def _cmd_session_status(args: argparse.Namespace) -> None:
    from .cli_ensure import resolve_ensure
    from .client import BridgeClientError
    from .service_start_cli import _core

    core = _core()
    client = core._get_client(ensure=resolve_ensure(args, default=False))
    sid = args.session_id
    try:
        if getattr(args, "full", False):
            if getattr(args, "worktree_writer", False):
                core._json_out(client.get_session(sid, worktree_writer=True))
            else:
                core._json_out(client.get_session(sid))
            return
        st = client.get_session_status(sid, caller_id=core._caller_id_for(args))
    except BridgeClientError as exc:
        if exc.status == 404 and getattr(args, "json", False) and getattr(args, "full", False):
            core._json_out({
                "outcome": "refused_unavailable", "reason": "native_session_unavailable",
                "target": sid,
            })
            sys.exit(1)
        if exc.status == 404:
            print(f"[FAIL] Session {sid} not found", file=sys.stderr)
        else:
            print(f"[FAIL] {exc.detail}", file=sys.stderr)
        sys.exit(1)

    if getattr(args, "command", None) == "inspect" and "inspection" not in st:
        st = {**st, "inspection": {
            "contract": "agent-bridge.session-inspection", "version": 1,
            "state": "unsupported", "reason": "serving-daemon-has-no-inspection",
        }}
    if getattr(args, "json", False):
        core._json_out(st)
        return

    print(f"  {sid}  ({st.get('name', '')})  [{st.get('status', '')}]")
    print(f"    Agent:   {st.get('agent_name') or '(none)'}")
    if st.get("usage_model"):
        print(f"    Model:   {st['usage_model']}")
    if st.get("caller_id"):
        print(f"    Caller:  {st['caller_id']}")
    print(f"    Turns:   {st.get('turn_count', 0)}    Updated: {core._short_dt(st.get('updated_at'))}")
    live = core._liveness_line(st)
    if live:
        print(f"    Liveness: {live}")
    pct = st.get("context_pct")
    if pct is not None:
        print(f"    Context: {round(pct)}%")

    head = st.get("head_id", 0)
    acked = st.get("last_acked_id", 0)
    behind = st.get("behind", 0)
    if behind:
        hint = min(behind, 50)
        print(f"    Cursor:  {acked}/{head}  ({behind} new -- `read {sid} --tail {hint}` to view, `read {sid}` to consume)")
    else:
        print(f"    Cursor:  {acked}/{head}  (caught up)")

    active = st.get("active_tool")
    if active:
        elapsed = active.get("elapsed_s")
        el = f" ({round(elapsed)}s)" if elapsed is not None else ""
        print(f"    Running: {active.get('title') or 'tool'}{el}")
        if active.get("command"):
            print(f"             {active['command']}")
    else:
        print("    Running: (idle -- no tool in flight)")

    progress = st.get("progress") or {}
    if progress:
        markers = "  ".join(f"{k}={v}" for k, v in progress.items())
        print(f"    Progress: {markers}")

    pending = st.get("pending_ask_user") or []
    for q in pending:
        msg = (q.get("message") or "").strip().replace("\n", " ")
        if len(msg) > 200:
            msg = msg[:197] + "..."
        print(f"    ASK:     {msg}")
        fields = _ask_user_fields(q.get("requested_schema"))
        if fields:
            print(f"             fields: {fields}")
        tcid = q.get("tool_call_id") or ""
        print(
            f"             answer: `agent-bridge answer {sid} --field <key>=<value> …"
            + (
                f" --request-id {q['request_id']}" if q.get("request_id")
                else (f" (--tool-call-id {tcid})" if len(pending) > 1 else "")
            )
            + "`"
        )

    k = getattr(args, "steps", 0) or 0
    if k > 0 and head:
        events = client.read_range(sid, start=max(1, head - k + 1), end=head)
        out = core._make_renderer(args).render_events(events)
        if out and out.strip():
            print("    Recent:")
            for line in out.rstrip().splitlines():
                print(f"      {line}")


def _ask_user_fields(schema: Any) -> str:
    try:
        props = (schema or {}).get("properties") or {}
        required = set((schema or {}).get("required") or [])
    except Exception:
        return ""
    parts: list[str] = []
    for key, spec in props.items():
        spec = spec if isinstance(spec, dict) else {}
        typ = spec.get("type", "string")
        star = "*" if key in required else ""
        choices = spec.get("enum")
        if not choices and isinstance(spec.get("items"), dict):
            choices = spec["items"].get("enum")
        if choices:
            parts.append(f"{key}{star}={'|'.join(str(c) for c in choices)}")
        else:
            parts.append(f"{key}{star}({typ})")
    return "  ".join(parts)
