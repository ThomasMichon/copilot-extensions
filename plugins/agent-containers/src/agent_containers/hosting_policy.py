"""Guest-side repository admission, independent of host discovery caches."""

from __future__ import annotations

import json
import shlex
import subprocess
from types import SimpleNamespace
from typing import TYPE_CHECKING, Protocol

from agent_procutil import no_window_flags
from repository_policy import AgentHostingError, validate_hosting_result

if TYPE_CHECKING:
    from .resolver import LiveExecTarget
    from .session_host_context import TrustedContext

_OWNER_POLICY_JSON = (
    "import json,sys\n"
    "from pathlib import PurePosixPath,PureWindowsPath\n"
    "validpath=lambda v:isinstance(v,str) and bool(v.strip()) "
    "and not any(ord(c)<32 or ord(c)==127 for c in v) "
    "and (PurePosixPath(v).is_absolute() or PureWindowsPath(v).is_absolute())\n"
    "p=json.load(sys.stdin)\n"
    "if not (isinstance(p,dict) and type(p.get('version')) is int and p['version']==1 "
    "and p.get('allowed') is True and validpath(p.get('repository')) "
    "and 'expose_agent' in p and (p['expose_agent'] is None or p['expose_agent'] is True) "
    "and isinstance(p.get('sources'),list) and all(validpath(v) for v in p['sources']) "
    "and p.get('denied_by')==[] and 'error' not in p and 'code' not in p):\n"
    " raise SystemExit('Required repository hosting receiver returned invalid policy')\n"
    "print(json.dumps(p))\n"
)

class ExecutionCheckout(Protocol):
    @property
    def container_id(self) -> str: ...
    @property
    def user(self) -> str: ...
    @property
    def workspace_folder(self) -> str: ...


def guest_check_command(workspace: str, *, operation: str = "launch") -> str:
    """Use the venue's own attributed worktrees command and actual checkout."""
    if not isinstance(workspace, str) or not workspace.startswith("/") or "\0" in workspace:
        raise RuntimeError("Repository hosting admission requires an absolute guest checkout")
    return (
        f"cd -- {shlex.quote(workspace)} && "
        "WORKTREES=$(command -v agent-worktrees) && test -f \"$WORKTREES\" && "
        '(POLICY_RESULT=$("$WORKTREES" agent-policy check --path "$PWD" '
        f"--operation {shlex.quote(operation)} --json) || "
        "{ POLICY_STATUS=$?; printf '%s\\n' \"$POLICY_RESULT\" >&2; exit \"$POLICY_STATUS\"; }; "
        f"printf '%s\\n' \"$POLICY_RESULT\" | python3 -c {shlex.quote(_OWNER_POLICY_JSON)})"
    )


def exec_launch(
    command: str, workspace: str, *, portable: bool, subdir: str | None = None,
) -> str:
    """The guest-guarded launch, or after a portable admission its workspace change only."""
    from .exec_subdir import resolve_exec_target_cwd, subdir_containment_check

    effective = resolve_exec_target_cwd(workspace, subdir) if subdir else workspace
    if not portable:
        return guarded_launch(command, effective, containment_root=workspace if subdir else None)
    if not isinstance(workspace, str) or not workspace.startswith("/") or "\0" in workspace:
        raise RuntimeError("Repository hosting admission requires an absolute guest checkout")
    # A function, like guarded_launch, so a failed cd stops even a compound command.
    containment = f"  {subdir_containment_check(workspace, effective)} || return $?\n" if subdir else ""
    return (
        "repository_policy_launch() {\n"
        f"{containment}"
        f"  cd -- {shlex.quote(effective)} || return $?\n"
        f'  {command} "$@"\n'
        "}\nrepository_policy_launch"
    )


def require_exec_hosting(target: LiveExecTarget) -> bool:
    """Admit an ``exec`` launch; true when the portable receiver admitted it.

    agent-bridge offers its receiving context only to driver-exec members,
    which have no Session Host to run the portable receiver; every other
    member keeps the guest agent-worktrees check.
    """
    import os

    from .config import RESTRICTED_PROFILE
    from .exec_subdir import resolve_exec_subdir, resolve_exec_target_cwd
    from .resolver import AGENT_CONTAINERS_EXEC_POLICY_CONTEXT_ENV

    exec_subdir = resolve_exec_subdir()
    effective_target: ExecutionCheckout = target
    containment_root: str | None = None
    if exec_subdir:
        effective_dir = resolve_exec_target_cwd(target.workspace_folder, exec_subdir)
        containment_root = target.workspace_folder
        effective_target = SimpleNamespace(
            container_id=target.container_id,
            user=target.user,
            workspace_folder=effective_dir,
        )

    from ._preflight_progress import PreflightTimer

    timer = PreflightTimer(getattr(target, "name", None) or target.container_id, "exec-hosting")
    context = os.environ.get(AGENT_CONTAINERS_EXEC_POLICY_CONTEXT_ENV)
    try:
        with timer.stage("hosting_policy"):
            if context and getattr(target.fleet, "driver", None) and target.actual_profile != RESTRICTED_PROFILE:
                require_portable_hosting(
                    effective_target,
                    context,
                    containment_root=containment_root,
                    allow_shell_snapshot=True,
                )
                portable = True
            else:
                require_container_hosting(effective_target, containment_root=containment_root)
                portable = False
    except BaseException:
        timer.log_summary(result="error")
        raise
    timer.log_summary(result="ok")
    return portable


def guarded_launch(
    command: str, workspace: str, *, containment_root: str | None = None,
) -> str:
    from .exec_subdir import subdir_containment_check

    containment = (
        f"  {subdir_containment_check(containment_root, workspace)} || return $?\n"
        if containment_root and containment_root != workspace
        else ""
    )
    return (
        "repository_policy_launch() {\n"
        f"{containment}"
        f"  {guest_check_command(workspace)} >&2 || return $?\n"
        f'  {command} "$@"\n'
        "}\nrepository_policy_launch"
    )


def require_container_hosting(
    target: ExecutionCheckout, *, worktree_id: str | None = None,
    live_attachment: bool = False,
    containment_root: str | None = None,
) -> None:
    """Refuse before credentials, native launch or first-seed effects."""
    from .config import _installation_owner
    from .exec_subdir import subdir_containment_check

    _installation_owner()
    if live_attachment:
        _run(target, (
            "WORKTREES=$(command -v agent-worktrees) && test -f \"$WORKTREES\" && "
            '"$WORKTREES" agent-policy check --help >/dev/null'
        ))
        return
    workspace = target.workspace_folder
    command = guest_check_command(workspace)
    if containment_root and containment_root != workspace:
        command = f"{subdir_containment_check(containment_root, workspace)} && {command}"
    if worktree_id:
        from plugin_resolve.reflection import parse_execution_checkout

        resolved = _run(target, (
            f"cd -- {shlex.quote(workspace)} && "
            "WORKTREES=$(command -v agent-worktrees) && test -f \"$WORKTREES\" && "
            '"$WORKTREES" resolve --json --dry-run --no-fast-forward --defer-projections '
            f"--worktree-id {shlex.quote(worktree_id)}"
        ))
        command = guest_check_command(parse_execution_checkout(resolved.stdout))
    result = _run(target, command)
    try:
        policy = json.loads(result.stdout)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("Guest repository hosting receiver returned invalid policy JSON") from exc
    try:
        validate_hosting_result(policy)
    except AgentHostingError as exc:
        raise RuntimeError(f"Guest repository hosting receiver returned invalid policy: {exc}") from exc


def require_container_checkout(container_id: str, user: str, workspace: str) -> None:
    require_container_hosting(SimpleNamespace(
        container_id=container_id, user=user, workspace_folder=workspace,
    ))


def require_portable_hosting(
    target: ExecutionCheckout,
    policy_context: str,
    *,
    containment_root: str | None = None,
    allow_shell_snapshot: bool = False,
) -> None:
    """Run the Bridge-bound portable receiver; the guest needs no agent-worktrees."""
    from repository_policy.receiving import (
        build_receiving_policy_check,
        resolve_receiving_policy_output,
    )

    from .config import _installation_owner
    from .exec_subdir import subdir_containment_check

    _installation_owner()
    command, payload = build_receiving_policy_check(
        target.workspace_folder,
        policy_context,
        text_transport=True,
        allow_shell_snapshot=allow_shell_snapshot,
    )
    if containment_root and containment_root != target.workspace_folder:
        command = f"{subdir_containment_check(containment_root, target.workspace_folder)} && {command}"
    result = _run(target, command, input_text=payload.decode("ascii"))
    try:
        if allow_shell_snapshot:
            validate_hosting_result(
                resolve_receiving_policy_output(result.stdout, policy_context, operation="launch")
            )
        else:
            validate_hosting_result(json.loads(result.stdout))
    except (AgentHostingError, TypeError, ValueError) as exc:
        raise RuntimeError(f"Portable receiving policy returned invalid admission: {exc}") from exc


def session_host_launch_inputs(
    context: TrustedContext, expected_instance: str | None,
    *, policy_context: str | None = None,
) -> tuple[str, str, int, str]:
    """Admit the selected checkout and preference launcher before projection."""
    if policy_context is None:
        require_container_checkout(
            getattr(context, "target", context.instance_id), context.user, context.workspace,
        )
    else:
        require_portable_hosting(SimpleNamespace(
            container_id=getattr(context, "target", context.instance_id),
            user=context.user, workspace_folder=context.workspace,
        ), policy_context)
    command = context.config.acp_command_for(context.fleet)
    launcher = "{{target_preference_launcher}}"
    count = command.count(launcher)
    if count > 1:
        raise ValueError("target preference template requires exactly one launcher token")
    if count and (not expected_instance or context.instance_id != expected_instance):
        raise ValueError("target preference launcher requires its selected execution instance")
    return command, launcher, count, context.instance_id


def _run(
    target: ExecutionCheckout, command: str, *, input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    if TYPE_CHECKING:
        from .routed_exec import run_routed
    else:
        # The routed seam is resolved (and patched) through runtime_drivers.
        from .runtime_drivers import run_routed

    argv = [
        "docker", "exec", *(["-i"] if input_text is not None else []),
        "-u", target.user, target.container_id, "bash", "-lc", command,
    ]
    try:
        result = (
            run_routed(argv, timeout=90) if input_text is None
            else run_routed(argv, timeout=90, input_text=input_text)
        ) or (
            subprocess.run(
                argv, capture_output=True, text=True, timeout=90, check=False,
                creationflags=no_window_flags(),
            ) if input_text is None else subprocess.run(
                argv, capture_output=True, text=True, timeout=90, check=False,
                creationflags=no_window_flags(), input=input_text,
            )
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Required guest repository hosting check is unavailable: {exc}") from exc
    if result.returncode:
        from repository_policy.receiving import summarize_receiving_policy_error

        raise RuntimeError(
            "Guest repository hosting refused or receiver unsupported: "
            + summarize_receiving_policy_error(
                result.stdout or "", result.stderr or "", result.returncode,
            )
        )
    return result
