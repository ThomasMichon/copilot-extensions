"""Write a worktree's *session lineage* into the agent-worktrees ground layer.

The read-side companion of :mod:`worktree_head`. agent-worktrees **owns** the
durable session-lifecycle state (a per-worktree head derived from per-session
lifecycle + succession slots); agent-bridge keeps **no rival copy** of that
state (the vision's ``derive-dont-duplicate``). Historically the bridge violated
this on the ACP path: a bridge/Neuron-Forge handoff wrote succession only into
the bridge's own DB and never told the ground layer, so ``session-role`` /
``head-session`` diverged for ACP sessions and an ACP successor never learned it
*was* a successor.

This module closes that gap by shelling the **agent-worktrees CLI** to contribute
the lifecycle *facts* the ground layer reduces into the derived head:

- :func:`register_session` -- an ACP session started in a local worktree (so the
  ground layer knows it exists and the derived head is correct). The vision's
  *explicit session binding* names exactly this case ("a spawned successor, a
  headless launch ... would otherwise never register and leave the worktree
  looking unowned").
- :func:`link_succession` -- at a bridge handoff, mark the predecessor
  ``handed-off`` and make the successor the derived head in one atomic write.
- :func:`note_handoff` -- mirror the handoff into the worktree record's history.

Reads used to seed a successor's lineage awareness (the ``sessionStart`` role/
digest hook does **not** fire under ``copilot --acp``, so the successor gets this
via its opening turn instead):

- :func:`session_role` -- the successor's role over the ground layer.
- :func:`history_digest` -- the worktree's recent session-tagged history.

Every operation selects the same Worktrees owner prefix and scrubbed environment
as acquisition; an explicit installation refusal cannot use a global fallback.
This shared selection alone does not qualify the selected record writer.
An explicit caller may retain a pinned owner prefix through qualification and
pass it to subsequent operations; ordinary callers keep dynamic selection.

Every write and read is **fail-open**: an unavailable owner, an untracked worktree,
a timeout, or a non-zero exit degrades to a no-op (writes) or ``None`` (reads) so
the ground layer is a *supplement*, never a mainline dependency -- a bridge
handoff must never break because the CLI could not be consulted.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
from typing import Any

from agent_procutil import no_window_flags

from .session_lifecycle_cli import _agent_worktrees_environment, _agent_worktrees_launch_prefix

log = logging.getLogger("agent_bridge.worktree_lineage")

# Ground-layer writes are cheap local YAML/JSONL touches; keep the subprocess
# budget small so a wedged binstub can never stall a session start or handoff for
# long (fail-open on timeout, exactly like the head read).
_LINEAGE_TIMEOUT_S = 10.0

def _run(
    args: list[str], cwd: str | None = None, *, owner_prefix: tuple[str, ...] | None = None,
    copilot_home: str | None = None,
) -> subprocess.CompletedProcess[str] | None:
    """Shell ``agent-worktrees <args>`` fail-open; return the completed process
    or ``None`` when the selected owner is unavailable / the call could not run.

    ``cwd`` (the worktree checkout) is where agent-worktrees resolves its project
    context from -- pass it so verbs work outside a repo cwd."""
    # Run from the worktree checkout when known: agent-worktrees resolves its
    # project context from cwd "like git", and several verbs don't honor an
    # ``--worktree-id`` alone -- so a neutral cwd (the systemd daemon's) makes
    # them return "untracked" / "no active project". A valid cwd is the reliable
    # resolver; fall back to the daemon's cwd when the dir is unknown.
    run_cwd = cwd if (cwd and os.path.isdir(cwd)) else None
    try:
        from .acquisition_worktree_writer import require_scope, session_write_args
        from .retained_writer_transport import execution_prefix

        require_scope(args, cwd=cwd)
        args = session_write_args(args)
        prefix = _agent_worktrees_launch_prefix() if owner_prefix is None else execution_prefix(owner_prefix)
        if not prefix:
            from .acquisition_worktree_writer import current
            from .acquisition_contract import AcquisitionRefused

            if current() is not None:
                raise AcquisitionRefused("worktree_writer_unconfirmed", "retained lineage owner is unavailable")
            log.debug("agent-worktrees owner unavailable -- lineage operation skipped")
            return None
        env = _agent_worktrees_environment()
        if isinstance(copilot_home, str) and copilot_home.strip():
            env["COPILOT_HOME"] = copilot_home.strip()
        proc = subprocess.run(  # noqa: S603 -- selected owner command prefix
            [*prefix, *args],
            capture_output=True,
            text=True,
            timeout=_LINEAGE_TIMEOUT_S,
            check=False,
            creationflags=no_window_flags(),
            env=env,
            cwd=run_cwd,
        )
    except Exception as exc:  # broad by design -- fail-open contract
        from .acquisition_worktree_writer import current

        if current() is not None:
            raise
        log.warning("agent-worktrees %s failed: %s", args[0] if args else "?", exc)
        return None
    if proc.returncode != 0:
        from .acquisition_worktree_writer import current
        from .acquisition_contract import AcquisitionRefused

        if current() is not None:
            raise AcquisitionRefused("worktree_writer_unconfirmed", "retained lineage owner refused")
        log.debug(
            "agent-worktrees %s exited %s: %s",
            args[0] if args else "?", proc.returncode, (proc.stderr or "").strip()[:200],
        )
    return proc


# -- writes -----------------------------------------------------------------


def register_session(
    worktree_id: str,
    session_id: str,
    *,
    pid: int | None = None,
    pane: str | None = None,
    worktree_dir: str | None = None,
    owner_prefix: tuple[str, ...] | None = None,
    hosted_activation: dict[str, Any] | None = None,
    copilot_home: str | None = None,
) -> bool:
    """Register an ACP session into the ground layer (idempotent; fail-open).

    ``session_id`` is the **ACP** session id -- the durable Copilot session id
    that matches ``~/.copilot/session-state`` and agent-worktrees tracking.

    Passes **both** ``--worktree-id`` (already resolved by the caller) and
    ``--cwd`` (the worktree checkout) when both are known: ``--worktree-id``
    lets ``register-session`` bypass its fragile cwd-based project/worktree
    inference entirely (a git-toplevel + reverse-project-lookup + path-prefix
    match against every tracked ``worktree_path`` -- any one of which can fail
    for a delegate/child worktree, e.g. a path-normalization mismatch or an
    unresolvable project at the time this subprocess's cwd was set), while
    ``--cwd`` is kept as the fallback ``register-session`` itself uses if the
    id ever fails to resolve to a project (dotfiles#458: this used to be
    an either/or, silently dropping the already-known-correct worktree_id
    whenever ``worktree_dir`` was set, which is the common local/ACP case).
    Returns True on a zero-exit write, else False.
    """
    if not worktree_id or not session_id:
        return False
    args = ["register-session", "--session-id", session_id, "--worktree-id", worktree_id]
    if worktree_dir:
        args += ["--cwd", worktree_dir]
    if pid is not None:
        args += ["--pid", str(pid)]
    if pane:
        args += ["--pane", pane]
    if hosted_activation is not None:
        args += ["--retained-hosted-activation", json.dumps(hosted_activation, sort_keys=True)]
    proc = _run(args, cwd=worktree_dir, owner_prefix=owner_prefix, copilot_home=copilot_home)
    return bool(proc and proc.returncode == 0)


def link_succession(
    worktree_id: str, predecessor: str, successor: str, *, worktree_dir: str | None = None,
    owner_prefix: tuple[str, ...] | None = None,
) -> bool:
    """Record a handoff in the ground layer: predecessor ``handed-off`` +
    successor becomes the derived head, in one atomic write (fail-open).

    Requires the successor to already be registered on the worktree -- the
    caller must have run :func:`register_session` for it first (synchronously),
    or ``link-succession`` fails with "successor not tracked"."""
    if not worktree_id or not predecessor or not successor:
        return False
    proc = _run([
        "link-succession",
        "--worktree", worktree_id,
        "--predecessor", predecessor,
        "--successor", successor,
        "--json",
    ], cwd=worktree_dir, owner_prefix=owner_prefix)
    return bool(proc and proc.returncode == 0)


def note_handoff(
    worktree_id: str,
    session_id: str,
    title: str | None = None,
    task: str | None = None,
    *,
    worktree_dir: str | None = None,
    owner_prefix: tuple[str, ...] | None = None,
) -> bool:
    """Mirror a handoff into the worktree record's session-tagged history
    (``kind=handoff``); ``session_id`` is the predecessor. Fail-open."""
    if not worktree_id or not session_id:
        return False
    args = ["note-handoff", "--session-id", session_id]
    if worktree_dir:
        args += ["--worktree-dir", worktree_dir]
    else:
        args += ["--worktree-id", worktree_id]
    if title:
        args += ["--title", title]
    if task:
        args += ["--task", task]
    proc = _run(args, cwd=worktree_dir, owner_prefix=owner_prefix)
    return bool(proc and proc.returncode == 0)


# -- reads (for seeding a successor's lineage awareness) --------------------


def session_role(
    worktree_id: str, session_id: str, *, worktree_dir: str | None = None,
    owner_prefix: tuple[str, ...] | None = None,
) -> dict[str, Any] | None:
    """Return the ground-layer role envelope for ``session_id`` (fail-open).

    ``{role, head_session, head_state, is_head, registered,
    pending_handoff_predecessor}`` or ``None`` on any failure / non-JSON.
    Resolution is by ``--worktree-dir``/cwd -- ``session-role`` returns
    ``untracked`` for a bare ``--worktree-id``.
    """
    if not worktree_id or not session_id:
        return None
    args = ["session-role", "--session-id", session_id]
    if worktree_dir:
        args += ["--worktree-dir", worktree_dir]
    else:
        args += ["--worktree-id", worktree_id]
    proc = _run(args, cwd=worktree_dir, owner_prefix=owner_prefix)
    if not proc or proc.returncode != 0:
        return None
    try:
        doc = json.loads(proc.stdout or "{}")
    except (ValueError, TypeError):
        from .acquisition_worktree_writer import current

        if current() is not None:
            raise
        return None
    return doc if isinstance(doc, dict) else None


def history_digest(
    worktree_id: str,
    session_id: str | None = None,
    limit: int = 8,
    *,
    worktree_dir: str | None = None,
    owner_prefix: tuple[str, ...] | None = None,
) -> str | None:
    """Return the worktree's recent session-tagged history digest (fail-open)."""
    if not worktree_id:
        return None
    args = ["history-digest", "--limit", str(limit)]
    if worktree_dir:
        args += ["--worktree-dir", worktree_dir]
    else:
        args += ["--worktree-id", worktree_id]
    if session_id:
        args += ["--session-id", session_id]
    proc = _run(args, cwd=worktree_dir, owner_prefix=owner_prefix)
    if not proc or proc.returncode != 0:
        return None
    text = (proc.stdout or "").strip()
    return text or None


# -- pure seed-header composition (unit-testable without a subprocess) -------


def build_succession_seed_header(
    role: dict[str, Any] | None,
    digest: str | None,
    predecessor: str | None = None,
) -> str:
    """Compose a terse succession/role header to prepend to a successor's seed.

    Because the ``sessionStart`` role/digest hook cannot fire under
    ``copilot --acp``, the successor learns its lineage from its opening turn.
    ``predecessor`` is the session it succeeds (known to the bridge at handoff);
    it is passed explicitly because, once ``link-succession`` has run, the
    successor *is* the head and the role envelope no longer carries a pending
    predecessor. Returns an empty string when there is nothing worth saying
    (fail-open).
    """
    lines: list[str] = []
    role_name = (role or {}).get("role")
    pred = predecessor or (role or {}).get("pending_handoff_predecessor")
    if role_name:
        if role_name == "head":
            if pred:
                lines.append(
                    f"You are the current head of this worktree, succeeding "
                    f"session {pred}."
                )
            else:
                lines.append("You are the current head of this worktree.")
        elif role_name in ("successor-elect", "head-elect"):
            tail = f" succeeding session {pred}." if pred else "."
            lines.append(f"You are the incoming head of this worktree{tail}")
        elif role_name == "superseded":
            lines.append(
                "A different session is the active head of this worktree; "
                "assist the changeover rather than seizing the head."
            )
        else:
            lines.append(f"Your role in this worktree: {role_name}.")
    elif pred:
        lines.append(f"You are the successor to session {pred} in this worktree.")

    if digest:
        lines.append("")
        lines.append("Recent worktree history (most recent last):")
        lines.append(digest)

    if not lines:
        return ""
    return (
        "## Your place in this worktree's lineage\n\n"
        + "\n".join(lines)
        + "\n\n---\n\n"
    )
