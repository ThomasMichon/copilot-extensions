"""agent-bridge integration: spawn a worker agent to execute a task.

agent-dispatch stays decoupled from agent-bridge -- it shells out to the
``agent-bridge`` CLI binstub when present, and degrades gracefully (leaving the
task queued for any worker to claim) when it is not. agent-bridge is an
*optional* producer of workers, never a hard dependency, so agent-dispatch
remains a standalone plugin usable where no bridge exists.
"""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
from collections.abc import Callable
from typing import Literal

from . import bridge_remote, remote_dispatch as remote_dispatch
from .bridge_agent_registry import (
    _AGENT_NOT_FOUND,
    _AGENT_SHOW_UNSUPPORTED,
    _NotFound,
    _Unsupported,
    _resolve_agent_record,
    agent_is_registered,
    parse_agent_names,
    parse_agents,
    preflight_headless_agent,
    registered_agent,
    registered_agent_names,
    registered_agent_project,
    registered_agents,
)
from .procutil import (
    agent_bridge_launch_prefix,
    no_window_kwargs,
    run_ssh_command as run_ssh_command,
)
from .worker_charter import OPERATING_PROCEDURES_CHARTER_NAME
from .startup_process import StartupOutcomeUnknown as StartupOutcomeUnknown, run_startup

# Re-exported from bridge_agent_registry (extracted for module size) so
# every existing `bridge.X` call/patch site is unaffected.
__all__ = [
    "_AGENT_NOT_FOUND",
    "_AGENT_SHOW_UNSUPPORTED",
    "_NotFound",
    "_Unsupported",
    "_resolve_agent_record",
    "agent_is_registered",
    "parse_agent_names",
    "parse_agents",
    "preflight_headless_agent",
    "registered_agent",
    "registered_agent_names",
    "registered_agent_project",
    "registered_agents",
]

DEFAULT_WORKER_AGENT = "task-worker"


class BridgeUnavailable(RuntimeError):
    """Raised when the agent-bridge CLI is not available on this host."""


class BridgeCarriedSessionBusy(BridgeUnavailable):
    """Raised when a carried session (same exclusive key, prior attempt) is
    confirmed still live/busy -- not gone -- and declines a resume.

    This is a **legitimate deferral**, not a spawn failure: the prior body is
    genuinely still doing work. Callers must not treat it like an ordinary
    :class:`BridgeUnavailable` (which the supervisor fails the reservation
    for, burning a dead-letter-counted attempt); they should instead defer the
    reservation (see :meth:`agent_dispatch.queue.TaskQueue.defer_spawn`) so a
    fresh attempt re-checks liveness next cycle without being counted as a
    failure.
    """


class BridgeContinuationPending(BridgeCarriedSessionBusy):
    """Raised when a session declined continuation pre-admission (exit 75 busy or
    post-wake exit 69/75) without confirmed prompt delivery.

    Subclasses :class:`BridgeCarriedSessionBusy` (and :class:`BridgeUnavailable`)
    so callers such as :func:`spawn_or_resume_worker` never spawn a replacement
    for the live/revived session, while cold-resume repair retains durable
    ``pending`` continuation state until the steering prompt is confirmed delivered.
    """


def _agent_bridge_launch_prefix() -> list[str] | None:
    """Resolve an argv prefix that runs the ``agent-bridge`` CLI **without**
    routing through a Windows ``.cmd``/``.bat`` shim.

    ``spawn_worker`` hands the autopilot seed to ``agent-bridge create`` and
    ``send_nudge`` hands an arbitrary message to ``agent-bridge send``; both can
    contain shell metacharacters (``&``, ``(``, ``)``, ``<``, ``>``, backtick).
    On Windows a ``subprocess`` launch of the ``agent-bridge.cmd`` binstub runs
    it through ``cmd.exe``, whose ``%*`` re-parse treats those characters as
    command operators and corrupts the arguments -- the shim then fails with
    WinError 2 ("The system cannot find the file specified"). This is the
    BatBadBut class of bug (the same one ``embody._agent_worktrees_launch_prefix``
    fixes for the ``agent-worktrees`` binstub). Invoking the interpreter directly
    (``python -m agent_bridge``) bypasses ``cmd.exe`` entirely, so the argument is
    delivered verbatim.

    Resolve the agent-bridge runtime interpreter via the **standardized spawn
    flow** (:func:`~agent_dispatch.procutil.resolve_runtime_python` -- the
    canonical versioned-runtime resolver the binstubs use), **not** a hard-coded
    ``venv`` path (which misses the ``versions/<ver>`` slot layout and then falls
    back to a ``.ps1`` ``subprocess`` cannot exec on Windows). Fall back to the
    ``agent-bridge`` binstub on PATH only on POSIX (its shims are plain exec
    scripts and do not re-parse). Returns ``None`` when neither is resolvable."""
    return agent_bridge_launch_prefix()


def bridge_available() -> bool:
    """True if the ``agent-bridge`` CLI can be launched on this host."""
    return _agent_bridge_launch_prefix() is not None


def worker_prompt(task_id: str, *, worker_id: str, route: str = "") -> str:
    """Build the instruction prompt handed to a spawned worker agent.

    ``route`` is the coordinator **routing intent** (a leading ``agent-dispatch``
    flag fragment: ``""`` for the default local coordinator, or ``" --shared"``
    for the env-configured shared moniker). The default carries **no** endpoint,
    so each command rediscovers the live local coordinator -- transparent to a
    zero-downtime port cutover. A raw ``--url`` endpoint is never baked into a
    worker (the caller rejects that combination); routing is by discovery or a
    stable moniker only.

    This is still a **thinner** seed than
    :func:`agent_dispatch.embody_prompts.autopilot_worker_prompt`: it remains
    the embody-unavailable fallback, so it does not invent the autopilot
    contract-net / goal-loop guidance that only the richer seed owns. It does,
    however, follow the same short "event + charter pointers + concrete
    commands" shape so the universal operating-procedures contract is never
    re-inlined per event. See ``create_cli.py``'s embody-unavailable fallback
    for the loud warning this thinner seed prints when this path is used.
    """
    ad = f"agent-dispatch{route}"
    if route:
        discover = f"Use the payload-local `{ad}` CLI (targets the shared coordinator moniker) "
    else:
        discover = (
            "Use the payload-local `agent-dispatch` CLI without `--url` so each "
            "command resolves the live local coordinator "
        )
    return (
        f"You are an agent-dispatch task worker (worker id: {worker_id}). Task "
        f"{task_id} is queued for you. {discover}for each command. Start by "
        f"reading this session's operating procedures now: `{ad} charter show "
        f"{OPERATING_PROCEDURES_CHARTER_NAME}`. The steps below are only the "
        f"per-invocation mechanics. "
        f"Steps: (1) read it with `{ad} show {task_id}`; "
        f"(2) claim it with `{ad} claim {task_id} --worker {worker_id}` "
        f"(add `--capability <cap>` for each capability the task requires); "
        f"(3) `{ad} start {task_id} {worker_id}`, then run "
        f"`{ad} steer take {task_id} {worker_id} --all` and incorporate any "
        f"pending operator guidance before doing the work described in the "
        f"task's prompt/payload; "
        f"(4) record any real status transitions with `{ad} progress "
        f"{task_id} {worker_id} --phase <phase> --summary "
        f'"<one line>"`; '
        f"(5) `{ad} complete {task_id} {worker_id} --result-ref <ref>`. "
        f"On a recoverable snag, `{ad} yield {task_id} {worker_id} "
        f"--note <why>` returns it to the queue."
    )


def _record_is_direct_spawn_target(record: dict[str, object] | None) -> bool:
    """Whether an agent-bridge metadata record is a first-class direct target."""
    if not isinstance(record, dict):
        return True
    return bool(record.get("spawnable_as_target", True))


def _spawn_worker_via_worktree(
    *,
    exe: list[str],
    task_id: str,
    agent: str,
    charter: str | None = None,
    worker_id: str,
    prompt: str,
    route: str,
    project: str | None,
    target_dir: str | None,
    worktree_id: str | None,
    reclaim: bool,
    wait: bool,
    json_output: bool,
    timeout: float | None,
) -> subprocess.CompletedProcess[str]:
    """Embody a bound-charter worker by worktree handle, not by charter target.

    Phase 4 of agent-bridge-worktree-native-agents: a charter is a spawn
    *profile*, not a direct target. The worktree is created/resolved first
    (binding ``--agent <charter or agent>`` at the ground layer), then
    agent-bridge is addressed by the **worktree handle** so the bound
    charter's spawn shape is auto-applied by Phase 3's
    ``_apply_bound_charter()`` path.
    """
    from . import embody
    from .bridge_continuation_cli import continuation_arguments

    if worktree_id:
        ensured_worktree_id = worktree_id
    else:
        if not project:
            raise BridgeUnavailable(
                f"headless agent profile {agent!r} requires a project/worktree "
                "context so agent-dispatch can create a bound worktree first"
            )
        created = embody.create_worktree(
            project=project,
            interface="bridge",
            task_id=task_id,
            reservation_key=f"bridge:{worker_id}",
            attempt=1,
            driver="agent-dispatch",
            supervisor="bridge",
            timeout=timeout,
            agent=charter or agent,
        )
        ensured_worktree_id = str(created["worktree"])

    if reclaim:
        # Route through the same stop-then-revalidate-then-force sequence as
        # the direct-spawn path (see spawn_worker's own docstring) -- a bound
        # -charter worker must never blindly 'resume --force' over a live
        # interactive CLI either, which would recreate the exact
        # duplicate-controller race this whole reclaim path exists to
        # prevent.
        from . import bridge_reclaim

        return bridge_reclaim.resume_worktree_and_send(
            ensured_worktree_id, prompt, exe=exe, agent=agent,
            caller=f"agent-dispatch:{worker_id}", wait=wait,
            json_output=json_output, timeout=timeout,
        )

    from . import bridge_reclaim

    resumed, session_id = bridge_reclaim._resume(
        ensured_worktree_id, exe=exe, force=False, timeout=timeout,
    )
    if resumed.returncode != 0:
        return resumed
    if session_id is None:
        return bridge_reclaim._no_session_id_failure(resumed)

    send_cmd = [
        *exe, *continuation_arguments(
            session_id, wait=wait, communication=30.0 if timeout is None else timeout,
            caller=f"agent-dispatch:{worker_id}",
        ),
    ]
    sent = subprocess.run(  # noqa: S603 -- fixed argv, exe resolved via shutil.which
        send_cmd,
        input=prompt,
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
        **no_window_kwargs(),
    )
    if sent.returncode != 0 or not json_output:
        return sent

    return subprocess.CompletedProcess(
        args=sent.args,
        returncode=0,
        stdout=json.dumps({
            "session_id": session_id, "worktree": ensured_worktree_id, "reused": False,
        }),
        stderr=sent.stderr,
    )


def spawn_worker(
    task_id: str,
    *,
    agent: str = DEFAULT_WORKER_AGENT,
    charter: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    worker_id: str,
    prompt: str | None = None,
    route: str = "",
    project: str | None = None,
    target_dir: str | None = None,
    worktree_id: str | None = None,
    reclaim: bool = False,
    resume_worktree: bool = False,
    wait: bool = True,
    json_output: bool = False,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Spawn a worker agent via agent-bridge to claim + execute ``task_id``.

    Runs either:

    - ``agent-bridge [--json] create <agent> "<prompt>" --caller <id>
      [--no-wait]`` for a **venue/direct target**; or
    - for a hidden worktree-bound charter profile, creates/resolves the
      target worktree first and then routes through ``resume <worktree>`` +
      ``send <worktree>`` so agent-bridge applies the bound charter's spawn
      shape from the worktree.

    Raises :class:`BridgeUnavailable` if the needed CLI/runtime is unavailable;
    the caller degrades by leaving the task queued.

    ``prompt`` overrides the default worker seed (:func:`worker_prompt`). A caller
    embodying a task headlessly with richer semantics -- e.g. the supervisor's
    headless embody backend, which reuses the CLI autopilot seed so a
    headless-embodied task is driven identically to a CLI-embodied one -- passes
    the seed it wants delivered verbatim. ``route`` is threaded into the default
    seed only (ignored when ``prompt`` is supplied).

    ``json_output`` inserts the ``--json`` global flag before ``create`` so the
    created session id rides stdout as JSON -- the caller then records a recovery
    handle (the local agent-bridge session id) for liveness-gated auto-recovery
    of an orphaned reservation (see
    :func:`agent_dispatch.embody.parse_fleet_body_session` /
    :func:`agent_dispatch.embody.local_body_verdict`).

    ``resume_worktree`` resolves a retained allocation through its owning
    worktree's resume path without taking over a live interactive holder.
    It cannot be combined with the explicit, potentially forceful ``reclaim``.

    ``reclaim`` is agent-dispatch's own judgment that ``worktree_id`` is stale
    and safe to take over (e.g. an unclaimed handoff task past a bounded
    reconciliation window) -- it never implements the in-place replacement
    itself; that is agent-bridge's job. ``create --reclaim`` was removed
    (agent-bridge-cold-resume Phase 3), so this delegates to
    :func:`bridge_reclaim.resume_worktree_and_send`: resume ``worktree_id``
    and, if a live interactive CLI still holds it, stop it first (see that
    module's own docstring), then ``send`` the seed -- the old ``create
    --reclaim`` invocation's equivalent, done right this time.

    ``--caller`` (copilot-extensions#2202): without an explicit caller, `create`
    derives one from the *current process's own* worktree context -- meaningless
    for a long-running supervisor daemon that isn't itself running inside any
    single worktree. That leaves ``caller_worktree`` unset on the spawned target,
    so agent-worktrees' ``resolved_origin`` falls through to ``"user"`` (Picker-
    visible, freely drivable) instead of ``"delegate"`` (Picker-hidden) -- every
    autopilot-style worker this function spawns looked exactly like a worktree
    the operator created themselves, inviting accidental manual takeover of a
    live, task-owning worker. A stable, task-attempt-scoped synthetic identity
    here (it need not resolve to a real worktree; the origin check is presence-only)
    fixes that regardless of the daemon's own execution context.
    """
    exe = _agent_bridge_launch_prefix()
    if exe is None:
        raise BridgeUnavailable("agent-bridge CLI not found on PATH")
    from .hosting_policy import require_execution_harness

    record = _resolve_agent_record(
        agent,
        timeout=min(timeout, 8.0) if timeout is not None else 8.0,
        include_unaddressable=True,
    )
    remote_target = (
        ":" in agent or "@" in agent
        or (isinstance(record, dict) and record.get("type") in {"ssh", "remote", "container", "codespace"})
    )
    if (worktree_id or target_dir) and not remote_target:
        require_execution_harness(
            path=target_dir, project=project, worktree_id=worktree_id, timeout=timeout,
        )
    elif not remote_target:
        local_path = None
        if isinstance(record, dict) and _record_is_direct_spawn_target(record):
            if record.get("type") in (None, "command", "local"):
                local_path = record.get("cwd")
                if local_path is None:
                    local_path = record.get("target_dir")
        selected = (
            project if isinstance(record, dict) and not _record_is_direct_spawn_target(record)
            else record.get("project") if isinstance(record, dict) else None
        )
        if isinstance(local_path, str):
            require_execution_harness(path=local_path, timeout=timeout)
        elif isinstance(selected, str) and selected:
            require_execution_harness(project=selected, timeout=timeout)
    if prompt is None:
        prompt = worker_prompt(task_id, worker_id=worker_id, route=route)
    if resume_worktree:
        if reclaim or not worktree_id:
            raise ValueError("resume_worktree requires worktree_id and forbids reclaim")
        from . import bridge_reclaim

        return bridge_reclaim.resume_worktree_and_send(
            worktree_id, prompt, exe=exe, agent=agent,
            caller=f"agent-dispatch:{worker_id}", wait=wait,
            json_output=json_output, timeout=timeout, allow_takeover=False,
        )
    if (
        record not in (None, _AGENT_NOT_FOUND)
        and isinstance(record, dict)
        and not _record_is_direct_spawn_target(record)
    ):
        if model or reasoning_effort:
            raise BridgeUnavailable(
                "spawn_worker: model/reasoning_effort overrides are not supported "
                f"for worktree-backed charter profile {agent!r}"
            )
        return _spawn_worker_via_worktree(
            exe=exe,
            task_id=task_id,
            agent=agent,
            charter=charter,
            worker_id=worker_id,
            prompt=prompt,
            route=route,
            project=project,
            target_dir=target_dir,
            worktree_id=worktree_id,
            reclaim=reclaim,
            wait=wait,
            json_output=json_output,
            timeout=timeout,
        )
    if reclaim:
        if not worktree_id:
            raise ValueError("reclaim=True requires worktree_id")
        from . import bridge_reclaim

        return bridge_reclaim.resume_worktree_and_send(
            worktree_id, prompt, exe=exe, agent=agent,
            caller=f"agent-dispatch:{worker_id}", wait=wait,
            json_output=json_output, timeout=timeout,
        )
    cmd = [*exe]
    if json_output:
        cmd.append("--json")
    cmd += ["create", "--require-agent-hosting"]
    if target_dir:
        cmd += ["--target-dir", target_dir]
    if worktree_id:
        cmd += ["--worktree-id", worktree_id]
    cmd += [agent, prompt]
    if charter:
        cmd += ["--charter", charter]
    if model:
        cmd += ["--model", model]
    if reasoning_effort:
        cmd += ["--effort", reasoning_effort]
    cmd += ["--caller", f"agent-dispatch:{worker_id}"]
    if not wait:
        cmd.append("--no-wait")
    return subprocess.run(  # noqa: S603 -- fixed argv, exe resolved via shutil.which
        cmd, check=False, capture_output=True, text=True, timeout=timeout,
        **no_window_kwargs(),
    )


def spawn_or_resume_worker(
    task_id: str,
    *,
    agent: str = DEFAULT_WORKER_AGENT,
    charter: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    worker_id: str,
    prompt: str,
    prior_session_id: str | None = None,
    liveness_fn: Callable[[str], str] | None = None,
    project: str | None = None,
    target_dir: str | None = None,
    worktree_id: str | None = None,
    resume_worktree: bool = False,
    wait: bool = True,
    json_output: bool = False,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Resume a carried bridge session when safe, otherwise create one.

    Unknown liveness and a live session that rejects the prompt both fail
    closed. A confirmed-gone session is offered one resume attempt first because
    a stopped ACP session remains reusable; only a failed resume after a
    confirmed-gone verdict permits creating a replacement. For a retained
    allocation, ``resume_worktree`` instead recovers the conversation through
    the worktree owner; missing bridge handles never justify a fresh conversation.
    """
    if prior_session_id:
        verdict = liveness_fn(prior_session_id) if liveness_fn else "unknown"
        if verdict == "unknown":
            raise BridgeUnavailable(
                f"could not determine carried session liveness: {prior_session_id}"
            )
        if resume_worker(
            prior_session_id,
            prompt,
            wait=wait,
            timeout=timeout,
        ):
            return subprocess.CompletedProcess(
                args=[],
                returncode=0,
                stdout=json.dumps(
                    {"session_id": prior_session_id, "reused": True}
                ),
                stderr="",
            )
        if verdict != "gone":
            raise BridgeCarriedSessionBusy(
                f"carried session remains live and cannot accept work: "
                f"{prior_session_id}"
            )
    return spawn_worker(
        task_id,
        agent=agent,
        charter=charter,
        model=model,
        reasoning_effort=reasoning_effort,
        worker_id=worker_id,
        prompt=prompt,
        project=project,
        target_dir=target_dir,
        worktree_id=worktree_id,
        resume_worktree=resume_worktree,
        wait=wait,
        json_output=json_output,
        timeout=timeout,
    )


def stop_worker(session_id: str, *, timeout: float | None = 20.0) -> bool:
    """Stop a local body and reap its host when the peer supports that option.

    Independently installed older Agent Bridge builds do not know
    ``--reap-host``. Only argparse's exact unsupported-option response permits
    a compatibility retry with ordinary stop; every operational failure remains
    a hard failure.
    """
    exe = _agent_bridge_launch_prefix()
    if exe is None:
        return False
    completed = subprocess.run(  # noqa: S603 -- fixed argv + validated id
        [*exe, "stop", session_id, "--reap-host"],
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
        **no_window_kwargs(),
    )
    output = f"{completed.stderr or ''}\n{completed.stdout or ''}".lower()
    if (
        completed.returncode == 2
        and (
            "unrecognized arguments: --reap-host" in output
            or "unrecognized argument: --reap-host" in output
        )
    ):
        completed = subprocess.run(  # noqa: S603 -- fixed argv + validated id
            [*exe, "stop", session_id],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            **no_window_kwargs(),
        )
    return completed.returncode == 0


def end_worker(session_id: str, *, timeout: float | None = 20.0) -> bool:
    """End one local headless body only while it remains idle or stopped."""
    exe = _agent_bridge_launch_prefix()
    if exe is None:
        return False
    completed = subprocess.run(  # noqa: S603 -- fixed argv + validated id
        [*exe, "end", session_id, "--if-idle"],
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
        **no_window_kwargs(),
    )
    return completed.returncode == 0


def force_end_session(session_id: str, *, timeout: float | None = 20.0) -> bool:
    """Unconditionally end ANY local session (headless ACP or interactive
    CLI) via ``agent-bridge end <id> --force`` -- torn down even with active
    background work, unlike :func:`end_worker`'s idle-only ``--if-idle``.

    The execution primitive behind Phase 2's ``force-stop`` CLI verb: the
    operator's deliberate "stop it now" action, distinct from the durable
    :meth:`agent_dispatch.queue.TaskQueue.set_hold` pause (which does not
    itself terminate a live session). Returns ``False`` (never raises) on any
    failure -- no bridge on PATH, an unknown session id, a transport error --
    so the caller can still fence the task's own state transition even when
    the live session could not be confirmed torn down.
    """
    exe = _agent_bridge_launch_prefix()
    if exe is None:
        return False
    try:
        completed = subprocess.run(  # noqa: S603 -- fixed argv + validated id
            [*exe, "end", session_id, "--force"],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            **no_window_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        # The docstring promises this never raises -- an unlaunchable binary
        # or a stuck/timed-out process is exactly the "transport error"
        # case callers (force-stop's fenced suspend) already expect to
        # degrade to `False` (PR #2913 review).
        return False
    return completed.returncode == 0



def _is_dormant_resume_required(completed: subprocess.CompletedProcess[str]) -> bool:
    """Whether exit-69 ``send`` failed solely because the exact session is dormant."""
    diag = f"{completed.stderr or ''}\n{completed.stdout or ''}".casefold()
    return "resume_required" in diag or "explicitly resume" in diag


def _strict_resume_dormant_session(
    exe: list[str], session_id: str, *, timeout: float
) -> Literal["resumed", "ambiguous", "refused"]:
    """Wake an exact dormant ACP session in place without permitting replacement."""
    from .procutil import run_background_capture

    resumed = run_background_capture(
        [*exe, "--json", "resume", session_id, "--require-agent-hosting", "--strict"],
        timeout=timeout,
    )
    if resumed is None:
        return "ambiguous"
    if resumed.returncode != 0:
        return "refused"
    try:
        payload = json.loads(resumed.stdout or "")
    except ValueError:
        return "ambiguous"
    if isinstance(payload, dict) and payload.get("session_id") == session_id:
        return "resumed"
    return "refused"


def resume_worker(
    session_id: str,
    prompt: str,
    *,
    wait: bool = False,
    timeout: float | None = 30.0,
    startup_process: float = 300.0,
) -> bool:
    """Send once; observe startup with renewable silence and a fixed startup cap.

    ``timeout`` is the compatibility alias for communication silence (None uses
    the default). Readiness ends both startup clocks, not a subsequent turn.
    Unknown observation outcomes raise rather than authorize a replacement.
    """
    from agent_procutil.startup import StartupTimeouts
    from .bridge_continuation_cli import continuation_arguments

    policy = StartupTimeouts(
        communication=30.0 if timeout is None else timeout, process=startup_process,
    )
    exe = _agent_bridge_launch_prefix()
    if exe is None:
        return False
    argv = continuation_arguments(
        session_id, wait=wait, communication=policy.communication, process=policy.process,
    )
    from .launch_debug import begin

    trace = begin(
        exe, argv, prompt_input=prompt, input_reference=session_id,
        timeout=policy.communication, input_source="continuation_prompt",
        startup_policy=policy,
    )
    try:
        completed = run_startup(
            [*exe, *argv], input_text=prompt, policy=policy,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        if trace:
            trace.finish(error=exc)
        raise
    if trace:
        trace.finish(result=completed)
    if completed.returncode == 75:
        raise BridgeContinuationPending(
            f"Bridge continuation refused pre-admission (exit 75, session busy) for "
            f"{session_id}; existing session is live and replacement is not authorized"
        )
    if completed.returncode == 69 and _is_dormant_resume_required(completed):
        resume_timeout = min(policy.process, 180.0)
        wake = _strict_resume_dormant_session(exe, session_id, timeout=resume_timeout)
        if wake in {"resumed", "ambiguous"}:
            retry_trace = begin(
                exe, argv, prompt_input=prompt, input_reference=session_id,
                timeout=policy.communication, input_source="continuation_prompt",
                startup_policy=policy,
            )
            try:
                completed = run_startup(
                    [*exe, *argv], input_text=prompt, policy=policy,
                )
            except (subprocess.SubprocessError, OSError) as exc:
                if retry_trace:
                    retry_trace.finish(error=exc)
                raise
            if retry_trace:
                retry_trace.finish(result=completed)
            if completed.returncode == 0:
                return True
            if completed.returncode in {69, 75}:
                raise BridgeContinuationPending(
                    f"Bridge continuation refused pre-admission (exit {completed.returncode}) "
                    f"after waking dormant session {session_id}; existing session may be live "
                    "and replacement is not authorized"
                )
            raise BridgeUnavailable(
                f"Bridge continuation exited {completed.returncode} after waking dormant "
                f"session {session_id}; admission outcome is unproven and replacement is not authorized"
            )
    if completed.returncode == 2:
        raise BridgeUnavailable(
            "Bridge continuation CLI refused its arguments; existing session "
            "absence is unproven; replacement is not authorized"
        )
    if completed.returncode == 69:
        raise BridgeUnavailable(
            "Bridge continuation refused availability or protocol support; "
            "existing session absence is unproven; replacement is not authorized"
        )
    return completed.returncode == 0


def resume_session(
    session_id: str,
    prompt: str,
    *,
    host: str | None = None,
    wait: bool = False,
    timeout: float | None = 20.0,
) -> bool:
    """Resume a stopped ACP session by exact session id, local or fleet-hosted.

    ``host`` is the pool host a fleet body's session lives on (parsed from a
    ``fleet-body:<host>:<session>`` reservation handle -- see
    :mod:`agent_dispatch.spawn_factories`); omit it for a local body, which
    delegates straight to :func:`resume_worker`. A fleet resume mirrors that
    same startup-bound ``agent-bridge send`` continuation form over SSH -- the same mesh
    :func:`redrive_embodied_worker` uses -- rather than adding a second bridge
    transport. Used by :mod:`agent_dispatch.reattach` to deliver the resume
    prompt once a reattached task is claimed/started/bound, regardless of
    which host the recovered session actually lives on.
    """
    if host is None:
        try:
            return resume_worker(session_id, prompt, wait=wait, timeout=timeout)
        except StartupOutcomeUnknown:
            raise
        except (subprocess.SubprocessError, OSError):
            return False
    normalized_host = bridge_remote.normalize_host(host)
    ssh = shutil.which("ssh")
    if ssh is None:
        return False
    # marketplace-isolation: allow remote-management
    bin_name = "agent-bridge"
    from .bridge_continuation_cli import continuation_arguments

    cmd = [bin_name, *continuation_arguments(
        session_id, wait=wait, communication=30.0 if timeout is None else timeout,
    )]
    remote_cmd = " ".join(shlex.quote(arg) for arg in cmd)
    try:
        proc = run_ssh_command(
            [ssh, "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", normalized_host, remote_cmd],
            input=prompt,
            timeout=timeout,
        )
    except (subprocess.SubprocessError, OSError):
        return False
    return proc.returncode == 0


def send_nudge(
    worktree: str,
    message: str,
    *,
    sender: str = "agent-dispatch-supervisor",
    idempotency_key: str | None = None,
    timeout: float | None = 20.0,
    machine: str | None = None,
    expected_session_id: str | None = None,
) -> bool:
    """Send a non-blocking **nudge** to a live embodied session via agent-bridge.

    Shells ``agent-bridge send --no-wait --kind notify --sender <sender>
    <worktree> <message>`` -- the ``worktree`` handle resolves to whichever
    session is live now (and routes cross-machine through the bridge mesh). The
    nudge is *notify*-kind: an out-of-band prod, never treated as new work.
    Best-effort: returns ``True`` on a clean send, ``False`` if the bridge CLI is
    absent or the send fails -- a failed nudge is never fatal (a genuinely-gone
    worker is handled by liveness recovery, not the nudge).

    Supplying ``machine`` requires ``expected_session_id`` and uses the existing
    host-bound command transport and negotiated exact-notify operation.
    That raw fence refuses a changed live target, including a routing alias;
    notification never requests a new native or queues a work-bearing prompt.
    """
    if expected_session_id is not None or machine is not None:
        from .bridge_command_delivery import send_command

        if not isinstance(expected_session_id, str) or not expected_session_id.strip():
            raise ValueError("host-bound nudge requires an exact retained session")
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise ValueError("host-bound nudge requires an original notification key")
        return send_command(
            [
                "--json", "send", "--no-wait", "--live-exact-notify", "--kind", "notify", "--sender", sender,
                "--expected-session-id", expected_session_id,
                "--idempotency-key", idempotency_key,
                expected_session_id, "--prompt-file", "-",
            ],
            message, machine=machine, launch_prefix=_agent_bridge_launch_prefix,
            run_ssh=run_ssh_command, timeout=timeout,
        )
    exe = _agent_bridge_launch_prefix()
    if exe is None:
        return False
    cmd = [
        *exe, "send", "--no-wait", "--kind", "notify", "--sender", sender,
        *(
            ["--idempotency-key", idempotency_key]
            if idempotency_key
            else []
        ),
        worktree, message,
    ]
    try:
        proc = subprocess.run(  # noqa: S603 -- fixed argv, exe via shutil.which
            cmd, check=False, capture_output=True, text=True, timeout=timeout,
            **no_window_kwargs(),
        )
    except (subprocess.SubprocessError, OSError):
        return False
    return proc.returncode == 0


def redrive_embodied_worker(
    worktree: str,
    prompt: str,
    *,
    machine: str | None = None,
    expected_session_id: str | None = None,
    sender: str = "agent-dispatch-supervisor",
    idempotency_key: str | None = None,
    timeout: float | None = 20.0,
) -> bool:
    """Deliver a work-bearing prompt to an already-live embodied worker.

    Used by the supervisor after a restart/cutover when the spawn reservation says
    an embody worker exists, the live-session registry confirms a worker is still
    there, but the task remains queued/unclaimed because the startup seed was
    lost or never resumed. The prompt is delivered by worktree handle, guarded by
    the resolved live session id when available, and queued if the worker is busy.
    """
    from .bridge_command_delivery import send_command

    bridge_argv = [
        "send",
        "--no-wait",
        "--queue",
        "--kind",
        "prompt",
        "--sender",
        sender,
        *(
            ["--idempotency-key", idempotency_key]
            if idempotency_key
            else []
        ),
        *(
            ["--expected-session-id", expected_session_id]
            if expected_session_id
            else []
        ),
        worktree,
        "--prompt-file",
        "-",
    ]
    return send_command(
        bridge_argv, prompt, machine=machine,
        launch_prefix=_agent_bridge_launch_prefix, run_ssh=run_ssh_command, timeout=timeout,
    )


def resume_steered_owner(
    owner: str,
    task_id: str,
    message: str | None = None,
    *,
    owner_session_id: str | None = None,
    idempotency_key: str | None = None,
    timeout: float | None = 20.0,
) -> bool:
    """Resume a task owner immediately after an operator submits steering.

    Unlike :func:`send_nudge`, this is a work-bearing ``prompt`` delivery. The
    bridge queues it when the owner is busy so the current turn is preserved and
    the steering prompt runs next. The canonical ``machine/worktree`` owner is
    split at this boundary: the bare worktree is the bridge address, and a
    remote machine is reached over SSH. Delivery is best-effort: the steer
    itself is already durable in agent-dispatch, so an unavailable bridge or
    failed send returns ``False`` without consuming or losing the operator's
    answer.
    """
    if not owner_session_id:
        return False
    from .bridge_command_delivery import send_command, steering_prompt

    machine, separator, worktree = owner.partition("/")
    prompt = steering_prompt(task_id, message)
    if not separator or not machine or not worktree:
        return resume_worker(owner_session_id, prompt, timeout=timeout)
    bridge_argv = [
        "send",
        "--no-wait",
        "--queue",
        "--kind",
        "prompt",
        "--sender",
        "agent-dispatch-steer",
        *(
            ["--idempotency-key", idempotency_key]
            if idempotency_key
            else []
        ),
        "--expected-session-id",
        owner_session_id,
        worktree,
        "--prompt-file",
        "-",
    ]
    return send_command(
        bridge_argv, prompt, machine=machine,
        launch_prefix=_agent_bridge_launch_prefix, run_ssh=run_ssh_command, timeout=timeout,
    )
