"""Copilot-free session **peek**: distill a target's ``events.jsonl`` to a snapshot.

The "is the most-recent head session on this target worth reusing?" primitive.
Instead of launching ``copilot --acp`` (which can stall on the ACP resume race,
dotfiles#1422), we read the Copilot CLI's own per-session transcript
(``~/.copilot/session-state/<transcript_session_id>/events.jsonl``) directly and distill
a compact, ingestible snapshot: lifecycle/health, the recent message tail, a
high-level tool-call summary, usage, and a coarse reuse-worthiness verdict.

Transport-agnostic: this module only builds the remote driver command + parses
its result. The actual exec (local subprocess vs. ``agent-codespaces ssh
--remote-cmd`` for a codespace) is the caller's job via the transport-exec seam,
mirroring how ``ai_plugin_staging`` ships a stdlib driver and reads a marker line.

``events.jsonl`` schema (one JSON object per line), verified 2026-08-13:
``{type, data, id, timestamp, parentId}`` with ``type`` in {``session.start``,
``session.resume``, ``session.model_change``, ``system.message``,
``user.message``, ``assistant.turn_start``, ``assistant.message``,
``assistant.turn_end``, ``session.usage_checkpoint``, ``session.shutdown``}.
Files range ~66 KB–2.2 MB, so the driver reads only the **tail**.

**Presence** (``snapshot["presence"]``): what the session is doing now, read from
the transcript since its last root start, resume, or reset -- never from
self-reported activity. ``busy`` when the last presence-bearing event is
``user.message``, ``assistant.turn_start``, ``tool.execution_start``/``complete``
or ``permission.completed`` (or is a sub-agent's ``assistant.turn_end``, carrying
``agentId`` on the event (or legacy ``data.agentId`` / ``data.parentToolCallId``):
the parent turn is still taking in its result); ``awaiting_input`` while a root permission
request or a root ``ask_user`` call, ``user_input.requested``, or
``elicitation.requested`` is unanswered (cleared by completion or root ``abort`` /
``session.idle`` / ``assistant.idle``), or when a turn ended
(``assistant.turn_end``) in an interactive session; ``idle`` after explicit
root idle or when a turn ended in an autopilot (or headless) session -- the mode is the latest of
``session.mode_changed``, and ``agentMode`` on ``user.message`` /
``permission.requested``, defaulting to interactive; ``absent`` after
``session.shutdown``; ``unknown`` when no such event follows the boundary, when
no boundary is found at all (a truncated transcript) or within the newest 64 MiB
(an older input request or mode signal could be unread), or when the last
line is partial or malformed. The
transcript is read backward in blocks to that boundary, never cut at a fixed
tail. Every other event carries no presence signal.
Confidence is ``scanned``, except an ended turn with no mode signal since the
boundary, which is assumed interactive and marked ``heuristic``. Event names verified against Copilot CLI 1.0.92
transcripts.

**Usage** (``snapshot["usage"]``): Copilot's ``totalPremiumRequests`` /
``totalNanoAiu`` are cumulative over the session's life (across resumes), so each
figure is the newest ``session.usage_checkpoint`` / ``session.shutdown`` that
reports it, read backward to the start of the transcript if need be (no cap), and
keeps its own provenance (``from``); token counts come only from a shutdown that is
the newest report. Unreported is ``None`` or ``{"reported": false}``, never zero.
"""

from __future__ import annotations

import base64
import json
import math
import shlex
from typing import Any

from agent_procutil import no_window_kwargs

# Marker the remote driver prefixes its single JSON result line with, so the
# caller can extract it from surrounding login-shell / hook noise.
RESULT_MARKER = "PEEK_JSON:"

# Default number of trailing events.jsonl lines the driver scans, and how many
# recent messages / tool calls to surface in the snapshot.
DEFAULT_TAIL_LINES = 400
DEFAULT_RECENT_MESSAGES = 8
DEFAULT_MESSAGE_CHARS = 400

# Remote stdlib driver. argv: [1]=session dir (…/session-state/<transcript_session_id>),
# [2]=tail-lines, [3]=recent-messages, [4]=message-chars. agent-bridge names the
# CURRENT session's dir explicitly from its recorded transcript ID -- no
# newest-by-mtime sweep across session-state. Emits exactly one ``RESULT_MARKER``
# line with the snapshot. Never throws to the channel: any failure yields
# ``{"ok": false, ...}``.
_DRIVER = r'''
import sys, os, json, collections

MARKER = "%(marker)s"

def emit(obj):
    # ASCII-escaped: survives any stdout encoding (a Windows child's is often cp1252).
    print(MARKER + json.dumps(obj))

def main():
    sdir = sys.argv[1]
    tail_lines = int(sys.argv[2])
    n_recent = int(sys.argv[3])
    msg_chars = int(sys.argv[4])

    ef = os.path.join(sdir, "events.jsonl")
    try:
        size = os.path.getsize(ef)
        mtime = os.path.getmtime(ef)
    except OSError:
        emit({"ok": False, "reason": "events.jsonl unreadable", "session_dir": sdir})
        return

    # Read only the tail: seek to a bounded window from the end, keep last N lines.
    window = min(size, 1_500_000)
    try:
        with open(ef, "rb") as fh:
            if size > window:
                fh.seek(size - window)
                fh.readline()  # drop the partial first line
            raw = fh.read().decode("utf-8", "replace")
    except OSError:
        emit({"ok": False, "reason": "events.jsonl read error", "session_dir": sdir})
        return

    all_lines = [ln for ln in raw.split("\n") if ln.strip()]  # JSONL: "\n" only, not U+2028 etc.
    lines = all_lines[-tail_lines:]
    evs = []
    last_line_bad = False
    for ln in lines:
        try:
            evs.append(json.loads(ln))
            last_line_bad = False
        except Exception:
            last_line_bad = True

    types = collections.Counter(e.get("type", "?") for e in evs)
    started = resumed = last_shutdown = None
    model = None
    last_ts = None
    recent = []
    tools = []
    for e in evs:
        t = e.get("type"); d = e.get("data") or {}; ts = e.get("timestamp")
        if ts:
            last_ts = ts
        if t == "session.start":
            started = ts
        elif t == "session.resume":
            resumed = ts
        elif t == "session.model_change":
            model = (
                d.get("modelId") or d.get("newModel") or d.get("model")
                or d.get("id") or d.get("name") or model
            )
        elif t == "session.usage_record":
            usage_rec = d.get("usage")
            if isinstance(usage_rec, dict) and usage_rec.get("model"):
                model = usage_rec.get("model") or model
        elif t == "assistant.usage":
            if d.get("model"):
                model = d.get("model") or model
        elif t == "session.shutdown":
            last_shutdown = {"at": ts, "type": d.get("shutdownType")}
        elif t == "session.usage_checkpoint":
            if not model:
                mcs = d.get("modelCacheState")
                if isinstance(mcs, list) and mcs and isinstance(mcs[0], dict):
                    model = mcs[0].get("modelId") or model
        elif t in ("user.message", "assistant.message"):
            txt = _msg_text(d)
            if txt:
                role = "user" if t == "user.message" else "assistant"
                recent.append({"role": role, "at": ts,
                               "text": txt[:msg_chars] + ("..." if len(txt) > msg_chars else "")})
        elif t in ("tool_call", "assistant.tool_call", "tool.call") or "tool" in (t or ""):
            title = d.get("title") or d.get("name") or d.get("tool") or ""
            kind = d.get("kind") or d.get("status") or ""
            if title or kind:
                tools.append({"title": str(title)[:120], "kind": str(kind)[:40]})

    if not model:
        model = model_of(ef, size)
    if len(recent) < n_recent:
        recent = recent_messages_of(ef, size, n_recent, msg_chars)

    turns = types.get("user.message", 0)
    clean = bool(last_shutdown and last_shutdown.get("type") == "routine")
    # A session whose last lifecycle mark is a resume with no subsequent clean
    # shutdown, or that ends mid-turn, is a stall/cold-reuse risk.
    resume_after_shutdown = bool(resumed and (not last_shutdown or (last_shutdown.get("at") or "") < (resumed or "")))

    emit({
        "ok": True,
        "session_dir": sdir,
        "acp_session_id": os.path.basename(sdir),
        "events_file": ef,
        "size_bytes": size,
        "mtime": mtime,
        "last_activity_at": last_ts,
        "model": model,
        "type_counts": dict(types),
        "turns": turns,
        "lifecycle": {"started_at": started, "resumed_at": resumed,
                      "last_shutdown": last_shutdown, "clean_shutdown": clean,
                      "resume_without_clean_shutdown": resume_after_shutdown},
        "recent_messages": recent[-n_recent:],
        "recent_tool_calls": tools[-n_recent:],
        "usage": usage_of(ef, size),
        "presence": presence_of(ef, size, last_line_bad),
    })


# Presence from the transcript (see the module docstring's "Presence" section).
BUSY = ("user.message", "assistant.turn_start", "tool.execution_start",
        "tool.execution_complete", "permission.completed")
SETTLED = ("assistant.turn_end",)
BOUNDARY = ("session.start", "session.resume", "session.reset")
INPUT_REQUESTED = ("user_input.requested", "elicitation.requested")
INPUT_COMPLETED = ("user_input.completed", "elicitation.completed")
IDLE = ("session.idle", "assistant.idle")
INPUT_CLEARED = ("abort",) + IDLE

RELEVANT = (BUSY + SETTLED + BOUNDARY + INPUT_REQUESTED + INPUT_COMPLETED + INPUT_CLEARED
            + ("session.shutdown", "permission.requested", "session.mode_changed"))

SCAN_BLOCK = 1 << 20
# How far back to look for the session boundary (overridable for tests).
SCAN_CAP = int(os.environ.get("AGENT_BRIDGE_PRESENCE_SCAN_CAP", 64 << 20))

def _lines_back(ef, size, cap=None):
    """The transcript's lines, newest first, read backward in blocks (at most *cap*
    bytes, :data:`SCAN_CAP` by default)."""
    cap = SCAN_CAP if cap is None else cap
    pos, carry, scanned = size, b"", 0
    with open(ef, "rb") as fh:
        while pos > 0 and scanned < cap:
            n = min(SCAN_BLOCK, pos, cap - scanned)
            pos -= n
            fh.seek(pos)
            chunk = fh.read(n) + carry
            scanned += n
            parts = chunk.split(b"\n")
            carry = parts[0] if pos > 0 else b""
            for raw in reversed(parts[1:] if pos > 0 else parts):
                yield raw.decode("utf-8", "replace")

def _events_back(ef, size, types, cap=None):
    """Events of *types*, newest first. A cheap substring prefilter, then the parsed
    ``type`` decides -- an event name appearing as a payload value is not that event."""
    for ln in _lines_back(ef, size, cap):
        if not any('"' + t + '"' in ln for t in types):
            continue
        try:
            e = json.loads(ln)
        except Exception:
            continue
        if isinstance(e, dict) and e.get("type") in types:
            yield e

def _nested(event, data):
    return bool(event.get("agentId") or data.get("agentId") or data.get("parentToolCallId"))

def _root_boundary(event):
    data = event.get("data")
    return event.get("type") in BOUNDARY and not _nested(event, data if isinstance(data, dict) else {})

def scan_back(ef, size):
    """Presence-relevant events from the end of the transcript back to its latest
    session boundary (newest last), read backward in blocks so a long session's
    unanswered input request or mode signal is never cut off by a fixed tail.
    A cheap substring prefilter, then the parsed ``type`` decides -- an event name
    appearing as a payload value is not that event. Returns ``(events, complete)``;
    *complete* is True only when a boundary was found: with none (a truncated file,
    or none within :data:`SCAN_CAP` bytes) the events since the session started are
    not all known, and presence is ``unknown`` whatever the file's size."""
    out = []
    for e in _events_back(ef, size, RELEVANT):
        out.append(e)
        if _root_boundary(e):
            out.reverse()
            return out, True
    out.reverse()
    return out, False

USAGE = ("session.usage_checkpoint", "session.shutdown")
MODEL_EVENTS = ("session.model_change", "session.usage_record", "assistant.usage", "session.usage_checkpoint")
MSG_EVENTS = ("user.message", "assistant.message")
TOKENS = ("input", "output", "cache_read", "cache_write")


def _msg_text(d):
    if not isinstance(d, dict):
        return ""
    txt = d.get("text")
    if txt is None:
        c = d.get("content")
        if isinstance(c, str):
            txt = c
        elif isinstance(c, list):
            parts = [p.get("text", "") for p in c if isinstance(p, dict)]
            txt = "".join(parts)
    return (txt or "").strip()


def model_of(ef, size):
    for e in _events_back(ef, size, MODEL_EVENTS):
        t = e.get("type")
        d = e.get("data") if isinstance(e.get("data"), dict) else {}
        if t == "session.model_change":
            m = d.get("modelId") or d.get("newModel") or d.get("model") or d.get("id") or d.get("name")
            if m:
                return m
        elif t == "session.usage_record":
            u = d.get("usage")
            if isinstance(u, dict) and u.get("model"):
                return u.get("model")
        elif t == "assistant.usage" and d.get("model"):
            return d.get("model")
        elif t == "session.usage_checkpoint":
            mcs = d.get("modelCacheState")
            if isinstance(mcs, list) and mcs and isinstance(mcs[0], dict) and mcs[0].get("modelId"):
                return mcs[0].get("modelId")
    return None


def recent_messages_of(ef, size, n_recent, msg_chars):
    found = []
    cap = min(size, 8 << 20)
    for e in _events_back(ef, size, MSG_EVENTS, cap=cap):
        txt = _msg_text(e.get("data"))
        if not txt:
            continue
        role = "user" if e.get("type") == "user.message" else "assistant"
        found.append({"role": role, "at": e.get("timestamp"),
                      "text": txt[:msg_chars] + ("..." if len(txt) > msg_chars else "")})
        if len(found) >= n_recent:
            break
    found.reverse()
    return found

def _num(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None

def usage_of(ef, size):
    """What the session reported spending so far. Copilot's totals are cumulative over
    the session's whole life (they carry across resumes), so each figure is the newest
    ``session.usage_checkpoint`` / ``session.shutdown`` that reports it -- read back to
    the start of the transcript if need be (no cap: a long stretch with no report must
    not read as none), stopping once every figure is found. Each figure keeps its own
    provenance (``from``: when and which kind of report). A figure no event reports is
    ``None`` (not reported), never zero; token counts come only from a shutdown that is
    itself the newest report."""
    newest, found, origin = None, {}, {}
    for e in _events_back(ef, size, USAGE, cap=size):
        d = e.get("data") if isinstance(e.get("data"), dict) else {}
        kind = "shutdown" if e.get("type") == "session.shutdown" else "checkpoint"
        if newest is None:
            newest, details = e, d.get("tokenDetails")
        for key, field in (("premium_requests", "totalPremiumRequests"), ("nano_aiu", "totalNanoAiu")):
            if key not in found and _num(d.get(field)) is not None:
                found[key] = _num(d.get(field))
                origin[key] = {"at": e.get("timestamp"), "source": kind}
        if len(found) == 2:
            break
    if newest is None:
        return {"reported": False, "reason": "no usage checkpoint or shutdown in the transcript"}
    shutdown = newest.get("type") == "session.shutdown"
    tokens = {k: _num((details.get(k) or {}).get("tokenCount") if isinstance(details.get(k), dict) else None)
              for k in TOKENS} if shutdown and isinstance(details, dict) else None
    if tokens is not None:
        origin["tokens"] = {"at": newest.get("timestamp"), "source": "shutdown"}
    return {"reported": True, "reported_at": newest.get("timestamp"),
            "source": "shutdown" if shutdown else "checkpoint",
            "premium_requests": found.get("premium_requests"), "nano_aiu": found.get("nano_aiu"),
            "tokens": tokens, "from": origin}

def presence_of(ef, size, last_line_bad):
    evs, complete = scan_back(ef, size)
    return presence(evs, last_line_bad, complete)

def presence(evs, last_line_bad, complete=True):
    def out(state, reason, last=None, mode=None, pending=0, confidence="scanned"):
        return {"state": state, "confidence": confidence, "reason": reason,
                "last_event": (last or {}).get("type"), "last_event_at": (last or {}).get("timestamp"),
                "mode": mode, "pending_permissions": pending}
    if last_line_bad:
        return out("unknown", "the transcript's last line is partial or malformed")
    if not complete:  # an older input request or mode signal may be unread
        return out("unknown", "no session start or resume/reset found in the transcript (read back up "
                   "to %%d bytes)" %% SCAN_CAP)
    start = 0
    for i, e in enumerate(evs):
        if _root_boundary(e):
            start = i
    mode = None
    pending = {}
    pending_asks = set()
    ask_call_ids = set()
    pending_inputs = set()
    last = None
    busy = False
    for e in evs[start:]:
        t = e.get("type")
        d = e.get("data") if isinstance(e.get("data"), dict) else {}
        subagent = _nested(e, d)
        if subagent and t in ("permission.requested", "permission.completed"):
            continue
        if subagent and not busy:
            continue
        if t == "session.mode_changed" and d.get("newMode"):
            mode = d.get("newMode")
        elif t in ("user.message", "permission.requested") + INPUT_REQUESTED and d.get("agentMode"):
            mode = d.get("agentMode")
        if t == "permission.requested":
            pending[d.get("requestId") or e.get("id")] = e
        elif t == "permission.completed":
            request = d.get("requestId")
            if not isinstance(request, str) or pending.pop(request, None) is None:
                continue
            if not busy and last is not None and last.get("type") in SETTLED + IDLE + ("session.shutdown",):
                continue
        if not subagent:
            call_id = d.get("toolCallId")
            request_id = d.get("requestId")
            if t == "tool.execution_start" and d.get("toolName") == "ask_user":
                pending_asks.add(call_id or e.get("id"))
                if call_id:
                    ask_call_ids.add(call_id)
            elif t == "tool.execution_complete" and call_id and (
                call_id in pending_asks or call_id in ask_call_ids
            ):
                pending_asks.discard(call_id)
                ask_call_ids.discard(call_id)
                # A late answer or post-cancellation completion must not restart a settled/shut-down turn.
                if not busy and last is not None and last.get("type") in SETTLED + IDLE + ("session.shutdown",):
                    continue
            elif t in INPUT_REQUESTED:
                pending_inputs.add((t.partition(".")[0], request_id or call_id or e.get("id")))
                if last is None:
                    busy = True
                last = e
            elif t in INPUT_CLEARED:
                pending.clear()
                pending_asks.clear()
                pending_inputs.clear()
                if t in IDLE:
                    last, busy = e, False
            elif t in INPUT_COMPLETED:
                family = t.partition(".")[0]
                if request_id:
                    pending_inputs.discard((family, request_id))
                if call_id:
                    pending_inputs.discard((family, call_id))
                # A late response must not restart a turn that has already ended.
                if last is None or busy:
                    last = e
                    busy = True
        if t in BUSY or t in SETTLED or t == "session.shutdown" or t == "permission.requested":
            last = e
            # A sub-agent's turn end does not settle its parent.
            busy = t in BUSY or (t in SETTLED and subagent)
    if last is None:
        return out("unknown", "no presence-bearing event since the session started", mode=mode)
    kind = last.get("type")
    if kind == "session.shutdown":
        return out("absent", "the session shut down", last, mode)
    if pending:
        return out("awaiting_input", "a permission request is unanswered", last, mode, len(pending))
    if pending_asks or pending_inputs:
        return out("awaiting_input", "an ask_user request is unanswered", last, mode)
    if kind in IDLE:
        return out("idle", "the root session explicitly reported idle", last, mode)
    if busy:
        return out("busy", "mid-turn", last, mode)
    if mode in ("autopilot", "headless"):
        return out("idle", "the turn ended (autopilot: nothing is asked of a human)", last, mode)
    if mode is None:
        return out("awaiting_input", "the turn ended; no mode signal, so assumed interactive", last,
                   "interactive", confidence="heuristic")
    return out("awaiting_input", "the turn ended and the session is interactive", last, mode)

try:
    main()
except Exception as exc:  # never break the channel
    print(MARKER + json.dumps({"ok": False, "reason": "driver error: %%s" %% exc}))
''' % {"marker": RESULT_MARKER}


def default_session_state_root() -> str:
    """The Copilot CLI per-session transcript root on the *target*.

    ``$HOME`` is resolved on the target by the shell, so this returns a shell
    expression, not a host-resolved path.
    """
    return "$HOME/.copilot/session-state"


def build_peek_command(
    acp_session_id: str,
    *,
    session_state_root: str | None = None,
    tail_lines: int = DEFAULT_TAIL_LINES,
    recent_messages: int = DEFAULT_RECENT_MESSAGES,
    message_chars: int = DEFAULT_MESSAGE_CHARS,
) -> str:
    """Bash to base64-ship + run the distiller against the CURRENT session's dir.

    ``acp_session_id`` is the Copilot transcript ID recorded for the target;
    its transcript lives at
    ``<session_state_root>/<acp_session_id>/events.jsonl`` on the target. No
    newest-by-mtime sweep -- the caller names the current session explicitly.

    Robust to login-shell noise and quoting: the driver is base64-encoded and
    decoded on the target, run under ``python3`` (falling back to ``python``).
    Never aborts the channel: on any failure it emits an empty result marker.
    """
    if not acp_session_id or any(
        ch not in "abcdefABCDEF0123456789-._" for ch in acp_session_id
    ):
        raise ValueError(f"implausible acp_session_id: {acp_session_id!r}")
    root = session_state_root or default_session_state_root()
    # root may contain ``$HOME`` -> keep it inside double quotes so the target
    # shell expands it; acp_session_id is validated above.
    session_dir = f'{root}/{acp_session_id}'
    b64 = base64.b64encode(_DRIVER.encode("utf-8")).decode("ascii")
    empty = f'{RESULT_MARKER}{{"ok": false, "reason": "no python or driver failed"}}'
    return (
        f'PY=$(command -v python3 || command -v python); '
        f'if [ -n "$PY" ]; then '
        f'printf %s {shlex.quote(b64)} | base64 -d | "$PY" - "{session_dir}" '
        f'{int(tail_lines)} {int(recent_messages)} {int(message_chars)} '
        f'2>/dev/null || echo {shlex.quote(empty)}; '
        f'else echo {shlex.quote(empty)}; fi'
    )


def parse_peek_result(output: str) -> dict[str, Any]:
    """Extract the last ``RESULT_MARKER`` JSON line -> snapshot dict.

    Fail-safe: returns ``{"ok": False, "reason": ...}`` when no valid marker
    line is present (login-shell noise, driver crash, empty output).
    """
    snap: dict[str, Any] = {"ok": False, "reason": "no PEEK_JSON marker in output"}
    for line in (output or "").splitlines():
        idx = line.find(RESULT_MARKER)
        if idx < 0:
            continue
        payload = line[idx + len(RESULT_MARKER):].strip()
        try:
            snap = json.loads(payload)
        except Exception:
            continue
    return snap


def snapshot_local(
    acp_session_id: str,
    *,
    session_state_root: str | None = None,
    tail_lines: int = DEFAULT_TAIL_LINES,
    recent_messages: int = DEFAULT_RECENT_MESSAGES,
    message_chars: int = DEFAULT_MESSAGE_CHARS,
) -> dict[str, Any]:
    """Distill a **local** target's current-session transcript, in-process.

    Runs the exact same ``_DRIVER`` (single source of truth) via this
    interpreter against ``<root>/<acp_session_id>/events.jsonl`` on *this* host --
    no shell, so it is cross-platform (the codespace path goes through
    ``build_peek_command`` + the transport seam instead). Fail-safe -> a
    ``{"ok": False}`` snapshot.
    """
    import os
    import subprocess
    import sys

    if not acp_session_id or any(
        ch not in "abcdefABCDEF0123456789-._" for ch in acp_session_id
    ):
        return {"ok": False, "reason": f"implausible acp_session_id: {acp_session_id!r}"}
    if session_state_root:
        root = session_state_root
    else:
        override = os.environ.get("COPILOT_HOME", "").strip()
        if override and os.path.isabs(override):
            root = os.path.join(override, "session-state")
        else:
            root = os.path.expanduser("~/.copilot/session-state")
    session_dir = os.path.join(root, acp_session_id)
    try:
        proc = subprocess.run(
            [sys.executable, "-", session_dir, str(int(tail_lines)),
             str(int(recent_messages)), str(int(message_chars))],
            input=_DRIVER, capture_output=True, text=True, timeout=30,
            **no_window_kwargs(),
        )
    except Exception as exc:  # pragma: no cover - defensive
        return {"ok": False, "reason": f"local driver failed: {exc}"}
    return parse_peek_result(proc.stdout)


def _parse_ts(value: Any) -> float | None:
    from datetime import datetime

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return float(value) if math.isfinite(value) else None
        except OverflowError:
            return None
    if isinstance(value, str) and value.strip():
        raw = value.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
            return dt.timestamp() if dt.utcoffset() is not None else None
        except (ValueError, OverflowError, OSError):
            return None
    return None


def _epoch_to_iso(value: Any) -> str | None:
    from datetime import datetime, timezone

    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat().replace("+00:00", "Z")
    return None


def _clip_msg(text: str, msg_chars: int) -> str:
    cleaned = text.strip()
    return cleaned[:msg_chars] + ("..." if len(cleaned) > msg_chars else "")


def _norm_msg(text: str) -> str:
    return " ".join(text.split())


def _pick_newer_iso(current: str | None, candidate: str | None) -> str | None:
    cur_ts, cand_ts = _parse_ts(current), _parse_ts(candidate)
    if cand_ts is not None and (cur_ts is None or cand_ts > cur_ts):
        return candidate
    return current if cur_ts is not None else None


def _merge_messages_chronologically(
    disk_msgs: list[dict[str, Any]],
    live_msgs: list[dict[str, Any]],
    *,
    recent_messages: int,
    disk_last_ts: float | None,
    newest_live_ts: float | None,
) -> tuple[list[dict[str, Any]], bool]:
    """Merge disk and live messages in chronological order without displacing newer entries."""
    disk_entries: list[tuple[float | None, int, dict[str, Any]]] = []
    running_ts: float | None = None
    for idx, msg in enumerate(disk_msgs):
        ts = _parse_ts(msg.get("at"))
        if ts is not None:
            running_ts = ts
        disk_entries.append((ts if ts is not None else running_ts, idx, msg))

    existing_keys: list[tuple[Any, str, float | None]] = [
        (msg.get("role"), _norm_msg(str(msg.get("text") or "")), ts)
        for ts, _idx, msg in disk_entries
    ]
    combined: list[tuple[float | None, int, int, dict[str, Any]]] = [
        (ts, 0, idx, msg) for ts, idx, msg in disk_entries
    ]
    added = False
    for idx, msg in enumerate(live_msgs):
        role = msg.get("role")
        norm = _norm_msg(str(msg.get("text") or ""))
        ts = _parse_ts(msg.get("at"))
        duplicate = any(
            erole == role
            and enorm == norm
            and (ts is None or ets is None or abs(ts - ets) <= 2.0)
            for erole, enorm, ets in existing_keys
        )
        if duplicate:
            continue
        if ts is None:
            # Avoid appending an untimestamped live aggregate after newer disk entries.
            if disk_last_ts is not None and (newest_live_ts is None or newest_live_ts <= disk_last_ts):
                continue
            sort_ts = newest_live_ts
        else:
            sort_ts = ts
        combined.append((sort_ts, 1, idx, msg))
        existing_keys.append((role, norm, sort_ts))
        added = True

    if not added:
        return disk_msgs, False

    def _sort_key(entry: tuple[float | None, int, int, dict[str, Any]]) -> tuple[int, float, int, int]:
        ts, source, order, _msg = entry
        return (0 if ts is not None else 1, ts if ts is not None else 0.0, source, order)

    combined.sort(key=_sort_key)
    merged: list[dict[str, Any]] = []
    for _ts, _source, _order, msg in combined:
        if merged and (
            merged[-1].get("role") == msg.get("role")
            and _norm_msg(str(merged[-1].get("text") or "")) == _norm_msg(str(msg.get("text") or ""))
        ):
            continue
        merged.append(msg)
    return merged[-recent_messages:], True


def merge_live_represented_snapshot(
    snap: dict[str, Any] | None,
    result_payload: dict[str, Any],
    *,
    live_registration: dict[str, Any] | None = None,
    recent_messages: int = DEFAULT_RECENT_MESSAGES,
    message_chars: int = DEFAULT_MESSAGE_CHARS,
) -> dict[str, Any]:
    """Overlay fresher live ``driver-core`` represented stream data onto a peek snapshot.

    When an active headed session's on-disk ``events.jsonl`` lags behind the live
    represented event stream (or is unreadable/absent yet), this merges newer
    messages, tool calls, model, activity timestamp, and live presence without
    discarding transcript-only metadata such as cumulative usage checkpoints.
    """
    base: dict[str, Any] = dict(snap) if isinstance(snap, dict) else {}
    raw_state = result_payload.get("state")
    state: dict[str, Any] = raw_state if isinstance(raw_state, dict) else {}
    raw_inc = result_payload.get("incremental")
    incremental: dict[str, Any] = raw_inc if isinstance(raw_inc, dict) else {}
    raw_items = incremental.get("items")
    items: list[Any] = raw_items if isinstance(raw_items, list) else []

    live_msgs: list[dict[str, Any]] = []
    live_tools: list[dict[str, Any]] = []
    registration = live_registration or {}
    registration_ts = _epoch_to_iso(registration.get("last_activity_at"))
    newest_ts = registration_ts
    settled_ts = _epoch_to_iso(registration.get("last_turn_completed_at"))
    newest_item_msg_ts: float | None = None

    for item in items:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind")
        ts = _epoch_to_iso(item.get("timestamp"))
        newest_ts = _pick_newer_iso(newest_ts, ts)
        if kind == "turn_complete":
            settled_ts = _pick_newer_iso(settled_ts, ts)
        summary = item.get("summary")
        if not isinstance(summary, str) or not summary.strip():
            continue
        if kind in ("user_message", "assistant_message", "agent_message"):
            role = "user" if kind == "user_message" else "assistant"
            live_msgs.append({"role": role, "at": ts, "text": _clip_msg(summary, message_chars)})
            parsed_ts = _parse_ts(ts)
            if parsed_ts is not None and (newest_item_msg_ts is None or parsed_ts > newest_item_msg_ts):
                newest_item_msg_ts = parsed_ts
        elif kind in ("tool_started", "tool_finished", "tool_call"):
            live_tools.append({
                "title": summary.strip()[:120],
                "kind": str(item.get("status") or "")[:40],
            })

    raw_latest = result_payload.get("latest_result")
    latest_result: dict[str, Any] = raw_latest if isinstance(raw_latest, dict) else {}
    raw_latest_val = latest_result.get("value")
    latest_val: dict[str, Any] = raw_latest_val if isinstance(raw_latest_val, dict) else {}
    latest_completed = _epoch_to_iso(latest_val.get("completed_at"))
    settled_ts = _pick_newer_iso(settled_ts, latest_completed)
    latest_text = latest_val.get("text")
    if isinstance(latest_text, str) and latest_text.strip():
        latest_at = _epoch_to_iso(latest_val.get("completed_at") or latest_val.get("started_at"))
        newest_ts = _pick_newer_iso(newest_ts, latest_at)
        latest_ts_num = _parse_ts(latest_at)
        clipped = _clip_msg(latest_text, message_chars)
        has_live_assistant = any(m["role"] == "assistant" for m in live_msgs)
        # Only use latest_result when incremental items carried no assistant message
        # or when latest_result is strictly newer than the incremental message tail.
        if (
            not has_live_assistant
            or (
                latest_ts_num is not None
                and newest_item_msg_ts is not None
                and latest_ts_num > newest_item_msg_ts
            )
        ):
            live_msgs.append({"role": "assistant", "at": latest_at, "text": clipped})

    raw_active = state.get("active_work")
    active_work: dict[str, Any] = raw_active if isinstance(raw_active, dict) else {}
    raw_active_val = active_work.get("value")
    active_val: dict[str, Any] = raw_active_val if isinstance(raw_active_val, dict) else {}
    raw_tool = active_val.get("tool")
    active_tool: dict[str, Any] | None = raw_tool if isinstance(raw_tool, dict) else None
    if active_tool:
        title = str(active_tool.get("title") or active_tool.get("kind") or "tool")[:120]
        kind_val = str(active_tool.get("kind") or "running")[:40]
        newest_ts = _pick_newer_iso(newest_ts, _epoch_to_iso(active_tool.get("started_at")))
        if not live_tools or live_tools[-1].get("title") != title:
            live_tools.append({"title": title, "kind": kind_val})

    if not base.get("ok"):
        if not (live_msgs or live_tools or state):
            return base
        base = {
            "ok": True,
            "size_bytes": 0,
            "turns": sum(1 for m in live_msgs if m["role"] == "user"),
            "model": state.get("usage_model"),
            "lifecycle": {},
            "usage": {"reported": False, "reason": "live represented stream only"},
            "recent_messages": [],
            "recent_tool_calls": [],
            "last_activity_at": newest_ts,
        }

    disk_msgs = list(base.get("recent_messages") or [])
    disk_last_ts_str = base.get("last_activity_at") if isinstance(base.get("last_activity_at"), str) else None
    disk_last_ts_num = _parse_ts(disk_last_ts_str)
    newest_live_ts_num = _parse_ts(newest_ts)
    merged_msgs, msgs_changed = _merge_messages_chronologically(
        disk_msgs,
        live_msgs,
        recent_messages=recent_messages,
        disk_last_ts=disk_last_ts_num,
        newest_live_ts=newest_live_ts_num,
    )
    if msgs_changed:
        base["recent_messages"] = merged_msgs
        if (base.get("turns") or 0) == 0:
            base["turns"] = sum(1 for m in merged_msgs if m.get("role") == "user")

    if live_tools:
        disk_tools = list(base.get("recent_tool_calls") or [])
        for tool in live_tools:
            if not disk_tools or disk_tools[-1].get("title") != tool.get("title"):
                disk_tools.append(tool)
        base["recent_tool_calls"] = disk_tools[-recent_messages:]

    merged_last = _pick_newer_iso(disk_last_ts_str, newest_ts)
    if merged_last:
        base["last_activity_at"] = merged_last

    if not base.get("model") and state.get("usage_model"):
        base["model"] = state.get("usage_model")

    disk_presence = base.get("presence") if isinstance(base.get("presence"), dict) else None
    disk_state = disk_presence.get("state") if disk_presence else None
    disk_mode = disk_presence.get("mode") if disk_presence else None
    disk_presence_ts = _parse_ts(disk_presence.get("last_event_at")) if disk_presence else None

    raw_att = state.get("attention")
    attention: dict[str, Any] = raw_att if isinstance(raw_att, dict) else {}
    att_val = attention.get("value")
    at_rest = state.get("at_rest")
    turn_state = registration.get("turn_state")
    has_live_busy = turn_state in ("running", "busy") or active_tool is not None
    explicit_attention = att_val in ("permission_required", "input_required")
    exact_mux_active = registration.get("turn_state_source") == "mux" and turn_state in ("busy", "input_required")
    if not explicit_attention and turn_state == "input_required":
        att_val = "input_required"
    activity_ts = (
        registration_ts
        if exact_mux_active and not explicit_attention and (turn_state == "input_required" or active_tool is None)
        else newest_ts
    )
    live_presence: dict[str, Any] | None = None
    live_presence_ts: float | None = None

    if att_val in ("permission_required", "input_required"):
        live_presence = {
            "state": "awaiting_input",
            "confidence": "live",
            "reason": (
                "a permission request is unanswered (live stream)"
                if att_val == "permission_required"
                else "an ask_user request is unanswered (live stream)"
            ),
            "last_event": att_val,
            "last_event_at": activity_ts,
            "mode": disk_mode,
            "pending_permissions": 1 if att_val == "permission_required" else 0,
        }
        live_presence_ts = _parse_ts(activity_ts)
    elif has_live_busy:
        live_presence = {
            "state": "busy",
            "confidence": "live",
            "reason": "mid-turn (live stream)",
            "last_event": "live_turn_running",
            "last_event_at": activity_ts,
            "mode": disk_mode,
            "pending_permissions": 0,
        }
        live_presence_ts = _parse_ts(activity_ts)
    elif at_rest is True:
        settle_iso = settled_ts or newest_ts
        live_presence_ts = _parse_ts(settle_iso)
        if disk_mode in ("autopilot", "headless"):
            live_presence = {
                "state": "idle",
                "confidence": "live",
                "reason": "the turn ended (autopilot; live stream)",
                "last_event": "live_turn_idle",
                "last_event_at": settle_iso,
                "mode": disk_mode,
                "pending_permissions": 0,
            }
        elif disk_mode is not None:
            live_presence = {
                "state": "awaiting_input",
                "confidence": "live",
                "reason": "the turn ended and the session is interactive (live stream)",
                "last_event": "live_turn_idle",
                "last_event_at": settle_iso,
                "mode": disk_mode,
                "pending_permissions": 0,
            }
        else:
            live_presence = {
                "state": "awaiting_input",
                "confidence": "heuristic",
                "reason": "the turn ended; no mode signal, so assumed interactive (live stream)",
                "last_event": "live_turn_idle",
                "last_event_at": settle_iso,
                "mode": "interactive",
                "pending_permissions": 0,
            }

    if live_presence is not None:
        live_is_newer = (
            live_presence_ts is not None
            and (disk_presence_ts is None or live_presence_ts > disk_presence_ts)
        )
        if (
            disk_state in (None, "absent", "unknown")
            or live_is_newer
            or (
                exact_mux_active and disk_state == "idle" and disk_presence_ts is not None
                and _parse_ts(registration_ts) == disk_presence_ts
            )
            or (disk_presence_ts is None and live_presence["state"] in ("busy", "awaiting_input"))
        ):
            base["presence"] = live_presence

    base["live_stream_merged"] = True
    return base


def reuse_verdict(snap: dict[str, Any], *, stale_after_seconds: float = 6 * 3600) -> tuple[str, str]:
    """Coarse reuse-worthiness verdict from a snapshot -> ``(verdict, reason)``.

    verdict in {``reusable``, ``cold``, ``risky``, ``none``}. Advisory only --
    the caller decides resume-vs-fresh. ``risky`` flags a session that resumed
    without a clean shutdown (the exact stall signature), so a caller can prefer
    end+create.
    """
    import time

    if not snap.get("ok"):
        return "none", str(snap.get("reason", "no session transcript"))
    life = snap.get("lifecycle") or {}
    if life.get("resume_without_clean_shutdown"):
        return "risky", "resumed with no clean shutdown (possible stalled/wedged session)"
    mtime = snap.get("mtime")
    if isinstance(mtime, (int, float)) and (time.time() - mtime) > stale_after_seconds:
        return "cold", f"last activity {int((time.time()-mtime)//3600)}h ago"
    turns = snap.get("turns") or 0
    if turns <= 0:
        return "cold", "no user turns recorded"
    if life.get("clean_shutdown"):
        return "reusable", f"{turns} turn(s), clean shutdown, recent"
    return "reusable", f"{turns} turn(s), recent activity"
