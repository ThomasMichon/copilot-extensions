"""Compose and execute a launch plan -- mux by capability (Phase 6b, DQ9).

The Manager's Picker resumes/launches a worktree by fetching a launch plan from
the engine (:func:`engine_client.resolve_launch_plan`, a pure process-boundary
read) and then *acting* on it here. This module is that executor -- and the one
place the **DQ9 mux-by-capability** rule lives:

- **The Worktree Manager owns mux.** ``agent-worktrees`` / ``agent-bridge`` only
  *detect-and-fall-back*; inside the Manager, multiplexing is a capability we add
  when a Manager-owned backend is present. The engine's ``resolve --json`` always
  sets ``no_mux`` (it must never spawn a mux in machine-readable mode), so the
  Manager's decision to mux is **its own**, gated on capability + intent -- not on
  the plan's ``no_mux`` flag.
- **Graceful degrade.** No Manager-owned mux backend has been relocated yet (DQ9
  deliberately does *not* force that split), so the default capability is
  *unavailable* and every launch runs **non-muxed / directly** -- which is exactly
  the current behavior. A real backend slots into :func:`set_mux_capability`
  without touching the :func:`compose_launch` / :func:`execute` seam.

Everything is kept a **pure** compose (:func:`compose_launch`) separate from the
side-effecting :func:`execute`, so the composition -- including whether a launch
would be muxed -- is unit-testable with a fake capability and never spawns a real
Copilot.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .engine_client import LaunchPlan

if TYPE_CHECKING:
    from .picker_app import LaunchRequest

#: Force/override the mux probe. ``off`` forces non-muxed regardless of backend.
MUX_ENV = "WORKTREE_MANAGER_MUX"

#: How a mux backend wraps a launch: ``(argv, session, work_dir) -> wrapped argv``.
MuxWrap = Callable[[Sequence[str], str, "str | None"], "list[str]"]


@dataclass(frozen=True)
class MuxCapability:
    """A Manager-owned multiplexer capability (present or not) + how it wraps.

    ``available`` is the detect-and-fall-back signal DQ9 turns on: when False the
    launcher runs the plan directly (single session, no mux). ``wrap`` turns a raw
    Copilot ``argv`` into a mux-managed launch of session ``wt-<id>`` -- supplied by
    a real backend when one lands.
    """

    name: str = "none"
    available: bool = False
    wrap: MuxWrap | None = None


_NO_MUX = MuxCapability()
_capability: MuxCapability = _NO_MUX


def uses_ahp(req: LaunchRequest, worktree_id: str) -> bool:
    """Select the persisted backend before deciding who prepares a local launch."""
    from . import engine_client

    use_ahp = bool(getattr(req, "ahp", False))
    if (
        getattr(req, "machine", None) is None
        and worktree_id
        and getattr(req, "mode", "") == "resume"
    ):
        try:
            persisted = engine_client.execution_leg_get(
                req.project, worktree_id,
            ).get("execution_leg")
        except engine_client.EngineFeatureUnavailable:
            persisted = None
        if persisted is not None:
            if not isinstance(persisted, dict):
                raise engine_client.EngineError("agent-worktrees returned an invalid execution leg")
            state = str(persisted.get("state") or "unknown")
            if state in {"active", "unknown"}:
                provider = str(persisted.get("provider") or "")
                if provider != "ahp":
                    raise engine_client.EngineError(
                        "worktree requires unsupported execution-leg "
                        f"provider {provider or '<unknown>'}"
                    )
                use_ahp = True
    return use_ahp


def set_mux_capability(cap: MuxCapability | None) -> None:
    """Install the active Manager-owned mux capability (or reset to none)."""
    global _capability
    _capability = cap or _NO_MUX


def mux_capability() -> MuxCapability:
    """The active mux capability. ``WORKTREE_MANAGER_MUX=off`` forces non-muxed."""
    if os.environ.get(MUX_ENV, "").strip().lower() == "off":
        return _NO_MUX
    return _capability


@dataclass(frozen=True)
class LaunchExec:
    """A fully-composed launch: what to run, where, and whether it is muxed.

    ``kind`` is the plan's action: ``exec`` (run ``argv``), ``none`` (nothing to
    run -- just return ``exit_code``), or any other engine action passed through
    for the caller to handle. Produced by :func:`compose_launch`; run by
    :func:`execute`.
    """

    kind: str
    argv: list[str]
    cwd: str | None
    env: dict[str, str]
    muxed: bool
    exit_code: int
    session: str | None
    error: str = ""
    replace_process: bool = False


def _windows_host() -> bool:
    return os.name == "nt"


def _windows_command_too_long(argv: list[str]) -> bool:
    # CreateProcessW counts UTF-16 code units, including its terminating NUL.
    return len(subprocess.list2cmdline(argv).encode("utf-16-le")) // 2 + 1 > 32767


def compose_launch(
    plan: LaunchPlan,
    capability: MuxCapability | None = None,
    *,
    want_mux: bool = True,
) -> LaunchExec:
    """Turn a launch plan into a concrete, runnable :class:`LaunchExec` (pure).

    Muxing happens iff a Manager-owned mux backend is ``available`` **and** the
    caller wants it (``want_mux``) -- never gated on ``plan.no_mux`` (that reflects
    the *engine's* mux, always suppressed by ``--json``; the Manager owns mux, DQ9).
    A non-``exec`` plan (e.g. ``none``) composes to a no-op carrying its exit code.
    """
    cap = capability if capability is not None else mux_capability()
    session = f"wt-{plan.worktree_id}" if plan.worktree_id else "wt-base"

    if plan.action == "remote":
        ssh_alias = str(plan.raw.get("ssh_alias") or "")
        remote_command = str(plan.raw.get("remote_command") or "")
        if not ssh_alias or not remote_command:
            return LaunchExec(
                kind="invalid", argv=[], cwd=None, env={},
                muxed=False, exit_code=1, session=None)
        argv = ["ssh", "-t", "-o", "ConnectTimeout=10", ssh_alias, remote_command]
        if _windows_host() and _windows_command_too_long(argv):
            return LaunchExec(
                kind="invalid", argv=[], cwd=None, env={}, muxed=False, exit_code=1, session=None,
                error="SSH arguments exceed the Windows command-line limit; "
                "shorten the startup prompt. The target was not contacted.",
            )
        return LaunchExec(
            kind="exec",
            argv=argv,
            cwd=None,
            env=dict(os.environ),
            muxed=False,
            exit_code=plan.exit_code,
            session=None,
            replace_process=True,
        )

    if plan.action != "exec":
        return LaunchExec(
            kind=plan.action, argv=[], cwd=None, env={},
            muxed=False, exit_code=plan.exit_code, session=None)

    argv = list(plan.cmd)
    muxed = False
    if cap.available and cap.wrap is not None and want_mux and argv:
        argv = list(cap.wrap(argv, session, plan.work_dir))
        muxed = True

    env = {**os.environ, **plan.env}
    return LaunchExec(
        kind="exec", argv=argv, cwd=plan.work_dir or None, env=env,
        muxed=muxed, exit_code=plan.exit_code, session=session)


def execute(le: LaunchExec) -> int:
    """Run a composed launch and return its exit code.

    ``none`` returns the carried ``exit_code`` without running anything; ``exec``
    runs ``argv`` in ``cwd`` with the merged env and returns Copilot's exit code
    (``post_exit`` semantics). Any other action returns non-zero -- the Manager
    does not know how to execute engine actions like ``handoff``/``wsl`` yet.
    """
    if le.kind == "none":
        return le.exit_code
    if le.kind != "exec" or not le.argv:
        if le.error:
            print(f"error: {le.error}", file=sys.stderr)
        return 1
    if le.replace_process and not _windows_host():
        if le.cwd is not None:
            os.chdir(le.cwd)
        previous = {}
        try:
            # Match subprocess restore_signals when replacing the interpreter.
            for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ"):
                signum = getattr(signal, name, None)
                if signum is not None:
                    previous[signum] = signal.signal(signum, signal.SIG_DFL)
            os.execvpe(le.argv[0], le.argv, le.env)
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)
    proc = subprocess.run(le.argv, cwd=le.cwd, env=le.env)
    return proc.returncode


def _extract_worktree_id_from_plan(plan: LaunchPlan) -> str:
    if plan.worktree_id and str(plan.worktree_id).strip():
        return str(plan.worktree_id).strip()
    remote_cmd = str(plan.raw.get("remote_command") or "")
    if remote_cmd:
        import re

        match = re.search(r"--worktree-id\s+['\"]?([A-Za-z0-9][A-Za-z0-9._-]{2,63})", remote_cmd)
        if match:
            return match.group(1)
    return ""


def stamp_terminal_identity(plan: LaunchPlan) -> None:
    """Best-effort terminal tab title and OSC 1337 user-var stamp for Picker launches.

    Ensures local and remote SSH sessions launched inside an existing terminal pane
    (WezTerm, Konsole, Tabby, Windows Terminal) carry their worktree/machine identity
    even when ConPTY or SSH overwrites the transient process title.
    """
    wt_id = _extract_worktree_id_from_plan(plan)
    if not wt_id:
        return
    from . import terminal_bridge

    raw = plan.raw if isinstance(plan.raw, dict) else {}
    machine = str(raw.get("machine") or "").strip()
    env_label = str(raw.get("env") or raw.get("platform") or "").strip()
    if plan.action == "remote" and not machine:
        alias = str(raw.get("ssh_alias") or "").strip()
        if alias.lower().endswith("-wsl") and len(alias) > 4:
            machine = alias[:-4]
            env_label = env_label or "wsl"
        elif alias:
            machine = alias
            env_label = env_label or "linux"
    if not machine:
        machine = os.environ.get("COMPUTERNAME") or os.environ.get("HOSTNAME") or ""
    if not env_label:
        env_label = "windows" if _windows_host() else "linux"
    origin_env_id = f"{machine.lower()}:{env_label.lower()}" if machine else ""
    badge = terminal_bridge.format_machine_tag(machine, env_label).strip("[]")
    tab_title = f"[{badge}] {wt_id}" if badge else wt_id

    try:
        if sys.stdout.isatty():
            import base64

            parts: list[str] = [f"\x1b]0;{tab_title}\x07"]
            user_vars = {
                "WT_ID": wt_id,
                "WT_TAB_TITLE": tab_title,
            }
            if origin_env_id:
                user_vars["WT_ORIGIN"] = origin_env_id
            if badge:
                user_vars["WT_MACHINE"] = badge
            for key, value in user_vars.items():
                encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
                parts.append(f"\x1b]1337;SetUserVar={key}={encoded}\x07")
            sys.stdout.write("".join(parts))
            sys.stdout.flush()
    except OSError:
        pass

    raw_pane = os.environ.get("WEZTERM_PANE", "").strip()
    if raw_pane.isdigit():
        try:
            terminal_bridge.call_resident_terminal_control(
                {"op": "set_title", "pane_id": int(raw_pane), "title": tab_title},
                timeout=1.5,
            )
        except Exception:
            pass


def launch(
    plan: LaunchPlan,
    capability: MuxCapability | None = None,
    *,
    want_mux: bool = True,
) -> int:
    """Compose then execute a launch plan (the Picker's launch/resume action)."""
    if plan.action == "exec":
        from . import engine_client

        try:
            engine_client.require_agent_hosting(str(plan.raw.get("status_path") or plan.work_dir))
        except engine_client.EngineError as error:
            print(f"error: repository hosting admission refused: {error}")
            return 1
    if plan.action in {"exec", "remote"}:
        stamp_terminal_identity(plan)
    return execute(compose_launch(plan, capability, want_mux=want_mux))


def open_venue(provider: str, venue: str) -> int:
    """Exec a remote venue's own ``copilot`` verb with a real TTY (picker-
    venue-pivots Phase 3): the Codespaces/Containers pivots' "Open" action,
    dispatched here after the Picker has already exited (the venue command
    needs the real terminal, not the TUI's). ``provider`` is the pivot's own
    ``list`` argv[0] (``"agent-codespaces"``/``"agent-containers"``);
    resolved via ``PATH`` rather than assumed present. Never raises: a
    missing provider/venue or an unresolvable binstub is a reported error,
    not a traceback."""
    binstub = shutil.which(provider) if provider and venue else None
    if not binstub:
        print(f"error: '{provider}' is not on PATH." if provider
              else "error: missing provider/venue for open-venue.")
        return 1
    return subprocess.run([binstub, "copilot", venue]).returncode
