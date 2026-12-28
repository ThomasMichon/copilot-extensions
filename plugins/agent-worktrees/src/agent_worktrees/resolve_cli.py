"""Command-dispatch wrapper for the ``resolve`` launch planner."""

from __future__ import annotations

import argparse
import dataclasses
import os
import platform
import sys
import threading
from typing import TYPE_CHECKING, Any, cast

from machine_transport import resolve_machine_selection

from . import activity, agent_policy, local_cache_refresh, output, profile_assignment, restore_launch, sessions, tracking, tracking_write, worktree_identity
from . import checkout_hydration_auto, codename_tracking, config as cfg
from . import machine_identity as machine_identity
from .launch_trace import append_launch_event
from .execution_spaces import ExecutionSpaceError, registry_for_config
from .resume_seed import (
    RETAINED_HANDOFF_WARNING, cold_start_error, plain_live_open,
    preserve_unconfirmed_seed, preserved_seed_selection_error, seed_for_attempt,
)
from .launch_seed_exec import deferred_command, native_resume_correlation
from .worktree_creation import LaunchSeedStagingFailure
from .launch_progress import preview_mode, step
from .resolve_picker_cli import ResolvePickerContext, run_legacy_picker
from .resolve_machine_cli import remote_selector_args as _remote_selector_args
from .resolve_target import target_is_local as _target_is_local
from .resolve_target import retained_target

if TYPE_CHECKING:
    from .launch_preflight import LaunchPreflight
    from .launch_seed_state import LaunchSeed
    from .monitor_roots import PickerHeartbeat

def _core() -> Any:
    from . import __main__ as core

    return core


def _apply_assignment_env(*args: Any, **kwargs: Any) -> dict[str, str]:
    return cast(dict[str, str], _core()._apply_assignment_env(*args, **kwargs))


def _build_env(*args: Any, **kwargs: Any) -> dict[str, str]:
    return cast(dict[str, str], _core()._build_env(*args, **kwargs))


def _build_launch_cmd(*args: Any, **kwargs: Any) -> list[str]:
    return cast(list[str], _core()._build_launch_cmd(*args, **kwargs))


def _create_worktree_core(*args: Any, **kwargs: Any) -> dict[str, object]:
    return cast(dict[str, object], _core()._create_worktree_core(*args, **kwargs))


def _emit_parent_context_hint(*args: Any, **kwargs: Any) -> None:
    return cast(None, _core()._emit_parent_context_hint(*args, **kwargs))


def _emit_plan(*args: Any, **kwargs: Any) -> None:
    return cast(None, _core()._emit_plan(*args, **kwargs))


def _emit_remote_plan_for_env(*args: Any, **kwargs: Any) -> int | None:
    return cast(int | None, _core()._emit_remote_plan_for_env(*args, **kwargs))


def _heal_stale_anchor_if_self_missing(*args: Any, **kwargs: Any) -> cfg.Config:
    return cast(cfg.Config, _core()._heal_stale_anchor_if_self_missing(*args, **kwargs))


def _launch_profile_selection(*args: Any, **kwargs: Any) -> profile_assignment.LaunchProfileSelection:
    return cast(profile_assignment.LaunchProfileSelection, _core()._launch_profile_selection(*args, **kwargs))


def _new_picker_blocked_by_ssh(*args: Any, **kwargs: Any) -> bool:
    return cast(bool, _core()._new_picker_blocked_by_ssh(*args, **kwargs))


def _perform_remux(*args: Any, **kwargs: Any) -> dict[str, object]:
    return cast(dict[str, object], _core()._perform_remux(*args, **kwargs))


def _preflight_launch(*args: Any, **kwargs: Any) -> LaunchPreflight:
    return cast("LaunchPreflight", _core()._preflight_launch(*args, **kwargs))


def _reflect_assignment(*args: Any, **kwargs: Any) -> None:
    return cast(None, _core()._reflect_assignment(*args, **kwargs))


def _relocate_active_project_for_worktree(*args: Any, **kwargs: Any) -> bool:
    return cast(bool, _core()._relocate_active_project_for_worktree(*args, **kwargs))


def _repo_session_env(*args: Any, **kwargs: Any) -> dict[str, str]:
    return cast(dict[str, str], _core()._repo_session_env(*args, **kwargs))


def _resolve_base_repo(*args: Any, **kwargs: Any) -> int:
    return cast(int, _core()._resolve_base_repo(*args, **kwargs))


def _resolve_codename_anywhere(*args: Any, **kwargs: Any) -> tuple[str | None, str | None]:
    return cast(tuple[str | None, str | None], _core()._resolve_codename_anywhere(*args, **kwargs))


def _resolve_new(*args: Any, **kwargs: Any) -> int:
    return cast(int, _core()._resolve_new(*args, **kwargs))


def _run_new_picker(*args: Any, **kwargs: Any) -> int:
    return cast(int, _core()._run_new_picker(*args, **kwargs))


def _resolve_profile(*args: Any, **kwargs: Any) -> cfg.CopilotProfile | None:
    return cast(cfg.CopilotProfile | None, _core()._resolve_profile(*args, **kwargs))


def _resolve_resume(*args: Any, **kwargs: Any) -> int:
    return cast(int, _core()._resolve_resume(*args, **kwargs))


def _restore_before_resume(*args: Any, **kwargs: Any) -> bool:
    return cast(bool, _core()._restore_before_resume(*args, **kwargs))


def _try_machine_handoff(*args: Any, **kwargs: Any) -> int | None:
    return cast(int | None, _core()._try_machine_handoff(*args, **kwargs))


def _validate_profile_assignment_config(*args: Any, **kwargs: Any) -> None:
    return cast(None, _core()._validate_profile_assignment_config(*args, **kwargs))


def _start_picker_monitor_root(*args: Any, **kwargs: Any) -> PickerHeartbeat | None:
    return cast("PickerHeartbeat | None", _core()._start_picker_monitor_root(*args, **kwargs))


def _worktree_to_dict(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return cast(dict[str, Any], _core()._worktree_to_dict(*args, **kwargs))


@dataclasses.dataclass(slots=True)
class ResolveCommandState:
    """Explicit shared state for ``cmd_resolve``'s sub-flows."""

    args: argparse.Namespace
    use_json: bool
    use_base: bool
    use_new: bool
    requested_machine: str | None
    worktree_id: str | None
    config: cfg.Config | None = None

    @classmethod
    def from_args(cls, args: argparse.Namespace) -> "ResolveCommandState":
        state = cls(
            args=args,
            use_json=getattr(args, "json", False),
            use_base=getattr(args, "base", False),
            use_new=getattr(args, "new_worktree", False) or getattr(args, "auto", False),
            requested_machine=getattr(args, "machine", None),
            worktree_id=getattr(args, "worktree_id", None),
        )
        state._resolve_codename_selector()
        state._normalize_modes()
        return state

    @property
    def ordinary_picker(self) -> bool:
        return not any(
            (
                self.use_json,
                self.use_base,
                self.use_new,
                self.requested_machine,
                self.worktree_id,
            )
        )

    def load_config(self) -> cfg.Config:
        if self.config is None:
            self.config = cfg.load_config()
        return self.config

    def _resolve_codename_selector(self) -> None:
        codename_arg = getattr(self.args, "codename", None)
        if codename_arg and not self.worktree_id:
            resolved_id, error_message = _resolve_codename_anywhere(codename_arg)
            if resolved_id is None:
                if self.use_json:
                    raise _ResolveEarlyExit(output._json_error(cast(str, error_message)))
                output.err(cast(str, error_message))
                raise _ResolveEarlyExit(1)
            self.args.worktree_id = resolved_id
            self.worktree_id = resolved_id

    def _normalize_modes(self) -> None:
        if self.use_json:
            self.args.no_mux = True
            selectors = sum(bool(value) for value in (self.worktree_id, self.use_new, self.use_base))
            if selectors != 1:
                raise _ResolveEarlyExit(
                    output._json_error("--json requires exactly one of --worktree-id, --new, or --base")
                )
            if (
                getattr(self.args, "restore", False)
                and not self.requested_machine
                and platform.system() != "Windows"
            ):
                raise _ResolveEarlyExit(
                    output._json_error(
                        "--restore with --json is unsupported on Linux/WSL because a "
                        "successful reptyr adoption must attach the existing mux; run "
                        "`remux` interactively instead"
                    )
                )

        if self.use_base:
            self.args.no_mux = True
            self.args.no_resume = True


class _ResolveEarlyExit(RuntimeError):
    def __init__(self, exit_code: int) -> None:
        super().__init__(str(exit_code))
        self.exit_code = exit_code


def _select_target(state: ResolveCommandState, config: cfg.Config) -> tuple[cfg.Config, bool]:
    environment = getattr(state.args, "environment", None)
    retained = retained_target(config, state.worktree_id, state.requested_machine, environment)
    if retained is not None:
        config, worktree_id = retained
        cfg.set_active_project(config.repo_name)
        state.config, state.worktree_id = config, worktree_id
        state.args.worktree_id = worktree_id
        return config, True
    return config, _target_is_local(config, state.requested_machine, environment)


def add_parsers(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Register the ``resolve`` subcommand."""
    parser = sub.add_parser("resolve", help="Resolve launch plan as JSON (for shell wrappers)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--recovery", action="store_true")
    parser.add_argument(
        "--defer-projections", action="store_true", help=argparse.SUPPRESS,
        default=os.environ.get("AGENT_WORKTREES_DEFER_PROJECTIONS") == "1",
    )
    parser.add_argument(
        "--no-resume", action="store_true", help="Don't auto-resume the last Copilot session"
    )
    parser.add_argument("--native-resume-session", default=None, help="Require owner-fenced execution of this exact dormant native head")
    parser.add_argument(
        "--bare-resume",
        action="store_true",
        help="Two-step restore: create the worktree's mux, but launch "
        "Copilot in the HOME dir with no --resume (dodges a CLI "
        "bug that fails to start Copilot inside a repo/worktree "
        "cwd). Finish with a manual '/resume <id>' inside.",
    )
    parser.add_argument(
        "--restore",
        action="store_true",
        help="Before resuming, restore a Stop-unreachable bound "
        "Copilot through the platform remux path",
    )
    parser.add_argument(
        "--no-mux", action="store_true", help="Bypass tmux/psmux multiplexer (launch directly)"
    )
    parser.add_argument(
        "--no-fast-forward",
        action="store_true",
        help="Don't auto-fast-forward a stale clean worktree on resume",
    )
    parser.add_argument(
        "--json", action="store_true",
        help="Non-interactive JSON mode (requires --worktree-id or --codename)",
    )
    parser.add_argument(
        "--worktree-id", default=None,
        help="Worktree ID to resolve (required with --json, unless --codename is given)",
    )
    parser.add_argument(
        "--codename", default=None,
        help="Codename to resolve (alternative to --worktree-id)",
    )
    parser.add_argument(
        "--base", action="store_true", help="Resolve for the anchor repo (no picker, no worktree)"
    )
    parser.add_argument("--auto", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--first-launch", action="store_true",
                        help="Retain initial provisioning for an already-created local worktree")
    parser.add_argument(
        "--new",
        action="store_true",
        dest="new_worktree",
        help="Create a worktree AND launch an interactive (muxed) "
        "session in it -- for humans and TTY handoffs (refused "
        "without a TTY). Agents/daemons should use "
        "'agent-worktrees create --json' instead (no launch, no mux).",
    )
    parser.add_argument(
        "--bridge",
        action="store_true",
        help="Mark an agent-bridge ACP launch (with --new: mark the worktree "
        "as kind=bridge, hidden from the Picker by default and exempt from "
        "routine cleanup; with --worktree-id: declare ACP launch intent)",
    )
    parser.add_argument("--profile", help="Copilot backend profile name (skips Tab toggle)")
    parser.add_argument(
        "--defer-new-seed", action="store_true", default=None,
        help="Keep creation prompts queued until the returned command executes",
    )
    parser.add_argument("--stage-launch-seed", action="store_true", help="Require typed launch-seed staging")
    # The fence is unconditional; this capability flag excludes older engines before mutation.
    parser.add_argument(
        "--require-native-seed", action="store_true",
        help="Require atomically fenced native launch-seed staging",
    )
    parser.add_argument("--seed-id", default=None, help="Execute this already-staged launch intent")
    parser.add_argument("--preserve-seed-id", default=None, help="Open without delivering this retained intent")
    parser.add_argument("--launch-attempt-id", default=None, help="Correlate a confirmed Manager launch attempt")
    parser.add_argument(
        "--require-launch-attempt", action="store_true",
        help="Require durable prompt-free resolution receipts before launch effects",
    )
    parser.add_argument("--launch-request-b64", default=None, help="Accept a structured target-local launch request")
    parser.add_argument("--launch-request-status", default=None, help="Inspect an admitted target-local launch request")
    parser.add_argument("--machine", default=None, help="Target machine name (bypasses machine picker)")
    parser.add_argument("--require-foreground-completion", action="store_true",
                        help="Target-local completion capability; excludes older launch commands")
    parser.add_argument(
        "--require-terminal-handoff", action="store_true",
        help="With --json --machine: package target-local execution without remote precreation",
    )
    parser.add_argument(
        "--environment",
        default=None,
        help="With --machine: target environment label (Win/WSL/Linux)",
    )
    parser.add_argument(
        "--target-no-mux",
        action="store_true",
        help="With --json --machine: request a direct remote launch",
    )
    parser.add_argument(
        "--parent-session",
        default=None,
        dest="parent_session",
        help="With --new: session id that originated this worktree's "
        "work, recorded so a later resume restores context (#1029). "
        "Defaults to $COPILOT_AGENT_SESSION_ID.",
    )
    parser.add_argument(
        "--caller-worktree",
        default=None,
        dest="caller_worktree",
        help="With --new: the caller worktree id that requested this "
        "(bridge) worktree, recorded so the Picker can jump back "
        "to it (#2178).",
    )
    parser.add_argument(
        "--owner-ref",
        default=None,
        dest="owner_ref",
        help="With --new: qualified ref "
        "(machine/project/worktree_id[#session]) of the worktree "
        "that owns this one as an outbound resource -- stamps the "
        "new worktree's owner_ref so its finalize settles the "
        "owner's claim (resource-obligation-settlement). For a "
        "bridge spawn, the dispatching (caller) worktree's ref.",
    )
    parser.add_argument(
        "--seed",
        default=None,
        help="With --new or --worktree-id (not --bare-resume): local or "
        "non-preview --json --machine prompt admission, delivered as the session's "
        "first (--new) or next (--worktree-id resume) interactive turn "
        "once Copilot is actually ready. With --worktree-id, carried "
        "durably as a `--interactive` argument on the resume launch's own "
        "Copilot command line -- works identically whether the launch is "
        "muxed or --no-mux, since it never depends on a mux pane to type "
        "into. With --new, this command does not launch Copilot itself, "
        "so the seed is only ever persisted on the record (never embedded "
        "in a returned launch plan): delivered and cleared by "
        "`agent-worktrees embody`/`copilot` on a later first attach, or by "
        "a subsequent `resolve --worktree-id` resume re-resolve picking up "
        "the same persisted value.",
    )
    parser.add_argument("copilot_args", nargs="*", default=[])


def cmd_resolve(args: argparse.Namespace) -> int:
    """Resolve a launch plan and emit it as JSON."""
    from configuration_layers import ConfigurationError

    try:
        with tracking_write.foreground_completion(), preview_mode(getattr(args, "dry_run", False)):
            if getattr(args, "require_launch_attempt", False):
                from . import launch_attempt

                return launch_attempt.required(args, lambda: _cmd_resolve(args))
            return _cmd_resolve(args)
    except ConfigurationError as exc:
        return cast(int, _core()._launch_preflight_error(
            _core().LaunchPreflight(policy_error=str(exc)),
            json_output=getattr(args, "json", False),
        ))


def _cmd_resolve(args: argparse.Namespace) -> int:
    if getattr(args, "require_foreground_completion", False) and getattr(args, "machine", None):
        return output._json_error("Foreground completion capability is target-local; use terminal handoff for a remote selection", exit_code=2)
    if getattr(args, "require_terminal_handoff", False) and (
        not getattr(args, "json", False) or not getattr(args, "machine", None)
        or getattr(args, "dry_run", False)
    ):
        return output._json_error("Terminal handoff requires non-preview --json --machine", exit_code=2)
    if getattr(args, "first_launch", False) and (
        not getattr(args, "worktree_id", None)
        or any(getattr(args, name, None) for name in (
            "new_worktree", "base", "bare_resume", "restore", "machine", "native_resume_session",
        ))
    ):
        return output._json_error("First launch requires an existing local --worktree-id", exit_code=2)
    attempt_id = getattr(args, "launch_attempt_id", None)
    if attempt_id is not None and not getattr(args, "require_launch_attempt", False):
        from .launch_request import _protocol_fields

        try:
            _protocol_fields({"version": 2, "attempt_id": attempt_id, "native_seed_required": True})
            if not (
                getattr(args, "json", False) and getattr(args, "machine", None)
                and getattr(args, "seed", None) and getattr(args, "require_native_seed", False)
                and not getattr(args, "dry_run", False)
            ):
                raise ValueError("Launch attempt correlation requires negotiated remote JSON prompt admission")
        except ValueError as exc:
            return output._json_error(str(exc), exit_code=2)
    native_resume = getattr(args, "native_resume_session", None)
    if native_resume is not None and (
        not native_resume or not getattr(args, "worktree_id", None)
        or not getattr(args, "no_resume", False)
        or any(getattr(args, name, None) for name in (
            "new_worktree", "base", "bare_resume", "restore", "seed", "seed_id",
            "launch_request_b64", "launch_request_status",
        ))
    ):
        return output._json_error("Native resume requires an existing unseeded --worktree-id and --no-resume", exit_code=3)
    if error := preserved_seed_selection_error(args):
        return output._json_error(error, exit_code=3)
    if (
        getattr(args, "launch_request_b64", None) is not None
        or getattr(args, "launch_request_status", None) is not None
    ):
        return checkout_hydration_auto.run_launch_request(args)
    if getattr(args, "defer_new_seed", None) is None:
        args.defer_new_seed = True
    try:
        state = ResolveCommandState.from_args(args)
    except _ResolveEarlyExit as exc:
        return exc.exit_code

    requested_seed = getattr(state.args, "seed", None) or getattr(state.args, "seed_id", None)
    if getattr(state.args, "seed_id", None) and state.use_new:
        message = "--seed-id requires an existing --worktree-id."
        if state.use_json:
            return output._json_error(message)
        output.err(message)
        return 1
    if requested_seed and not state.use_new and not state.worktree_id:
        # Seeds need a New or Resume owner; base/picker paths would discard them.
        message = "--seed is only valid with --new or --worktree-id."
        if state.use_json:
            return output._json_error(message)
        output.err(message)
        return 2

    if state.requested_machine and requested_seed and (
        not state.use_json or getattr(state.args, "seed_id", None)
        or getattr(state.args, "dry_run", False)
    ):
        # Remote text uses structured non-preview JSON admission. The
        # interactive resolver must not fall through into a local creation;
        # an existing staged identity is executed only on its owning target.
        message = "--seed with --machine requires non-preview JSON admission; staged identities execute on the target."
        if state.use_json:
            return output._json_error(message)
        output.err(message)
        return 2

    incompatible_seed_mode = next(
        (flag for flag in ("bare_resume", "restore") if getattr(state.args, flag, False)),
        None,
    )
    if requested_seed and incompatible_seed_mode:
        flag = incompatible_seed_mode.replace("_", "-")
        message = f"--seed is not supported together with --{flag}; Resume prompt is cold-start-only."
        if state.use_json:
            return output._json_error(message)
        output.err(message)
        return 2

    if (
        state.use_new
        and not state.use_json
        and not state.use_base
        and not getattr(args, "no_mux", False)
        and not sys.stdin.isatty()
    ):
        output.err(
            "Refusing '--new' without a TTY: it launches an interactive "
            "tmux/psmux session that a non-interactive caller cannot "
            "attach to (and would leak a terminal + mux session)."
        )
        output.err("To create a worktree programmatically (no launch, no mux):")
        output.err("    agent-worktrees create --json")
        output.err("Then start Copilot in the returned path, or resume later:")
        output.err("    agent-worktrees resolve --json --worktree-id <id>")
        return 2

    with output.stdout_to_stderr():
        base_hint = cfg.peek_base_repo() if state.ordinary_picker else None
        if base_hint is False:
            base_config, is_base_repo = None, False
        else:
            try:
                base_config = state.load_config()
                is_base_repo = base_config.default_repo.base_repo
            except Exception:
                base_config, is_base_repo = None, False
        if is_base_repo and base_config is not None and not state.requested_machine:
            base_profile = _resolve_profile(base_config, args)
            return _resolve_base_repo(base_config, args, profile=base_profile)

        if state.use_json:
            return _resolve_json_mode(state)

        if not state.use_new and not state.use_base and not sys.stdin.isatty():
            output.err("No TTY detected and no worktree specified.")
            output.err("To create a worktree programmatically (no launch, no tmux/psmux session):")
            output.err("    agent-worktrees create --json")
            output.err("To resume an existing worktree non-interactively:")
            output.err("    agent-worktrees resolve --json --worktree-id <id>")
            output.err("Run 'agent-worktrees list' to see available worktrees.")
            return 1

        if state.requested_machine or state.worktree_id:
            config = state.load_config()
            try:
                config, target_is_local = _select_target(state, config)
                requested_environment = (
                    getattr(cfg, "detect_platform")() if target_is_local else resolve_machine_selection(
                        registry_for_config(config), cast(str, state.requested_machine),
                        getattr(args, "environment", None), allow_physical_context=True,
                    ).target.environment
                )
            except (ValueError, ExecutionSpaceError) as exc:
                output.err(str(exc))
                return 1
            remote_args: list[str] = []
            if not target_is_local or (
                requested_environment and requested_environment != getattr(cfg, "detect_platform")()
            ):
                try:
                    remote_args = _remote_selector_args(state)
                except ValueError as exc:
                    output.err(str(exc))
                    return 2
            if requested_environment:
                want_platform = requested_environment
                if not target_is_local or want_platform != getattr(cfg, "detect_platform")():
                    from .resolve_machine_cli import _in_ssh_session

                    if _in_ssh_session():
                        output.err("Cannot dispatch another machine environment from an SSH session.")
                        return 1
                    rc = _emit_remote_plan_for_env(
                        config, state.requested_machine, requested_environment,
                        remote_args,
                    )
                    if rc is not None:
                        return rc
                    output.err("Requested machine environment is unavailable.")
                    return 1
            if not target_is_local:
                rc = (
                    _try_machine_handoff(config, state.requested_machine, remote_args)
                    if remote_args else _try_machine_handoff(config, state.requested_machine)
                )
                if rc is not None:
                    return rc
                output.err("Requested machine is unavailable.")
                return 1

        if state.use_base:
            config = state.load_config()
            return _resolve_base_repo(config, args, profile=_resolve_profile(config, args))

        if state.worktree_id:
            return _resolve_noninteractive_worktree(state)

        if state.use_new:
            config = state.load_config()
            profile = _resolve_profile(config, args)
            try:
                return _resolve_new(config, args, profile=profile)
            except codename_tracking.CodenameAttributionPolicyError as exc:
                output.err(str(exc))
                return 1

        if getattr(args, "dry_run", False):
            output.err("--dry-run requires an explicit worktree, --new, or --base; no picker was opened")
            return 2
        tracking_path = cfg.tracking_dir()
        tracking_path.mkdir(parents=True, exist_ok=True)
        current_platform = getattr(cfg, "detect_platform")()

        if not _new_picker_blocked_by_ssh():
            def _heal_bg() -> None:
                try:
                    _heal_stale_anchor_if_self_missing(cfg.load_config())
                except Exception:
                    pass

            threading.Thread(target=_heal_bg, name="heal-anchor", daemon=True).start()
            picker_root = _start_picker_monitor_root()
            try:
                append_launch_event("picker_dispatch_start")
                return _run_new_picker(None, args)
            finally:
                if picker_root is not None:
                    picker_root.close()

        config = _heal_stale_anchor_if_self_missing(state.load_config())
        state.config = config
        return run_legacy_picker(
            ResolvePickerContext(
                config=config,
                args=args,
                tracking_path=tracking_path,
                current_platform=current_platform,
            )
        )


def _resolve_json_mode(state: ResolveCommandState) -> int:
    if state.use_new and getattr(state.args, "dry_run", False):
        return output._json_error(
            "--json --new --dry-run is unsupported; no worktree or guidance was created"
        )
    try:
        config = state.load_config()
    except Exception as exc:
        return output._json_error(str(exc))

    # Keep the admitted receiving project/ID through resume. A different
    # execution environment still requires its own remote selection.
    try:
        config, same_machine = _select_target(state, config)
        requested_environment = (
            getattr(cfg, "detect_platform")() if same_machine else resolve_machine_selection(
                registry_for_config(config), state.requested_machine,
                getattr(state.args, "environment", None), allow_physical_context=True,
            ).target.environment if state.requested_machine else ""
        )
    except (ValueError, ExecutionSpaceError) as exc:
        return output._json_error(str(exc))
    same_environment = True
    if requested_environment:
        same_environment = requested_environment == getattr(cfg, "detect_platform")()
    if state.requested_machine and not (same_machine and same_environment):
        try:
            remote_args = _remote_selector_args(state)
        except ValueError as exc:
            return output._json_error(str(exc), exit_code=2)
        route_args = (config, state.requested_machine,
                      getattr(state.args, "environment", None) or "", remote_args)
        seed = getattr(state.args, "seed", None)
        rc = (
            _emit_remote_plan_for_env(
                *route_args, seed=seed, terminal_handoff=True,
            ) if getattr(state.args, "require_terminal_handoff", False) else
            _emit_remote_plan_for_env(*route_args, seed=seed)
            if seed else _emit_remote_plan_for_env(*route_args)
        )
        if rc is not None:
            return rc
        return output._json_error(
            "unknown or unreachable remote machine: "
            f"{state.requested_machine} "
            f"{getattr(state.args, 'environment', None) or ''}".strip()
        )

    if getattr(state.args, "require_terminal_handoff", False):
        return output._json_error("Terminal handoff requires a remote execution target", exit_code=2)
    if (
        getattr(state.args, "launch_attempt_id", None) is not None
        and not getattr(state.args, "require_launch_attempt", False)
    ):
        return output._json_error("Launch attempt correlation requires a remote target", exit_code=2)

    try:
        _validate_profile_assignment_config(config)
    except profile_assignment.ProfileAssignmentError as exc:
        return output._json_error(str(exc), exit_code=3)

    if state.use_base:
        repo = config.default_repo
        work_dir = repo.anchor
        launch_preflight = _preflight_launch(config, state.args, work_dir)
        if launch_preflight.error:
            return output._json_error(launch_preflight.error, exit_code=3)
        from .resolve_launch_cli import prepare_base_admitted_launch
        if prep_err := prepare_base_admitted_launch(work_dir, state.args, config):
            return output._json_error(prep_err, exit_code=3)
        launch_cmd = _build_launch_cmd(
            config,
            state.args,
            work_dir,
            preflight=launch_preflight,
        )
        env = _build_env(None, _repo_session_env(config, work_dir), work_dir=work_dir)
        launch = {
            "action": "exec",
            "work_dir": work_dir,
            "cmd": launch_cmd,
            "env": env,
            "post_exit": False,
            "no_mux": True,
        }
        if getattr(state.args, "dry_run", False):
            launch["preview"] = True
        output._json_output(launch)
        return 0

    if state.use_new:
        profile = _resolve_profile(config, state.args)
        try:
            result = _create_worktree_core(
                config, profile=profile, no_mux=True,
                kind="bridge" if getattr(state.args, "bridge", False) else "session",
                parent_session=getattr(state.args, "parent_session", None),
                caller_worktree=getattr(state.args, "caller_worktree", None),
                owner_ref=getattr(state.args, "owner_ref", None),
                recovery=getattr(state.args, "recovery", False),
                pending_seed=getattr(state.args, "seed", None),
                defer_projections=getattr(state.args, "defer_projections", False),
                identity_mode="tuple-v1",
                copilot_args=getattr(state.args, "copilot_args", None) or None,
                **({"acp_launch": True} if getattr(state.args, "bridge", False) else {}),
            )
        except getattr(_core(), "CoordinationReadinessFailure") as exc:
            return cast(int, _core()._emit_coordination_rejection(exc.readiness, json_out=True))
        except LaunchSeedStagingFailure as exc:
            return exc.emit(json_out=True)
        except (ValueError, RuntimeError) as exc:
            return output._json_error(str(exc))
        output._json_output(result)
        return 0

    assert state.worktree_id is not None
    worktree_id = worktree_identity._resolve_worktree_id(state.worktree_id)
    if _relocate_active_project_for_worktree(worktree_id):
        state.config = None
        try:
            config = state.load_config()
        except Exception as exc:
            return output._json_error(str(exc))
    yaml_path = cfg.tracking_dir() / f"{worktree_id}.yaml"
    if not yaml_path.exists():
        return output._json_error(f"Worktree not found: {worktree_id}")
    record = tracking.load_record(yaml_path)
    if (refused := checkout_hydration_auto.json_entry_refusal(record, config, state.args)) is not None:
        return refused
    launch_preflight = _preflight_launch(config, state.args, record.worktree_path)
    if launch_preflight.error:
        return output._json_error(launch_preflight.error, exit_code=3)
    from .execution_spaces import require_record_mutation
    try:
        require_record_mutation(record, config)
    except ExecutionSpaceError as exc:
        return output._json_error(str(exc), exit_code=3)
    with step("Verifying worktree liveness", worktree_id=worktree_id):
        verdict = sessions.verify_worktree_active(record)
    try:
        with step("Preparing launch prompt", worktree_id=worktree_id):
            staged_seed = seed_for_attempt(yaml_path, record, state.args, verdict=verdict)
    except (ValueError, OSError, TimeoutError, tracking_write.AmbiguousWriteOutcome, tracking_write.ResidentRecoveryHeld) as exc:
        return output._json_error(f"Could not stage launch prompt: {exc}", exit_code=3)
    launch_preflight = _preflight_launch(config, state.args, record.worktree_path)
    if launch_preflight.error:
        return output._json_error(launch_preflight.error, exit_code=3)
    if getattr(state.args, "restore", False):
        if getattr(state.args, "dry_run", False):
            return output._json_error("--restore preview is unsupported; no session was restored", exit_code=3)
        restored = restore_launch.restore_for_launch(
            record, config=config, perform_remux=_perform_remux,
        )
        if not restored.get("ok"):
            return output._json_error(restored.get("reason", "could not restore the session"))
        verdict = sessions.verify_worktree_active(record)
    if staged_seed is not None and plain_live_open(state.args, verdict):
        staged_seed = None
    native_resume = getattr(state.args, "native_resume_session", None)
    retain_seed = preserve_unconfirmed_seed(state.args, staged_seed)
    preserve_seed = retain_seed or bool(native_resume and staged_seed)
    if staged_seed is not None and not getattr(state.args, "bare_resume", False):
        seed_error = cold_start_error(verdict, staged_seed.kind, preserving=retain_seed)
        if seed_error:
            return output._json_error(seed_error, exit_code=3)
        if staged_seed.handoff_id and not preserve_seed:
            return output._json_error(
                "Previous launch-prompt handoff is unconfirmed; the seed is retained "
                "but will not be automatically submitted twice.", exit_code=3,
            )
    if (
        (retain_seed or (preserve_seed and staged_seed is not None and staged_seed.handoff_id))
        and os.environ.get("AGENT_WORKTREES_DEFER_RETAINED_WARNING") != "1"
    ):
        print(RETAINED_HANDOFF_WARNING, file=sys.stderr)
    if not getattr(state.args, "dry_run", False):
        try:
            with step("Recording worktree resume", worktree_id=worktree_id), tracking._RecordLock(
                yaml_path, require_sidecar=True,
            ):
                record = tracking.load_record(yaml_path)
                require_record_mutation(record, config)
                tracking.mark_resumed(record, save=False)
                tracking.save_record(record)
        except ExecutionSpaceError as exc:
            return output._json_error(str(exc), exit_code=3)
        except TimeoutError as exc:
            return output._json_error(
                f"Cannot resolve {record.worktree_id}: contended by another process ({exc})",
                exit_code=3,
            )
        activity.log_event(
            "worktree_resumed",
            worktree_id=record.worktree_id,
            branch=record.branch,
            resume_count=record.resume_count,
        )

    no_resume = getattr(state.args, "no_resume", False)
    last_session = None
    if not no_resume:
        with step("Resolving resume session", worktree_id=worktree_id):
            last_session = sessions.find_latest_session_id_fast(record.worktree_path, record.sessions)
    explicit_profile = _resolve_profile(config, state.args)
    try:
        with step("Selecting launch profile", worktree_id=worktree_id):
            selection = _launch_profile_selection(
                config,
                state.args,
                record,
                lane="new",
                generation_key=f"new:{record.worktree_id}",
                explicit_profile=explicit_profile,
                resume_session=native_resume or last_session,
                allocate_new=not native_resume and not getattr(state.args, "dry_run", False),
            )
    except profile_assignment.ProfileAssignmentError as exc:
        return output._json_error(str(exc), exit_code=3)
    _reflect_assignment(record, selection)
    from . import session_model_state
    with step("Building launch command", worktree_id=worktree_id):
        effective_resume = native_resume or last_session
        launch_cmd = _build_launch_cmd(
            config, state.args, record.worktree_path, profile=selection.profile,
            preflight=launch_preflight, resume_session=effective_resume,
            session_model=session_model_state.record_selection(record, effective_resume),
        )
    with step("Preparing launch environment", worktree_id=worktree_id):
        env = _apply_assignment_env(
            _build_env(
                selection.profile,
                _repo_session_env(config, record.worktree_path),
                work_dir=record.worktree_path,
                config=config,
            ),
            selection,
        )

    if last_session:
        from .native_arguments import append_native_arguments
        launch_cmd = append_native_arguments(launch_cmd, [f"--resume={last_session}"])
    elif not no_resume:
        _emit_parent_context_hint(record, to_stderr=True)

    seed_pending = bool(staged_seed and not getattr(state.args, "bare_resume", False) and not preserve_seed)
    env["WORKTREE_NO_PROVISION"] = "0" if getattr(state.args, "first_launch", False) else "1"
    if native_resume and (seed_pending or not no_resume):
        return output._json_error("Native ACP resume cannot consume a launch seed or select CLI history", exit_code=3)
    if not getattr(state.args, "dry_run", False):
        from . import permissions, worktree_trust

        try:
            with step("Preparing launch trust and overlays", worktree_id=worktree_id):
                worktree_trust.prepare_for_launch(
                    record, config, defer_projections=getattr(state.args, "defer_projections", False),
                )
        except (permissions.FolderTrustError, ExecutionSpaceError, local_cache_refresh.ToolRosterAdmissionError) as exc:
            return output._json_error(str(exc), exit_code=3)
    with step("Preparing native launch wrapper", worktree_id=worktree_id):
        if seed_pending:
            launch_cmd = deferred_command(
                launch_cmd, yaml_path, seed_id=cast("LaunchSeed", staged_seed).seed_id,
                prepare_native=not getattr(state.args, "dry_run", False), environment=env, mux=False,
            )
        else:
            launch_cmd = deferred_command(
                launch_cmd, yaml_path, admission_only=True,
                prepare_native=not getattr(state.args, "dry_run", False),
                preserve_seed_id=staged_seed.seed_id if staged_seed else None,
                native_resume_session=native_resume,
                correlation=native_resume_correlation(yaml_path, record, state.args),
                environment=env, mux=False,
            )

    launch = {
        "action": "exec",
        "work_dir": record.worktree_path,
        "cmd": launch_cmd,
        "env": env,
        "worktree_id": record.worktree_id,
        "record_path": str(yaml_path),
        "pane_shell_version": 1,
        "post_exit": True,
        "no_mux": True,
        # The delegated hop carries the exact staged identity, never text
        # inferred from a configured command's trailing argv.
        "seed_claimed": False,
        "seed_pending": seed_pending,
        "seed_id": cast("LaunchSeed", staged_seed).seed_id if seed_pending else None,
        "seed_kind": cast("LaunchSeed", staged_seed).kind if seed_pending else None,
    }
    if selection.assignment is not None:
        launch["profile_assignment"] = profile_assignment.metadata(selection.assignment)
    if preserve_seed and staged_seed is not None:
        launch["seed_preserved_id"] = staged_seed.seed_id
        launch["seed_preservation_version"] = 1
    if getattr(state.args, "dry_run", False):
        launch["preview"] = True
        if warning := getattr(selection, "warning", ""):
            launch["preview_warning"] = warning
    project = config.repo_name
    if project:
        launch["project"] = project
    with step("Emitting launch plan", worktree_id=worktree_id):
        output._json_output({"worktree": _worktree_to_dict(record), "launch": launch})
    return 0


def _resolve_noninteractive_worktree(state: ResolveCommandState) -> int:
    assert state.worktree_id is not None
    worktree_id = worktree_identity._resolve_worktree_id(state.worktree_id)
    if _relocate_active_project_for_worktree(worktree_id):
        state.config = None
    config = state.load_config()
    yaml_path = cfg.tracking_dir() / f"{worktree_id}.yaml"
    if not yaml_path.exists():
        output.err(f"Worktree not found: {worktree_id}")
        return 1
    record = tracking.load_record(yaml_path)
    try:
        agent_policy.require(checkout_hydration_auto.entered_path(record, config, state.args))
        _validate_profile_assignment_config(config)
    except ValueError as exc:
        output.err(str(exc))
        _emit_plan({"action": "error", "error": str(exc), "exit_code": 3})
        return 3
    plan_work_dir = (
        str(__import__("os").path.expanduser("~"))
        if getattr(state.args, "bare_resume", False)
        else record.worktree_path
    )
    launch_preflight = _preflight_launch(config, state.args, plan_work_dir)
    if launch_preflight.error:
        return cast(int, _core()._launch_preflight_error(launch_preflight))
    if (
        getattr(state.args, "restore", False) and not getattr(state.args, "dry_run", False)
        and not _restore_before_resume(record)
    ):
        return 1
    profile = _resolve_profile(config, state.args)
    return _resolve_resume(
        record,
        config,
        state.args,
        profile=profile,
        launch_preflight=launch_preflight,
    )
