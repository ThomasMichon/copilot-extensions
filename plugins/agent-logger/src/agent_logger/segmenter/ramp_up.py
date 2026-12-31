#!/usr/bin/env python3
"""Session ramp-up -- take over a dormant worktree's Copilot session.

When a Copilot session can no longer be resumed (a wedged CLI, a machine
restart, an abandoned worktree), the work it was doing is not lost: the raw
event stream still sits on disk at
``~/.copilot/session-state/<id>/events.jsonl``. This tool lets a *fresh*
session ramp up into that dormant session's situation and pick up the torch.

It deliberately reuses the segmenter engine wholesale -- the shared
:mod:`agent_logger.segmenter.digest` engine that also backs
``collate-session`` -- and adds only the one primitive the digest system
lacked: **worktree -> session discovery**, plus its own takeover-brief charter
on top of the engine's renderers. ``collate-session`` can resolve
``"current"`` only for its own repo root; ramp-up resolves the most recent
session for *any* worktree you name, then:

  1. collates it into an ephemeral digest (segments written under
     ``$TEMP/session-digest/<id>/`` so ``read-session-digest`` can read them
     back without persisting anything to the digest store), and
  2. prints a concise **takeover brief**: session metadata, the CLI's
     pre-compaction checkpoints, session stats, and a "where it left off"
     tail of the last few turns.

Usage:
    ramp-up-session [WORKTREE] [--list] [--session ID] [--tail-turns N]
                    [--segment-size N] [--max-tool-output N]
                    [--machine NAME] [--output-dir DIR] [--json]

WORKTREE may be a short worktree **suffix** (e.g. ``fbc5``), a full path, or
``.`` for the current directory (the default). A bare suffix is hunted down in
the local session store by matching worktree directory names ending in
``-<suffix>``. With ``--machine NAME`` naming another host, the hunt is
delegated over ``ssh <NAME>`` (a session's raw data lives on the machine that
produced it). Local discovery treats directory names as opaque: an old machine
prefix does not identify the host currently serving the session store.
With ``--list`` the candidate sessions are enumerated (most recent first) and
nothing is collated. With ``--session ID`` a specific session is ramped up.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from collections import deque
from collections.abc import Iterator
from io import TextIOWrapper
from pathlib import Path
from typing import Any, cast

from agent_procutil import no_window_kwargs

from agent_logger import sessions
from agent_logger.segmenter.collate import (
    SESSION_STATE_SUBDIR,
    _is_quip_session,
    _normalize_cwd,
    _workspace_cwd,
    find_copilot_dir,
    session_archive_stores,
)
from agent_logger.segmenter.digest import (
    DEFAULT_MAX_TOOL_OUTPUT,
    DEFAULT_SEGMENT_SIZE,
    TurnStats,
    build_session_digest,
    fmt_ts,
    format_checkpoints,
    format_metadata,
    format_turn,
    format_turn_stats,
    read_workspace,
)
from agent_logger.segmenter.live_ramp_up import (
    DEFAULT_LIVE_MAX_CHARS,
    build_live_digest,
    format_live_output,
)
from agent_logger.segmenter.platform import detect_machine

DEFAULT_TAIL_TURNS = 6


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


def _session_state_root() -> Path:
    """Return ``~/.copilot/session-state``."""
    return find_copilot_dir() / SESSION_STATE_SUBDIR


def _iter_sessions() -> Iterator[tuple[Path, dict[str, str], str, Path]]:
    """Yield ``(dir, workspace, cwd, events_path)`` for every real session.

    A "real" session has an ``events.jsonl`` and is not a quip/sub-agent temp
    session.
    """
    state_root = _session_state_root()
    if not state_root.is_dir():
        return
    for d in state_root.iterdir():
        if not d.is_dir():
            continue
        events = d / "events.jsonl"
        if not events.exists():
            continue
        ws = read_workspace(d)
        if not ws:
            continue
        cwd = ws.get("cwd", "")
        if _is_quip_session(cwd):
            continue
        yield d, ws, cwd, events


def _session_record(d: Path, ws: dict[str, str], cwd: str, events: Path) -> dict[str, Any]:
    try:
        mtime = events.stat().st_mtime
    except OSError:
        mtime = 0.0
    return {
        "id": d.name,
        "dir": d,
        "cwd": cwd,
        "branch": ws.get("branch", ""),
        "name": ws.get("name", ""),
        "summary": ws.get("summary", ""),
        "created_at": ws.get("created_at", ""),
        "updated_at": ws.get("updated_at", ""),
        "mtime": mtime,
    }


def _sort_recent(sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    sessions.sort(key=lambda x: (x["updated_at"] or "", x["mtime"]), reverse=True)
    return sessions


def _worktree_suffix(cwd: str) -> str:
    """Return the trailing hyphen-delimited segment of a worktree dir name.

    Worktrees are named like ``<machine>-<env>-<date>-<time>-<suffix>``; the
    short suffix (e.g. ``fbc5``) is the last segment. Lowercased.
    """
    base = Path(cwd).name.lower()
    return base.rsplit("-", 1)[-1] if base else ""


def discover_sessions(worktree_root: str) -> list[dict[str, Any]]:
    """Find all real Copilot sessions whose workspace maps to *worktree_root*.

    Matching is on the normalized workspace cwd (falling back to git_root), so
    it is case- and slash-insensitive. Sorted most recent first.
    """
    target = _normalize_cwd(worktree_root)
    out = [
        _session_record(d, ws, cwd, events)
        for d, ws, cwd, events in _iter_sessions()
        if _workspace_cwd(ws) == target
    ]
    return _sort_recent(out)


def discover_by_suffix(suffix: str) -> list[dict[str, Any]]:
    """Find real sessions whose worktree directory ends with ``-<suffix>``.

    This is the "hunt it down from a short id" path: the operator passes just
    the 4-ish-char worktree suffix (e.g. ``fbc5``) instead of a full path.
    Search the selected local session store, regardless of historical machine
    prefixes in directory names. Sorted most recent first.
    """
    suffix = suffix.lower().lstrip("-")
    out: list[dict[str, Any]] = []
    for d, ws, cwd, events in _iter_sessions():
        base = Path(cwd).name.lower()
        if not (_worktree_suffix(cwd) == suffix or base.endswith("-" + suffix)):
            continue
        out.append(_session_record(d, ws, cwd, events))
    return _sort_recent(out)


def _session_dir_by_id(session_id: str) -> Path | None:
    """Resolve a session directory by bare UUID.

    A live ``session-state/<id>/`` directory when present; otherwise an
    on-device archive, transparently materialized to a temp directory (cleaned
    at exit) so the rest of ramp-up keeps working on a real directory path.
    """
    candidate = _session_state_root() / session_id
    if candidate.is_dir():
        return candidate
    ref = sessions.resolve_ref(
        session_id, _session_state_root(), *session_archive_stores()
    )
    if ref is not None and ref.is_archive:
        return sessions.materialize_path(ref)
    return None


def _default_output_dir(session_id: str) -> Path:
    """Ephemeral digest dir that ``read-session-digest`` can find via its
    temp fallback (``$TEMP/session-digest/<id>``)."""
    tmp = os.environ.get("TEMP") or os.environ.get("TMPDIR") or "/tmp"
    return Path(tmp) / "session-digest" / session_id


# ---------------------------------------------------------------------------
# Cross-machine delegation
# ---------------------------------------------------------------------------


def _is_local_machine(name: str | None) -> bool:
    """True if *name* refers to the machine we're running on.

    Compared against the detected hostname (``-wsl`` suffix ignored), tolerating
    the machine-designation prefix worktree names carry (e.g. ``anomalous-potato``
    vs ``anomalous-potato-win``).
    """
    if not name:
        return True
    local = detect_machine().lower().removesuffix("-wsl")
    n = name.lower().removesuffix("-wsl")
    return n == local or local.startswith(n) or n.startswith(local)


def _delegate_remote(machine: str, ref: str | None, passthrough: list[str]) -> int:
    """Run ``ramp-up-session`` on *machine* over SSH and relay its output.

    The session's raw ``events.jsonl`` lives on the machine that produced it, so
    a worktree or session on another host is ramped up *there*. ``machine`` is
    used as the SSH destination directly — in a multi-machine system whose SSH
    aliases are the machine names this "just works"; anywhere else it must be
    an SSH-resolvable host with ``ramp-up-session`` on PATH.
    """
    raw_remote = ["ramp-up-session", *([ref] if ref is not None else []), *passthrough]
    remote = [shlex.quote(arg) for arg in raw_remote]
    target_desc = f"worktree '{ref}'" if ref is not None else "session"
    print(f"# Hunting {target_desc} on {machine} via ssh...", file=sys.stderr)
    try:
        proc = subprocess.run(["ssh", machine, *remote], check=False, **no_window_kwargs())
    except FileNotFoundError:
        print("error: ssh not found on PATH (needed to reach another machine)", file=sys.stderr)
        return 1
    return proc.returncode


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _render_candidate_list(worktree_root: str, sessions: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    parts.append("# Ramp-Up Candidates\n")
    parts.append(f"- **Worktree:** `{worktree_root}`")
    parts.append(f"- **Sessions found:** {len(sessions)}\n")
    if not sessions:
        parts.append("_No dormant sessions found for this worktree._")
        parts.append("")
        parts.append(
            "A session matches when its `workspace.yaml` cwd/git_root equals the "
            "worktree path above. If you expected one, confirm the path is the "
            "worktree root (not a subdirectory)."
        )
        return "\n".join(parts)
    for i, s in enumerate(sessions):
        marker = " (most recent)" if i == 0 else ""
        parts.append(f"### {i + 1}. `{s['id']}`{marker}")
        if s.get("name"):
            parts.append(f"- **Name:** {s['name']}")
        parts.append(f"- **Branch:** {s.get('branch') or 'unknown'}")
        parts.append(f"- **Last active:** {fmt_ts(s.get('updated_at')) or 'unknown'}")
        parts.append(f"- **Started:** {fmt_ts(s.get('created_at')) or 'unknown'}")
        if s.get("summary"):
            parts.append(f"- **Auto-summary:** {s['summary']}")
        parts.append("")
    parts.append(
        "Ramp up the most recent by rerunning the caller-supplied ramp command "
        "without `--list`, or select a specific one with `--session <id>`."
    )
    return "\n".join(parts)


def _render_brief(
    session: dict[str, Any],
    workspace: dict[str, str],
    session_start: dict[str, Any],
    checkpoints: list[dict[str, str]],
    turns: list[dict[str, Any]],
    snapshots: list[dict[str, Any]],
    tail_turns: int,
    digest_dir: Path,
    other_count: int,
    turn_stats: TurnStats | None = None,
) -> str:
    """Render the human-facing takeover brief.

    ``turns`` is the session's full turn list, or -- when ``turn_stats`` gives
    the whole-session counts -- just its last ``tail_turns`` turns.
    """
    parts: list[str] = []
    parts.append("# Session Ramp-Up Brief\n")
    parts.append(
        "You are taking over a dormant Copilot session. The section below "
        "reconstructs where it left off so you can pick up the torch."
    )
    parts.append("")

    # Metadata (reuse the collate formatter; drop its leading "# Session Digest").
    meta = format_metadata(workspace, session_start, cutoff_time=None)
    parts.extend(m for m in meta if not m.startswith("# Session Digest"))

    # Checkpoints are the CLI's own pre-compaction summaries -- the single best
    # signal of accumulated work.
    parts.extend(format_checkpoints(checkpoints))

    stats = turn_stats if turn_stats is not None else TurnStats.of(turns)
    parts.extend(format_turn_stats(stats, checkpoints, snapshots))

    # The tail: the last few turns, verbatim from the transcript.
    total = stats.turns
    if total == 0:
        parts.append("## Where It Left Off\n")
        parts.append("_No conversation turns were recorded in this session._")
        parts.append("")
    else:
        shown = min(tail_turns, total)
        first = total - shown + 1
        parts.append("## Where It Left Off\n")
        parts.append(
            f"The last {shown} of {total} turn(s) are shown below "
            f"(turns {first}-{total}). Checkpoints above cover earlier work.\n"
        )
        for i in range(first, total + 1):
            # ``turns`` ends with turn ``total`` whether it is complete or a tail.
            parts.append(format_turn(turns[len(turns) - 1 - (total - i)], i))
            parts.append("")

    # Deep-dive pointer.
    parts.append("## Read More\n")
    parts.append(
        f"The full transcript was collated (ephemerally) to `{digest_dir}`. "
        "Read deeper with the caller-supplied `digest_argv0` path and these "
        "arguments:"
    )
    parts.append("")
    parts.append("```")
    parts.append(f"{session['id']} list")
    parts.append(f"{session['id']} context")
    parts.append(f"{session['id']} segment <N>")
    parts.append(f"{session['id']} grep --pattern <regex>")
    parts.append("```")
    if other_count:
        parts.append("")
        parts.append(
            f"_There are {other_count} older session(s) for this worktree; "
            "list them by rerunning the caller-supplied ramp command with "
            "`<worktree> --list`._"
        )
    parts.append("")
    parts.append("## Take Over\n")
    parts.append(
        "Before continuing the work: inspect the worktree's own state "
        "(`git status`, `git log`, uncommitted diffs) to see what has and has "
        "not been committed, and reconcile it against the tail above. Then "
        "resume the in-flight task."
    )
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="ramp-up-session",
        description="Ramp up into a dormant worktree's Copilot session.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    parser.add_argument(
        "worktree",
        nargs="?",
        default=".",
        metavar="WORKTREE",
        help="Worktree to ramp up: a short suffix (e.g. 'fbc5'), a full path, "
        "or '.' for the current directory (default)",
    )
    parser.add_argument(
        "--session",
        default=None,
        help="Ramp up a specific session UUID (overrides worktree discovery)",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="List candidate sessions for the worktree and exit",
    )
    parser.add_argument(
        "--tail-turns",
        type=int,
        default=DEFAULT_TAIL_TURNS,
        help=f"Turns to surface inline in the brief (default: {DEFAULT_TAIL_TURNS})",
    )
    parser.add_argument(
        "--segment-size",
        type=int,
        default=DEFAULT_SEGMENT_SIZE,
        help=f"Max chars per transcript segment (default: {DEFAULT_SEGMENT_SIZE})",
    )
    parser.add_argument(
        "--max-tool-output",
        type=int,
        default=DEFAULT_MAX_TOOL_OUTPUT,
        help=f"Max chars per tool result (default: {DEFAULT_MAX_TOOL_OUTPUT})",
    )
    parser.add_argument(
        "--machine",
        default=None,
        help="Machine the worktree lives on. When it names another host, the "
        "hunt is delegated over `ssh <machine>` (session data is local to the "
        "machine that produced it). Local directory prefixes are not host identity.",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Ephemeral digest output dir (default: $TEMP/session-digest/<id>)",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Bounded, cursor-neutral read of a live session without writing an ephemeral digest",
    )
    parser.add_argument(
        "--since",
        default=None,
        help="Incremental cursor (line:<N>) or ISO-8601 timestamp for --live reads",
    )
    parser.add_argument(
        "--max-chars",
        type=int,
        default=DEFAULT_LIVE_MAX_CHARS,
        help=f"Maximum emitted character budget for --live mode (default: {DEFAULT_LIVE_MAX_CHARS})",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit a JSON summary instead of the Markdown brief",
    )
    args = parser.parse_args()

    cast(TextIOWrapper, sys.stdout).reconfigure(encoding="utf-8", errors="replace")
    cast(TextIOWrapper, sys.stderr).reconfigure(encoding="utf-8", errors="replace")

    ref = args.worktree

    # ── Cross-machine: delegate over SSH ──
    # A worktree or live session on another host keeps its raw events.jsonl
    # there, so delegate both worktree-suffix and --session lookups to that host.
    if args.machine and not _is_local_machine(args.machine):
        if not args.session and Path(ref).is_dir():
            print(
                "error: --machine names another host but a local path was given; "
                "pass the worktree suffix or --session <uuid> instead.",
                file=sys.stderr,
            )
            sys.exit(1)
        passthrough: list[str] = []
        if args.session:
            passthrough.extend(["--session", args.session])
        if args.live:
            passthrough.append("--live")
            if args.since:
                passthrough.extend(["--since", args.since])
            if args.max_chars != DEFAULT_LIVE_MAX_CHARS:
                passthrough.extend(["--max-chars", str(args.max_chars)])
        else:
            passthrough.extend(["--tail-turns", str(args.tail_turns)])
        if args.list:
            passthrough.append("--list")
        if args.json:
            passthrough.append("--json")
        sys.exit(_delegate_remote(args.machine, None if args.session else ref, passthrough))

    machine = (args.machine or detect_machine()).lower()

    # ── Resolve the target session(s) locally ──
    sessions: list[dict[str, Any]] = []
    worktree_root: str | None = None
    chosen: dict[str, Any]

    if args.session:
        resolved_session_dir = _session_dir_by_id(args.session)
        if resolved_session_dir is None:
            print(
                f"error: session not found: {args.session}\n"
                f"  checked: {_session_state_root() / args.session}",
                file=sys.stderr,
            )
            sys.exit(1)
        ws = read_workspace(resolved_session_dir)
        chosen = {
            "id": resolved_session_dir.name,
            "dir": resolved_session_dir,
            "cwd": ws.get("cwd", ""),
            "branch": ws.get("branch", ""),
            "name": ws.get("name", ""),
            "summary": ws.get("summary", ""),
            "created_at": ws.get("created_at", ""),
            "updated_at": ws.get("updated_at", ""),
        }
        worktree_root = _normalize_cwd(ws.get("cwd", "")) or None
        sessions = [chosen]
    elif ref in (".", "") or Path(ref).is_dir():
        # An explicit worktree path (or the current directory).
        base = Path(ref) if Path(ref).is_dir() else Path.cwd()
        worktree_root = _normalize_cwd(str(base.resolve()))
        sessions = discover_sessions(worktree_root)
    else:
        # A short worktree suffix -- hunt it down in the local session store.
        sessions = discover_by_suffix(ref)
        if sessions:
            worktree_root = _normalize_cwd(sessions[0]["cwd"]) or None

    query_label = worktree_root or f"suffix '{ref}'"

    # ── List mode ──
    if args.list:
        if args.json:
            print(
                json.dumps(
                    {
                        "query": query_label,
                        "machine": machine,
                        "sessions": [
                            {k: (str(v) if k == "dir" else v) for k, v in s.items()}
                            for s in sessions
                        ],
                    },
                    indent=2,
                )
            )
        else:
            print(_render_candidate_list(query_label, sessions))
        return

    if not sessions:
        print(
            f"error: no dormant sessions found for: {query_label}\n"
            "hint: pass the worktree suffix (e.g. 'fbc5'), a full path, or "
            "`--session <id>`; add `--machine <name>` to hunt another host; "
            "use `--list` to enumerate candidates.",
            file=sys.stderr,
        )
        sys.exit(1)

    chosen = sessions[0]
    session_dir: Path = chosen["dir"]
    session_id: str = chosen["id"]

    # ── Live bounded read mode (cursor-neutral, no ephemeral digest write) ──
    if args.live:
        try:
            live_digest = build_live_digest(
                session_dir,
                machine=machine,
                since=args.since,
                max_chars=args.max_chars,
            )
            rendered = format_live_output(live_digest, as_json=args.json)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            sys.exit(2)
        print(rendered)
        return

    # ── Collate (the shared digest engine) into an ephemeral digest ──
    out_dir = Path(args.output_dir) if args.output_dir else _default_output_dir(session_id)
    # Stream turns into the digest, keeping only the brief's tail; the engine
    # keeps the whole-session counts.
    tail: deque[dict[str, Any]] = deque(maxlen=max(args.tail_turns, 0))
    digest = build_session_digest(
        session_dir,
        out_dir,
        segment_size=args.segment_size,
        max_tool_output=args.max_tool_output,
        on_turn=tail.append,
    )
    workspace = digest.workspace
    checkpoints = digest.checkpoints
    snapshots = digest.snapshots
    stats = digest.stats

    if args.json:
        print(
            json.dumps(
                {
                    "machine": machine,
                    "session_id": session_id,
                    "session_dir": str(session_dir),
                    "digest_dir": str(out_dir),
                    "worktree": worktree_root,
                    "branch": chosen.get("branch", ""),
                    "name": chosen.get("name", ""),
                    "updated_at": chosen.get("updated_at", ""),
                    "turns": stats.turns,
                    "tool_calls": stats.tool_calls,
                    "failed_tool_calls": stats.failed_tool_calls,
                    "checkpoints": len(checkpoints),
                    "other_sessions": len(sessions) - 1,
                },
                indent=2,
            )
        )
        return

    print(
        _render_brief(
            session=chosen,
            workspace=workspace,
            session_start=digest.session_start,
            checkpoints=checkpoints,
            turns=list(tail),
            snapshots=snapshots,
            tail_turns=args.tail_turns,
            digest_dir=out_dir,
            other_count=len(sessions) - 1,
            turn_stats=stats,
        )
    )


if __name__ == "__main__":
    main()
