"""Wire customizing-copilot's ``render-local-cache`` CLI into agent-bridge's
own **local**-spawn-path lifecycle boundary: ``session_host_connection.py``'s
``_connect_via_session_host``, right after ``resolve_local_launch`` resolves
the authoritative local ``work_dir`` and before ``spawner.spawn()`` actually
launches the Copilot CLI process.

This is the ``agent-bridge`` counterpart to
``agent_worktrees.local_cache_refresh`` (see
``docs/patterns/worktree-scoped-dynamic-guidance.md`` and
``efforts/2026/10/03 local-cache-delivery-primacy`` Phase 2): the same
"render the worktree's gitignored auto-discovered ``*.local.instructions.md`` bodies
before the agent reads anything" mechanism, pre-rendering a spawn-path
``agent-worktrees``/``agent-bridge`` itself drive, that `create`/`resume`/
``sessionStart`` already cover for an interactively-launched session.
``agent-bridge`` is the one remaining local-spawn path that could otherwise
hand a freshly launched agent a stale checked-in floor it has no chance to
self-correct before its first turn (unlike an interactive session, which
gets ``sessionStart``'s own backup refresh on its next resume).

Per ``docs/patterns/a-la-carte-independence.md``'s "no cross-plugin
reach-around" rule, this module never imports ``customizing-copilot``'s
Python package or assumes its internal layout beyond locating its own
declared, versioned CLI entry point (``manage-instruction-projections.py``'s
``render-local-cache`` operation) -- it invokes that payload-local script
across a process boundary (a bounded subprocess whose whole tree is killed
on timeout, never a bare ``subprocess.run(timeout=...)``, which only
terminates its direct child).

Every entry point here is deliberately best-effort: customizing-
copilot not being installed, the repo not resembling a projected-instruction
root, a subprocess timeout, or any other failure are all absorbed rather
than raised. This is a convenience refresh at a lifecycle boundary, never a
gate on ``start_session`` succeeding -- a render failure must never fail a
local spawn. Structured outcomes and warning logs make degraded delivery visible.

Unlike ``agent_worktrees.local_cache_refresh`` (an ordinary one-shot CLI
command, free to block its own process), this module runs inside
``agent-bridge``'s own long-lived asyncio event loop, shared by every
concurrent session this daemon serves. Every subprocess call here is
therefore natively async (``asyncio.create_subprocess_exec`` +
``asyncio.wait_for``, never a synchronous call or a background thread a
timeout could only abandon, not actually stop) -- including plugin-identity
resolution, which runs in its own throwaway subprocess (this module's own
``__main__`` entry point) rather than in-process, for the same reason
``agent_worktrees.local_cache_refresh`` isolates it: ``resolve_active_
plugins()`` performs identity verification and filesystem discovery.
Global-only lookup avoids scanning unrelated registered projects; isolating
discovery still bounds its I/O without blocking concurrent sessions.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

log = logging.getLogger(__name__)

RefreshStatus = Literal["ready", "partial", "unavailable", "failed", "timeout", "skipped"]


@dataclass(frozen=True)
class RefreshResult:
    status: RefreshStatus
    changed: int = 0
    unchanged: int = 0
    warnings: int = 0
    blocking: int = 0
    detail: str = ""
    removed: int = 0
    generation: str = ""
    reused: bool = False
    counts_known: bool = True

    @property
    def diagnostic(self) -> str:
        counts = (
            f"{self.changed} installed, {self.unchanged} unchanged, "
            f"{self.removed} removed, {self.warnings} warnings, {self.blocking} failures"
        )
        if not self.counts_known:
            counts = f"publication counts unavailable, {self.blocking} failures"
        suffix = f"; {self.detail}" if self.detail else ""
        return f"[local-guidance] {self.status}: {counts}{suffix}"


@dataclass(frozen=True)
class _RunResult:
    status: Literal["completed", "failed", "timeout"]
    stdout: str = ""
    returncode: int | None = None
    detail: str = ""


def _report(result: RefreshResult) -> RefreshResult:
    if result.status != "ready" or result.warnings or result.detail:
        log.warning(result.diagnostic)
    return result


def _checkout_root(path: str | Path) -> Path:
    candidate = Path(path).absolute()
    for root in (candidate, *candidate.parents):
        if (root / ".git").exists():
            return root
    return candidate


def _process_start_time(pid: int) -> str | None:
    if sys.platform == "darwin":
        # Bridge already requires agent-procutil[metrics], which supplies psutil.
        # Its public native backend supports Darwin without a /proc dependency.
        import psutil

        try:
            value = psutil.Process(pid).create_time()
        except psutil.NoSuchProcess:
            return None
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError("Darwin process birth identity is invalid")
        return f"darwin:{value!r}"
    from zdd.diagnostics import process_start_time

    result: str | None = process_start_time(pid)
    return result


def _render_result(stdout: str, returncode: int) -> RefreshResult:
    data = json.loads(stdout)
    if not isinstance(data, dict) or data.get("operation") != "render-local-cache":
        raise ValueError("renderer returned an invalid result")
    for key in ("changed", "written", "removed", "unchanged"):
        value = data.get(key)
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            raise ValueError(f"renderer returned invalid {key} paths")
    for key in ("warnings", "blocking"):
        if type(data.get(key)) is not int or data[key] < 0:
            raise ValueError(f"renderer returned an invalid {key} count")
    if not isinstance(data.get("findings"), list) or any(
        not isinstance(item, dict) for item in data["findings"]
    ):
        raise ValueError("renderer returned invalid findings")
    changed, unchanged = len(data["written"]), len(data["unchanged"])
    blocking = data["blocking"]
    status: RefreshStatus = "ready"
    if blocking:
        status = "partial" if changed + unchanged else "failed"
    elif returncode:
        status = "failed"
    detail = f"renderer exited {returncode}" if returncode else ""
    findings = "; ".join(
        f"{item.get('check')}: {item.get('path')}: {item.get('message')}"
        for item in sorted(data["findings"], key=lambda item: item.get("severity") != "blocking")[:3]
    )[:1000]
    if findings:
        detail = f"{detail}; {findings}" if detail else findings
    return RefreshResult(status, changed, unchanged, data["warnings"], blocking, detail, len(data["removed"]))


_SIBLING_PLUGIN_NAME = "customizing-copilot"
_SIBLING_RELATIVE_SCRIPT = (
    Path("skills")
    / "reviewing-customizations"
    / "scripts"
    / "manage-instruction-projections.py"
)

# This sits directly in the local-spawn critical path (gating `start_session`
# for up to this long before the agent process is even launched) -- a short,
# explicit bound, not this plugin's own far more generous `PhasedTimeouts`
# (sized for remote/codespace connect patience, not a local pre-spawn
# refresh). Mirrors `agent_worktrees.local_cache_refresh`'s own
# `SESSIONSTART_MAX_TIMEOUT_S` precedent for the same reason: a hook/spawn
# boundary's own deadline budget is far tighter than create/resume's. This
# is the budget each bounded subprocess's own `wait_for` gets -- NOT
# including tree-kill cleanup on a timeout (see `_CLEANUP_GRACE_S` below
# for the genuine hard ceiling on total wall time).
LOCAL_SPAWN_MAX_TIMEOUT_S = 5.0
# Worst-case wall time `_kill_tree` can add ON TOP OF a subprocess's own
# `wait_for` timeout, once per `refresh_local_cache` call (only one of the
# resolution/render subprocesses can be the one that actually times out
# and pays this in a given call). On Windows this bounds the final
# `proc.wait()` after the Job Object close already requested termination
# (the close itself is not a further wait); on POSIX it bounds `proc.
# wait()` after `os.killpg`'s `SIGKILL`, which is immediate but still
# needs the kernel to finish reaping. The genuine hard ceiling on
# `refresh_local_cache`'s own total wall time is therefore `timeout +
# _CLEANUP_GRACE_S`, never `timeout` alone -- asserted directly in
# `test_descendant_of_a_timed_out_render_does_not_survive`.
_CLEANUP_GRACE_S = 1.5
# Identity resolution and rendering share one deadline; rendering uses
# whatever budget remains after the identity-verified lookup.
# The scope name resolve_active_plugins() uses for a plugin's machine-wide
# (non-project-specific) activation -- see ActivePlugin.root_for_scope().
_GLOBAL_SCOPE = "global"


def _select_global_root(home: Path) -> Path | None:
    """Return the identity-verified, global-scope-only root for
    ``_SIBLING_PLUGIN_NAME``, or ``None`` when zero or more than one active
    plugin matches -- failing closed on missing or ambiguous provenance,
    never picking one arbitrarily. Runs in-process: this function is only
    ever invoked from this module's own bounded subprocess entry point
    (``__main__`` below), never directly from the asyncio event loop -- see
    the module docstring for why.
    """
    try:
        from plugin_activation import resolve_active_plugins

        override = os.environ.get("COPILOT_HOME", "").strip()
        copilot_home = (
            Path(override) if override and os.path.isabs(override) else home / ".copilot"
        )
        report = resolve_active_plugins(
            home=home, copilot_home=copilot_home,
            include_projects=False, plugin_names=(_SIBLING_PLUGIN_NAME,),
        )
    except Exception as exc:
        log.warning("Global projection renderer discovery failed: %s", exc)
        return None
    candidate_roots = [
        root
        for plugin in report.active.values()
        if plugin.name == _SIBLING_PLUGIN_NAME
        for root in [plugin.root_for_scope(_GLOBAL_SCOPE)]
        if root is not None
    ]
    return candidate_roots[0] if len(candidate_roots) == 1 else None


async def _kill_tree(
    proc: asyncio.subprocess.Process,
    job_handle: Any | None,
    expected_group_identity: str | None,
) -> None:
    """Kill ``proc``'s whole process tree, never just the direct child --
    both the resolution and render subprocesses can spawn descendants (Git
    child processes, an ``agent-worktrees`` lookup) that a bare
    ``proc.kill()`` alone would leave running past a timeout.

    Windows: ``job_handle.close()`` (``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``)
    is the authoritative kill here, not a heuristic -- it terminates every
    process still assigned to the per-invocation kill-on-close Job Object
    (see ``_run_bounded``), independent of what state the direct child is
    in. ``job_handle`` is only ever ``None`` on Windows when Job Object
    setup itself failed (rare); ``_run_bounded`` refuses to use an
    unprotected process in that case (see its own docstring), so this
    function is never actually called with ``job_handle is None`` on
    Windows in practice -- there is deliberately no weaker fallback here
    for that path.

    POSIX: signals the whole process group directly via ``os.killpg``,
    using ``proc.pid`` itself as the pgid -- **not** a live
    ``os.getpgid(pid)`` lookup (as ``procgroup.safe_killpg`` does), which
    this exact scenario breaks: a direct child that already exited quickly
    (e.g. a descendant inherited its stdout/stderr handles and is the only
    thing still running) has often already been reaped by asyncio's own
    SIGCHLD watcher by the time this runs, making ``os.getpgid(proc.pid)``
    fail with ``ProcessLookupError`` even though the *group* (and the
    surviving descendant in it) is still very much alive. ``proc.pid`` is
    a safe stand-in for the pgid here specifically because this process
    was spawned with ``start_new_session=True`` (``_run_bounded``), which
    makes a POSIX child its own session and process-group leader at
    creation -- an invariant true regardless of whether the leader itself
    later exits or is reaped.

    This repository's PID-destruction rule requires identity verification
    before any destructive termination by numeric ID, since an exited and
    reaped PID is eventually reusable by an unrelated process. ``_run_
    bounded`` captures ``expected_group_identity`` through this module's
    native birth-identity adapter immediately after spawn, before any
    reaping could occur. Linux retains the ZDD identity reader; macOS uses
    the already-required psutil native backend. A missing *baseline*
    fails this check closed and the
    group is never signaled. With a baseline established, this function
    re-reads the *current* occupant's start-time token for that same
    numeric ID before signaling: a live, **different** identity there
    means the PID has already been recycled, and the group signal is
    refused outright (never killpg'd). A ``None`` *current* reading (the
    common case this whole fix exists for -- the original leader already
    exited and was reaped, with no new process having claimed that exact
    number yet) is not itself evidence of a mismatch and does not block
    the signal -- only a confirmed, live, differing identity does, and
    only once a real baseline was captured to compare against. Still
    refuses to signal this call's own process group (the same safety
    check ``procgroup.safe_killpg`` makes) before ever calling
    ``os.killpg``."""
    if job_handle is not None:
        with contextlib.suppress(Exception):
            job_handle.close()
    elif sys.platform != "win32":
        with contextlib.suppress(Exception):
            import signal

            # Unavailable birth evidence never authorizes a group signal.
            # A known baseline may outlive its reaped leader, but a confirmed
            # different current occupant must still refuse numeric-ID cleanup.
            current_identity = _process_start_time(proc.pid)
            identity_established = expected_group_identity is not None
            identity_mismatch = (
                identity_established
                and current_identity is not None
                and current_identity != expected_group_identity
            )
            if (
                identity_established
                and not identity_mismatch
                and proc.pid != os.getpgid(0)
            ):
                with contextlib.suppress(
                    ProcessLookupError, PermissionError, OSError
                ):
                    os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(Exception):
        proc.kill()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(proc.wait(), timeout=_CLEANUP_GRACE_S)


async def _run_bounded_result(
    argv: list[str], *, timeout: float | None, env: dict[str, str] | None = None,
    retire_group: bool = False,
) -> _RunResult:
    """Run ``argv``, bounded by ``timeout``; kill the whole process tree
    (see ``_kill_tree``) rather than just the direct child if it runs over.
    Returns a bounded outcome, retaining stdout even on a nonzero exit so
    partial safe installation can be diagnosed.

    Windows: spawned via ``agent_procutil.spawn_in_kill_on_close_job`` --
    a per-invocation kill-on-close Job Object, closed unconditionally in
    this function's own ``finally`` (on success *and* failure, not only on
    a timeout) -- a descendant can outlive the direct child via inherited
    stdio handles even on an otherwise clean completion, and closing the
    job is the one thing that reaches it regardless. ``no_window_flags()``
    is passed alongside so this short-lived captured child never allocates
    a visible console window under agent-bridge's own windowless resident
    daemon (``docs/patterns/windows-background-process-launch.md``). Job
    arming is **mandatory**, not best-effort: if the Job Object itself
    fails to attach (``job_handle is None`` -- ``spawn_in_kill_on_close_
    job`` still resumes the process in that case, by its own contract),
    this function kills that unprotected process immediately and returns
    a failed outcome rather than ever calling ``communicate()`` against it --
    never proceeding with a spawn this module's own whole-tree guarantee
    couldn't actually honor. POSIX: spawned with ``start_new_session=
    True`` so the child leads its own process group, reached via a direct,
    identity-verified ``os.killpg`` on a timeout (see ``_kill_tree``'s own
    docstring for the identity check and why not ``procgroup.
    safe_killpg``).

    ``asyncio.CancelledError`` is a ``BaseException``, not an ``Exception``
    -- a plain ``except Exception`` around the ``communicate()`` await
    would let a cancelled ``start_session`` (daemon shutdown, request
    teardown) skip tree cleanup entirely, leaving the just-spawned
    resolver/render process (and its descendants) running. This catches
    cancellation separately, shields the same cleanup so it isn't itself
    cancelled mid-kill (the pattern ``session_host/endpoints.py``'s own SSH
    probe cleanup already uses), then re-raises -- cancellation must still
    propagate, only the leak is closed.
    """
    from agent_procutil import no_window_flags, spawn_in_kill_on_close_job

    cleanup_attempted = False
    try:
        proc, job_handle = await spawn_in_kill_on_close_job(
            *argv,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            start_new_session=(sys.platform != "win32"),
            creationflags=no_window_flags(),
        )
    except Exception as exc:
        return _RunResult("failed", detail=f"subprocess launch failed: {exc}")
    expected_group_identity: str | None = None
    if sys.platform != "win32":
        with contextlib.suppress(Exception):
            # Captured immediately after spawn, before any await that
            # could let the process exit and be reaped -- this is the
            # identity token `_kill_tree` later re-verifies against.
            expected_group_identity = _process_start_time(proc.pid)
    if sys.platform == "win32" and job_handle is None:
        # Job Object setup failed; the process is already running
        # unprotected (spawn_in_kill_on_close_job's own contract still
        # resumes it). Refuse to use it rather than fall back to a weaker
        # guarantee this module doesn't actually make.
        with contextlib.suppress(Exception):
            proc.kill()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=_CLEANUP_GRACE_S)
        return _RunResult("failed", detail="mandatory Windows Job containment unavailable")
    if retire_group and job_handle is None and expected_group_identity is None:
        # asyncio exposes no public close for captured subprocess pipes.
        # Close only this owned transport; never signal an unverified group.
        with contextlib.suppress(Exception):
            transport = getattr(proc, "_transport", None)
            if transport is not None:
                transport.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(proc.wait(), timeout=_CLEANUP_GRACE_S)
        return _RunResult(
            "failed",
            detail="process birth identity unavailable; preparation stopped; descendant cleanup is unconfirmed",
        )
    exit_watch: asyncio.Task[None] | None = None

    async def retire_after_owner_exit() -> None:
        nonlocal cleanup_attempted
        # Process.wait() can itself await pipe closure on asyncio transports.
        # The public returncode is updated independently when the owner exits.
        while proc.returncode is None:
            await asyncio.sleep(0.02)
        cleanup_attempted = True
        await _kill_tree(proc, job_handle, expected_group_identity)

    try:
        if retire_group:
            exit_watch = asyncio.create_task(retire_after_owner_exit())
        try:
            stdout, _stderr = await asyncio.wait_for(
                proc.communicate(), timeout=timeout
            )
        except BaseException as exc:
            cleanup_attempted = True
            with contextlib.suppress(Exception):
                await asyncio.shield(
                    _kill_tree(proc, job_handle, expected_group_identity)
                )
            if isinstance(exc, asyncio.CancelledError):
                raise
            status: Literal["failed", "timeout"] = (
                "timeout" if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) else "failed"
            )
            return _RunResult(status, detail=f"subprocess {status}: {exc}")
        return _RunResult(
            "completed",
            stdout.decode("utf-8", errors="replace"),
            proc.returncode,
            _stderr.decode("utf-8", errors="replace").strip()[:1000],
        )
    finally:
        if exit_watch is not None:
            if not exit_watch.done():
                exit_watch.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await exit_watch
        if job_handle is not None:
            with contextlib.suppress(Exception):
                job_handle.close()
        elif retire_group and not cleanup_attempted:
            with contextlib.suppress(Exception):
                await asyncio.shield(_kill_tree(proc, None, expected_group_identity))


async def _run_bounded(
    argv: list[str], *, timeout: float, env: dict[str, str] | None = None
) -> str | None:
    """Compatibility interface for callers requiring only clean stdout."""
    result = await _run_bounded_result(argv, timeout=timeout, env=env)
    return result.stdout if result.status == "completed" and result.returncode == 0 else None


async def _resolve_cli_script(
    home: Path, *, timeout: float, outcomes: list[RefreshResult] | None = None
) -> Path | None:
    """Resolve customizing-copilot's ``render-local-cache`` CLI script
    through identity-verified active-plugin evidence, never a bare directory
    scan (``docs/patterns/marketplace-installation-cells.md`` -- a
    self-declared ``plugin.json`` name alone is not installation identity).
    Runs ``_select_global_root`` in its own bounded subprocess (see the
    module docstring). Returns ``None`` -- failing closed -- when
    customizing-copilot isn't resolved at the global scope (or is
    ambiguous), its script isn't present at the reported root, resolution
    itself doesn't complete within ``timeout``, or the subprocess call
    raises for any other reason."""
    discovery_detail = ""
    try:
        argv = [sys.executable, "-m", "agent_bridge.local_cache_refresh", str(home)]
        if outcomes is None:
            output = await _run_bounded(argv, timeout=timeout, env=dict(os.environ))
        else:
            run = await _run_bounded_result(argv, timeout=timeout, env=dict(os.environ))
            if run.status != "completed" or run.returncode != 0:
                status: RefreshStatus = "timeout" if run.status == "timeout" else "failed"
                outcomes.append(RefreshResult(
                    status, detail=f"renderer discovery: {run.detail or run.returncode}"
                ))
                return None
            output = run.stdout
            discovery_detail = run.detail
        if not output or not output.strip():
            detail = "no unique identity-verified global renderer"
            if discovery_detail:
                detail += f": {discovery_detail}"
                if outcomes is not None:
                    outcomes.append(RefreshResult("failed", detail=detail))
                return None
        else:
            script = Path(output.strip()) / _SIBLING_RELATIVE_SCRIPT
            if script.is_file():
                return script
            detail = "resolved renderer script is missing"
        if outcomes is not None:
            outcomes.append(RefreshResult("unavailable", detail=detail))
    except Exception as exc:
        if outcomes is not None:
            outcomes.append(RefreshResult("failed", detail=f"renderer discovery: {exc}"))
    return None


def _resolve_same_cell_agent_worktrees_path() -> str | None:
    """When a ``COPILOT_EXTENSIONS_CONTEXT`` receipt is present (every
    namespaced marketplace cell's own runtime gate sets this --
    ``scripts/runtime-gate.sh`` -- not a rare configuration), resolve the
    same-cell ``agent-worktrees`` binstub directly: a single, concrete
    path compatible with ``--agent-worktrees-path``'s single-string
    contract, rather than the multi-token, execution-time-revalidating
    launch prefix ``session_lifecycle_cli._agent_worktrees_launch_
    prefix()`` returns for its own different purpose (invoking an
    arbitrary peer *command*, not naming a path to pass elsewhere).

    Identity is still verified here -- ``_peer_launch.validate_owner``
    performs the same receipt/certificate check the wrapper prefix's own
    first validation step does -- but only at **resolution** time, not
    re-checked again at the moment the downstream CLI actually execs the
    binstub (the wrapper prefix's own extra guarantee). This is a
    deliberate, bounded, documented trade-off: a narrow execution-time
    TOCTOU window is preferred over silently discarding the whole
    same-cell-rendering feature for every namespaced-cell install, which
    is what skipping the render entirely would do.

    ``cellRoot/plugins/agent-worktrees`` is only the peer's **durable**
    installation root (``install.json``, ``versions/``, ``state/`` --
    stable across upgrades); the actual payload (where ``bin/payload/
    agent-worktrees`` lives) is wherever that peer's own receipt
    currently points, which can be a versioned subdirectory. Resolving
    the binstub candidate directly under the durable root -- as an
    earlier revision of this function did -- is always wrong for that
    layout, so the candidate is never found and this silently degraded
    to an always-empty (safe, but non-functional) same-cell path. This
    reads the peer's own ``install.json`` receipt the same way
    ``_peer_launch.launch()`` does to get its real, current
    ``payloadRoot`` before building the candidate. Returns ``None`` on
    any resolution failure or when no receipt is present at all, never
    raising."""
    try:
        from . import _peer_launch

        from .session_lifecycle_cli import _agent_bridge_installation_context

        explicit_context = _agent_bridge_installation_context()
        if not explicit_context:
            return None
        from .session_lifecycle_cli import _agent_bridge_owner_root

        own = _peer_launch.validate_owner(
            "agent-bridge", _agent_bridge_owner_root(), explicit_context
        )
        cell = Path(own["cellRoot"])
        durable = cell.parent.parent
        primitive = _peer_launch._load_primitive(
            Path(_peer_launch.__file__).with_name("_installation_context.py"),
            "_owner_installation_context",
        )
        peer_receipt = cell / "plugins" / "agent-worktrees" / "install.json"
        peer = _peer_launch._active_context(
            primitive, peer_receipt, durable, "agent-worktrees", cell, {}
        )
        peer_root = Path(peer["payloadRoot"])
        name = "agent-worktrees.cmd" if sys.platform == "win32" else "agent-worktrees"
        candidate = peer_root / "bin" / "payload" / name
        return str(candidate) if candidate.is_file() else None
    except Exception:
        return None


def _resolve_agent_worktrees_path() -> tuple[str | None, bool]:
    """Resolve the ``--agent-worktrees-path`` argument the sibling CLI
    accepts, preferring same-cell-validated resolution over a bare ambient
    ``PATH``/``~/.local/bin`` lookup (``docs/patterns/marketplace-
    installation-cells.md`` -- a plugin name alone never selects a
    runtime, and an ambient shim could belong to a *different*
    marketplace installation cell than this exact agent-bridge install).

    Returns ``(path, must_skip_render)``. ``session_lifecycle_cli.
    _agent_worktrees_launch_prefix()`` already does this same-cell
    resolution for agent-bridge's own handoff-check CLI. Its legacy command
    compatibility path returns a single-element list compatible with
    ``--agent-worktrees-path``. A legacy installed-runtime prefix cannot
    be represented by that argument, so it retains optional renderer lookup.
    With an explicit or service-derived cell receipt, it instead
    returns a multi-token, receipt-revalidating launch prefix that same
    CLI argument was never designed to carry; ``_resolve_same_cell_
    agent_worktrees_path()`` resolves the equivalent single path directly
    in that case instead. Only if *that* also fails to resolve (the
    binstub genuinely isn't at the expected same-cell location) does this
    return ``(None, True)``: skip the render entirely for this round
    rather than ever silently falling through to the downstream CLI's own
    ambient lookup, which would discard the only same-cell evidence this
    call had. A receipt-less, genuinely unresolvable lookup (ambient
    `agent-worktrees` just isn't installed) returns ``(None, False)`` --
    never worse than today's behavior, since there was no same-cell
    evidence to discard in the first place."""
    try:
        from . import _peer_launch
        from .session_lifecycle_cli import (
            _agent_bridge_installation_context,
            _agent_worktrees_launch_prefix,
        )

        prefix = _agent_worktrees_launch_prefix()
    except _peer_launch.ContextRefused:
        return None, True
    except Exception:
        return None, False
    if isinstance(prefix, list) and len(prefix) == 1 and prefix[0]:
        return prefix[0], False
    if _agent_bridge_installation_context():
        same_cell = _resolve_same_cell_agent_worktrees_path()
        if same_cell:
            return same_cell, False
        return None, True
    return None, False


async def refresh_local_cache(
    repo_root: str | Path,
    *,
    home: Path | None = None,
    timeout: float = LOCAL_SPAWN_MAX_TIMEOUT_S,
) -> RefreshResult:
    """Best-effort refresh of every enabled source's gitignored
    auto-discovered local instruction body under ``repo_root``, before a local
    spawn's Copilot CLI process is launched.

    Call this only for a ``target.type == "local"`` spawn whose ``target.
    cwd`` has already been confirmed to be a real, local directory --
    never for ``"command"``/``"ssh"`` targets (Codespaces, containers,
    elevated relays, and other non-local providers; see ``session_start.
    py``). ``timeout`` bounds the subprocess ``wait_for`` budget, split
    between resolving the sibling's CLI script and invoking it with the actual elapsed-time
    remainder. The genuine hard ceiling on this call's own **total** wall
    time is ``timeout + _CLEANUP_GRACE_S`` -- not ``timeout`` alone --
    since a timed-out subprocess's tree-kill cleanup (see ``_kill_tree``)
    adds that much more on top, at most once per call (only one of the two
    subprocesses can be the one that actually times out and pays it). A
    timeout, or any other failure at either step, simply means the refresh
    doesn't complete this round -- never worse than not calling it at all,
    and never raised to the caller (a render failure must never fail the
    spawn itself) EXCEPT a genuine ``asyncio.CancelledError``, which always
    propagates (see ``_run_bounded``)."""
    home = home or Path.home()
    started = time.monotonic()
    try:
        if timeout <= 0:
            return _report(RefreshResult("timeout", detail="no refresh budget remains"))
        repo_root = _checkout_root(repo_root)
        outcomes: list[RefreshResult] = []
        script = await _resolve_cli_script(
            home, timeout=timeout, outcomes=outcomes
        )
        if script is None:
            return _report(outcomes[-1] if outcomes else RefreshResult(
                "unavailable", detail="renderer discovery produced no script"
            ))
        argv = [
            sys.executable,
            str(script),
            "render-local-cache",
            str(repo_root),
            "--json",
            "--installed-root",
            str(
                (Path(os.environ["COPILOT_HOME"].strip())
                 if os.environ.get("COPILOT_HOME", "").strip()
                 and os.path.isabs(os.environ["COPILOT_HOME"].strip())
                 else home / ".copilot")
                / "installed-plugins"
            ),
        ]
        agent_worktrees_command, must_skip_render = _resolve_agent_worktrees_path()
        if must_skip_render:
            # A same-cell receipt exists but couldn't be reduced to the
            # single-string shape this CLI argument accepts -- never
            # silently discard that evidence by falling through to the
            # downstream CLI's own ambient lookup (docs/patterns/
            # marketplace-installation-cells.md). Skip this round.
            return _report(RefreshResult(
                "skipped", detail="same-cell agent-worktrees evidence unavailable"
            ))
        if agent_worktrees_command:
            argv += ["--agent-worktrees-path", agent_worktrees_command]
        render_timeout = timeout - (time.monotonic() - started)
        if render_timeout <= 0:
            return _report(RefreshResult("timeout", detail="no render budget remains"))
        run = await _run_bounded_result(
            argv, timeout=render_timeout, env=dict(os.environ)
        )
        if run.status != "completed":
            return _report(RefreshResult(run.status, detail=f"renderer: {run.detail}"))
        if run.returncode is None:
            raise ValueError("renderer returned no exit status")
        try:
            result = _render_result(run.stdout, run.returncode)
        except (ValueError, TypeError) as exc:
            return _report(RefreshResult(
                "failed",
                detail=f"renderer exited {run.returncode}; invalid result: {exc}; {run.detail}",
            ))
        if run.detail:
            result = replace(result, detail=f"{result.detail}; stderr: {run.detail}".strip("; ")[:2000])
        return _report(result)
    except Exception as exc:
        return _report(RefreshResult("failed", detail=f"local refresh failed: {exc}"))


if __name__ == "__main__":
    # Subprocess entry point for `_resolve_cli_script` (``python -m
    # agent_bridge.local_cache_refresh <home>``): print the resolved root,
    # or an empty line when none (or ambiguously many) resolve. Deliberately
    # minimal and crash-free -- a bare `print('')` on any unexpected argv
    # shape, never a traceback a caller would need to parse out of stderr.
    _home = Path(sys.argv[1]) if len(sys.argv) > 1 else Path.home()
    _root = _select_global_root(_home)
    print(str(_root) if _root is not None else "")
