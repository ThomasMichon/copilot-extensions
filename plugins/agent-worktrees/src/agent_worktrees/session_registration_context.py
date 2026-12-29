"""Context emitted by worktree session registration."""

from __future__ import annotations

from argparse import Namespace

from . import config as cfg, related_briefing, session_context, tracking


def bound_context(
    args: Namespace, wt_id: str, session_id: str, record: tracking.WorktreeRecord | None,
    *, cwd: str | None, pane_id: str | None, mux_session: str | None,
) -> str:
    target_cwd = record.worktree_path if record is not None else cwd or "<unknown>"
    if record is not None:
        try:
            config = cfg.load_config(include_control_plane_related_pr=False)
            registry_context = session_context.render_registry_context(
                config, record, cwd=target_cwd, pane_id=pane_id, mux_session=mux_session,
                plugin_related_anchors=getattr(args, "plugin_related_anchors", None),
            )
            return related_briefing.augment_session_message(
                f"[agent-worktrees] This Copilot session is bound.\n{registry_context}",
                config, record, cwd=target_cwd, session_id=session_id,
            )
        except Exception:
            pass
    if mux_session:
        return (
            f"[agent-worktrees] This Copilot session is inside mux session "
            f"{mux_session}, pane {pane_id} (recovered "
            "from the session lock PID and process ancestry). Its authoritative "
            f"worktree id is {wt_id}; run task commands from {target_cwd}. "
            "Treat this binding as authoritative even when TMUX/PSMUX "
            "environment variables or the session payload cwd are absent."
        )
    if pane_id:
        return (
            f"[agent-worktrees] This Copilot session reports mux pane "
            f"{pane_id} and is bound to worktree {wt_id}; run task commands "
            f"from {target_cwd}."
        )
    return (
        f"[agent-worktrees] This Copilot session is bound to worktree "
        f"{wt_id}; run task commands from {target_cwd}."
    )


def prompt_context(args: Namespace, wt_id: str | None, *, pane_id: str | None) -> dict[str, str]:
    if not wt_id:
        return {}
    try:
        path = tracking._owning_tracking_dir(wt_id) / f"{wt_id}.yaml"
        if not path.is_file():
            return {}
        record = tracking.load_record(path)
    except Exception:
        return {}
    message = (
        "[agent-worktrees] This non-interactive Copilot prompt session (-p/--prompt) "
        "did not register against the worktree or claim its head. Worktree head is unchanged."
    )
    try:
        config = cfg.load_config(include_control_plane_related_pr=False)
        context = session_context.render_registry_context(
            config, record, cwd=record.worktree_path, pane_id=pane_id,
            plugin_related_anchors=getattr(args, "plugin_related_anchors", None),
        )
    except Exception:
        context = f"Worktree: {record.worktree_id}; path={record.worktree_path}."
    return {"additionalContext": f"{message}\n{context}"}
