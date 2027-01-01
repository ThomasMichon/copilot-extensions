"""Handoff/session embodiment CLI surfaces extracted from ``__main__``."""

from __future__ import annotations

import argparse
import subprocess
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path
from types import ModuleType
from typing import Any, ParamSpec, TypeVar, cast

from . import agent_policy, config as cfg, output, profile_assignment, sessions, tracking, tracking_write, worktree_identity, worktree_trust
from .execution_spaces import ExecutionSpaceError
from .launch_preflight import LaunchPreflight
from .permissions import FolderTrustError
from .embody_codename import _resolve_codename_anywhere as _resolve_codename_anywhere
from . import launch_admission, launch_seed_state, embody_resume, embody_completion, embody_receipt
from . import reclaim_cli, resolve_launch_cli, status_monitor_runtime
from .worktree_creation import LaunchSeedStagingFailure
from . import bridge_acquisition_launch, bridge_seed_delivery, native_restart_launch, session_driver
from .launch_passthrough import passthrough_error as _passthrough_error
from .launch_passthrough import add_launch_passthrough_args
from .bridge_acquisition_launch import apply_bridge_scope as _apply_bridge_scope


P = ParamSpec("P")
R = TypeVar("R")


def _core() -> ModuleType:
    from . import __main__ as core
    return core


def _core_helper(name: str, local: Callable[P, R]) -> Callable[P, R]:
    candidate = vars(_core()).get(name)
    if callable(candidate) and candidate is not local:
        return cast(Callable[P, R], candidate)
    return local


def _apply_assignment_env(*args: Any, **kwargs: Any) -> dict[str, str]: return _core_helper("_apply_assignment_env", resolve_launch_cli._apply_assignment_env)(*args, **kwargs)
def _build_env(*args: Any, **kwargs: Any) -> dict[str, str]: return cast(dict[str, str], _core()._build_env(*args, **kwargs))
def _build_launch_cmd(*args: Any, **kwargs: Any) -> list[str]: return cast(list[str], _core()._build_launch_cmd(*args, **kwargs))
def _create_worktree_core(*args: Any, **kwargs: Any) -> dict[str, Any]: return cast(dict[str, Any], _core()._create_worktree_core(*args, **kwargs))
def _handoff_cutover_retire_result(*args: Any, **kwargs: Any) -> tuple[int, dict[str, Any]]: return cast(tuple[int, dict[str, Any]], _core()._handoff_cutover_retire_result(*args, **kwargs))
def _handoff_cutover_retry_result(*args: Any, **kwargs: Any) -> tuple[int, dict[str, Any]]: return cast(tuple[int, dict[str, Any]], _core()._handoff_cutover_retry_result(*args, **kwargs))
def _handoff_cutover_spawn_result(*args: Any, **kwargs: Any) -> tuple[int, dict[str, Any]]: return cast(tuple[int, dict[str, Any]], _core()._handoff_cutover_spawn_result(*args, **kwargs))
def _launch_profile_selection(*args: Any, **kwargs: Any) -> profile_assignment.LaunchProfileSelection: return _core_helper("_launch_profile_selection", resolve_launch_cli._launch_profile_selection)(*args, **kwargs)
def _perform_remux(*args: Any, **kwargs: Any) -> dict[str, Any]: return _core_helper("_perform_remux", reclaim_cli._perform_remux)(*args, **kwargs)
def _preflight_launch(*args: Any, **kwargs: Any) -> LaunchPreflight: return cast(LaunchPreflight, _core()._preflight_launch(*args, **kwargs))
def _reflect_assignment(*args: Any, **kwargs: Any) -> None: _core_helper("_reflect_assignment", resolve_launch_cli._reflect_assignment)(*args, **kwargs)
def _repo_for_record(*args: Any, **kwargs: Any) -> cfg.RepoConfig | None: return _core_helper("_repo_for_record", tracking._repo_for_record)(*args, **kwargs)
def _repo_session_env(*args: Any, **kwargs: Any) -> dict[str, str]: return cast(dict[str, str], _core()._repo_session_env(*args, **kwargs))
def _unsupported_hosted_launch(*args: Any, **kwargs: Any) -> str | None: return cast(str | None, _core()._unsupported_hosted_launch(*args, **kwargs))
def _pending_handoff_retire_requests(*args: Any, **kwargs: Any) -> list[dict[str, Any]]: return cast(list[dict[str, Any]], _core()._pending_handoff_retire_requests(*args, **kwargs))
def _monitor_retire_handoff_predecessor(*args: Any, **kwargs: Any) -> tuple[int, dict[str, Any]]: return cast(tuple[int, dict[str, Any]], _core()._monitor_retire_handoff_predecessor(*args, **kwargs))
def _monitor_maybe_process_handoff_record(*args: Any, **kwargs: Any) -> None: _core()._monitor_maybe_process_handoff_record(*args, **kwargs)
def _monitor_session_state_handoff_path(*args: Any, **kwargs: Any) -> Path | None: return _core_helper("_monitor_session_state_handoff_path", status_monitor_runtime._monitor_session_state_handoff_path)(*args, **kwargs)
def _monitor_read_session_state_handoff(*args: Any, **kwargs: Any) -> dict[str, Any] | None: return _core_helper("_monitor_read_session_state_handoff", status_monitor_runtime._monitor_read_session_state_handoff)(*args, **kwargs)
def resolve_worktree_id_by_codename(*args: Any, **kwargs: Any) -> str | None: return cast(str | None, _core().resolve_worktree_id_by_codename(*args, **kwargs))


def add_parsers(sub: argparse._SubParsersAction[Any]) -> None:
    p = sub.add_parser("handoff-cutover", help="Live handoff: spawn a seeded successor Copilot in a new mux window (cut over to it), or retire an old pane")
    p.add_argument("--seed", default=None, help="Seed prompt for the successor's first interactive turn (copilot -i). Required in spawn mode.")
    p.add_argument("--worktree-id", dest="worktree_id", default=None, help="Target worktree (default: infer from cwd)")
    p.add_argument("--session-id", dest="session_id", default=None, help="Resumed session id -- authoritative worktree fallback when cwd is HOME (bare resume); resolves the worktree from the session registry")
    p.add_argument("--handoff-token", default=None, help="Pending handoff token to associate with the successor after its initial prompt creates a real session")
    p.add_argument("--mux-session", dest="mux_session", default=None, help="Retire mode: expected mux session containing the pane; a mismatch is treated as predecessor already gone")
    p.add_argument("--require-mux-identity", action="store_true", help="Retire mode: never signal a pane unless --mux-session was recorded and still matches; reap by session id only")
    p.add_argument("--old-pane", dest="old_pane", default=None, help="Explicit pane id to report as the old pane (default: the session's active pane)")
    p.add_argument("--retire-pane", dest="retire_pane", default=None, help="Retire mode: double-Ctrl-C this pane id (Copilot's clean quit) and report whether it exited")
    p.add_argument("--retry", action="store_true", help="Retry mode: refocus an already-live successor pane for this worktree's latest handoff, otherwise fall back to the ordinary spawn attempt")
    p.add_argument("--headless", action="store_true", help="Spawn mode: launch the successor as a fully detached background process with no mux at all (no pane, no attach target), instead of requiring an already-live mux session for this worktree. For hosts with no multiplexer present -- e.g. a coordinator-driven fallback launch with no human attaching to watch it.")
    p.add_argument("--successor-verified", action="store_true", help="Retire mode: record that the successor invoked the handoff consumer before retiring the old pane")
    p.add_argument("--retire-reason", default=None, help="Retire mode: high-level reason for activity logging")
    p.add_argument("--expected-copilot-pid", type=int, default=None, help="Retire mode: recorded predecessor Copilot pid")
    p.add_argument("--expected-copilot-start-time", default=None, help="Retire mode: recorded predecessor process creation identity")
    p.add_argument("--dry-run", action="store_true", help="Print the resolved plan without opening a window")
    p.add_argument("--json", action="store_true", help="JSON output mode (stdout is JSON only; always on)")
    p = sub.add_parser("handoff-trace", help="Render the ordered 13-stage handoff trace for one worktree/session (defaults to the most recent attempt unless --token is given)")
    p.add_argument("trace_target", help="Worktree id or session id to inspect")
    p.add_argument("--project", default=None, help="Owning project when running from a neutral cwd or when the id is ambiguous")
    p.add_argument("--token", default=None, help="Specific handoff token to render (default: most recent attempt for the selector)")
    p.add_argument("--json", action="store_true", help="JSON output")
    p = sub.add_parser("handoffs-check", help="Diagnose (and with --execute, finish) a stalled handoff-cutover predecessor retirement -- the on-demand counterpart to the resident status-monitor's automatic sweep")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--worktree-id", dest="worktree_id", default=None, help="Check only this worktree")
    g.add_argument("--all", action="store_true", help="Check every tracked worktree in this project")
    p.add_argument("--execute", action="store_true", help="Retire each found stale predecessor now (default: read-only report)")
    p.add_argument("--json", action="store_true", help="JSON output")
    p = sub.add_parser("handoff-cutover-trigger", help="Explicit, on-demand invocation of the resident status-monitor's own pending-handoff pickup+retire choreography for ONE worktree (mux-companion-manual-cutover-diagnostics) -- the manual-trigger counterpart to handoffs-check's read-only, retire-only report. There is no --execute/preview split: invoking this verb IS the explicit human action.")
    p.add_argument("--worktree-id", dest="worktree_id", required=True, help="Target worktree")
    p.add_argument("--json", action="store_true", help="JSON output")
    p = sub.add_parser("embody", help="Ensure a DETACHED mux+Copilot process exists; resume the head by default, return existing live identity without attaching (use copilot to attach this terminal)")
    g = p.add_mutually_exclusive_group()
    g.add_argument("--worktree-id", dest="worktree_id", default=None, help="Embody in this existing worktree")
    g.add_argument("--new", action="store_true", help="Create a fresh worktree first, then embody in it")
    g.add_argument("--codename", default=None, help="Embody the worktree with this codename (pr-attribution-codenames Phase 2/3) -- resolved locally first, then via a cross-machine SSH scan. A codename found on a DIFFERENT machine fails closed with the machine name (remote launch is not supported); resolve/embody there directly instead.")
    g.add_argument("--anchor", action="store_true", help="Embody directly in the active project's ANCHOR checkout instead of any worktree -- no worktree is created or required. Matches the existing headless-dispatch behavior (a CodeSpace/container ACP session already runs in the anchor, never a worktree); this brings CLI-mode into line with that same contract. Session id is synthesized as `anchor-<repo_name>` (one live anchor session per repo, same one-live-session-per-target rule as an ordinary worktree). The anchor is not writable through this harness's own PR-gated flow (see AGENTS.md) -- use for reads/exploration or a repo whose anchor is otherwise safe to drive directly; an actual change still belongs in a worktree/PR.")
    p.add_argument("--seed", default=None, help="Initial prompt through native startup on qualified cold launches; terminal fallback otherwise")
    p.add_argument("--deliver-pending-seed", action="store_true",
                   help="Explicit startup-owner opt-in: deliver a staged New prompt to its already-created mux; ordinary live embodiment is read-only")
    p.add_argument("--bridge-seed-operation", default=None,
                   help="Defer this Bridge-owned seed operation to readiness-bound inbox delivery")
    p.add_argument("--bridge-seed-pending", action="store_true",
                   help="Mark deferred startup text; use --fresh to select new-task conversation intent")
    r = p.add_mutually_exclusive_group()
    bridge_acquisition_launch.add_arguments(p, r)
    native_restart_launch.add_arguments(p, r)
    embody_resume.add_arguments(r)
    p.add_argument("--seed-ready-timeout", dest="seed_ready_timeout", type=float, default=180.0, metavar="SECONDS", help="Terminal fallback only: idle window before typing --seed (default 180); native startup does not scrape or wait for an input prompt")
    p.add_argument("--driver", default=None, help='Driver label for a cold launch; omit to reuse the saved label, or pass "" to clear it')
    p.add_argument("--verify-timeout", dest="verify_timeout", type=float, default=0.0, metavar="SECONDS", help="Wait up to N seconds for the mux session to come up before returning (default 0: don't wait)")
    p.add_argument("--wait-session-timeout", type=embody_receipt.wait_timeout, default=None, metavar="SECONDS", help="Opt-in bounded wait for native session liveness bound to this mux (default 0: observe once; recommended 90s on Windows cold starts); reports non-fatal startup-in-progress if the exact pane process is live at deadline; not prompt acknowledgement or recovery proof; not supported with native restart")
    p.add_argument("--recovery", action="store_true", help="Use the repo's recovery launch command")
    p.add_argument("--ensure-mux", dest="ensure_mux", action="store_true", help="Best-effort self-heal a missing tmux/psmux before creating the session (apt-get/dnf/yum/apk, POSIX only). Explicit opt-in only: an operator running a BYO terminal/session manager instead of tmux must never have tmux installed underneath them by an ordinary embody call. Set this only when preparing a venue that has nothing else already managing sessions (e.g. a CLI-mode launch).")
    p.add_argument("--dry-run", action="store_true", help="Print the resolved plan without spawning anything")
    p.add_argument("--json", action="store_true", help="JSON output mode (stdout is JSON only; always on)")
    add_launch_passthrough_args(p)
    p = sub.add_parser("bridge-seed-settle", help="Finish an existing Bridge-deferred creation-seed receipt")
    p.add_argument("--worktree-id", required=True)


def cmd_bridge_seed_settle(args: argparse.Namespace) -> int:
    return bridge_seed_delivery.settle(args)

def cmd_handoff_cutover(args: argparse.Namespace) -> int:
    """Live-cutover handoff: spawn/refocus a successor Copilot or retire a pane.

    Two modes (JSON out on stdout either way):

    * **spawn** (default; needs ``--seed``): reconstruct this worktree's launch
      command (the same ``_build_launch_cmd`` the picker uses) for a **plain
      interactive** Copilot, open + select a NEW window in the worktree's
      ``wt-<id>`` mux session (cutting the operator over). The seed is encoded as
      a space-free pane-wrapper control argument; the wrapper decodes it after
      psmux's lossy argv reconstruction, appends native
      ``-i <seed>``, and writes a receipt before the parent reports
      success. Deliberately omits ``--resume``: a handoff wants a FRESH context
      window seeded by the prompt, not the old transcript replayed. Returns the
      OLD (pre-cutover) pane id so the successor-side handoff consumer can retire
      it after pickup.
    * **retire** (``--retire-pane <id>``): double-Ctrl-C that specific pane
      (Copilot's native clean quit), hard-killing it only if it will not exit.
      Then, when the predecessor ``--session-id`` is known, **verify its Copilot
      process is gone** -- reaping an orphan by its ``inuse.<pid>.lock`` pid (the
      successor is a different pid, untouched) -- so a hard-killed pane never
      leaves a lingering parallel session that the mux later restores as a
      reappearing pane. Success requires **both** the pane retired and the old
      Copilot process gone.
    * **retry** (``--retry``): inspect the most recent handoff on this worktree
      and positively confirm whether its recorded successor session already has
      a live pane in this mux. If so, do **not** spawn again -- just refocus
      that existing window. If not, fall back to the ordinary spawn path.

    The mux choreography lives here (agent-worktrees owns launch + mux); the
    context-handoff extension is a thin trigger that shells out to this command.
    """
    # ── Retire mode ──────────────────────────────────────────────────────
    retire_pane = getattr(args, "retire_pane", None)
    if retire_pane:
        rc, result = _handoff_cutover_retire_result(args)
        output._json_output(result)
        return rc

    if getattr(args, "retry", False):
        rc, response = _handoff_cutover_retry_result(args)
        output._json_output(response)
        return rc

    # ── Spawn / cutover mode ─────────────────────────────────────────────
    rc, response = _handoff_cutover_spawn_result(args)
    output._json_output(response)
    return rc


def cmd_embody(args: argparse.Namespace) -> int:
    if native_restart_launch.is_restart_intent(args):
        if getattr(args, "wait_session_timeout", None) is not None:
            return output._json_error("--wait-session-timeout cannot be combined with native restart", 2)
        return native_restart_launch.cmd_embody(args)
    return embody_receipt.run(args, lambda target: _cmd_embody(args, target))


def _cmd_embody(args: argparse.Namespace, target: dict[str, Any]) -> int:
    """Create or resume a **detached** mux+Copilot CLI session in a worktree (D5).

    The agent-facing "embodiment" verb: spawn a durable, mux-wrapped interactive
    Copilot in a target worktree so it registers with the local bridge (Phase 1)
    and becomes viewable/messageable -- the CLI-first embodiment of
    ``visions/agent-fabric`` §lifetime-decides-embodiment, driven by an agent
    rather than a human at the picker. JSON out on stdout.

    Target selection:
      * ``--worktree-id <id>`` embodies in an existing worktree;
      * ``--new`` creates a fresh worktree first (the outlives-its-caller case).

    Resume semantics: **one live session per worktree**. If a ``wt-<id>`` mux
    session already exists, this does NOT spawn a duplicate -- it reports the
    existing session (``created=false``), honoring "to act in an occupied space,
    interrogate the occupant or embody a fresh space." Otherwise it creates the
    session detached (never attaching -- the operator or Neuron Forge attaches
    later). Embodying an existing worktree without a seed resumes its head
    conversation (``resume_session`` in the output; ``--fresh`` opts out,
    including with a seed). Cold startup prompts use native interactive
    arguments when qualified, otherwise the established terminal fallback.
    Ordinary live embodiment never injects text; only the explicit
    ``--deliver-pending-seed`` startup callback settles staged New text.

    Verification: mux-only via ``--verify-timeout``; native state via the receipt.
    """
    make_new = getattr(args, "new", False)
    raw_id = getattr(args, "worktree_id", None)
    if raw_id:
        target["worktree_id"] = raw_id
    if error := bridge_acquisition_launch.intent_error(args, raw_id):
        return output._json_error(error, exit_code=3)
    codename_arg = getattr(args, "codename", None)
    anchor_mode = getattr(args, "anchor", False)
    if codename_arg and not raw_id:
        # pr-attribution-codenames Phase 2/3: --codename is an alternate
        # selector for --worktree-id, resolved locally first then via a
        # cross-machine SSH scan; see _resolve_codename_anywhere.
        resolved_id, error_message = _core_helper(
            "_resolve_codename_anywhere", _resolve_codename_anywhere
        )(codename_arg)
        if resolved_id is None:
            return output._json_error(cast(str, error_message), exit_code=1)
        raw_id = resolved_id
    if make_new and raw_id:
        return output._json_error(
            "--new is mutually exclusive with --worktree-id/--codename",
            exit_code=2,
        )
    if anchor_mode and (make_new or raw_id):
        return output._json_error(
            "--anchor is mutually exclusive with --worktree-id/--codename/--new",
            exit_code=2,
        )
    if getattr(args, "deliver_pending_seed", False) and (
        make_new or anchor_mode or getattr(args, "seed", None)
        or getattr(args, "fresh", False) or getattr(args, "bridge_seed_operation", None)
        or getattr(args, "bridge_acquisition", None)
    ):
        return output._json_error(
            "--deliver-pending-seed only settles staged startup text in an existing live mux",
            exit_code=2,
        )
    if not anchor_mode and not make_new and not raw_id:
        return output._json_error(
            "embody requires --worktree-id <id>, --codename <name>, --new, or --anchor",
            exit_code=2,
        )
    passthrough_error = _passthrough_error(args)
    if passthrough_error:
        return output._json_error(passthrough_error, exit_code=2)

    try:
        config = cfg.load_config()
    except Exception as e:
        return output._json_error(str(e))

    if make_new or anchor_mode:
        if refusal := agent_policy.json_refusal(config.default_repo.anchor):
            return refusal

    if anchor_mode:
        return _cmd_embody_anchor(args, config, target)

    # Resolve target worktree id + path (creating a fresh worktree for --new).
    if make_new:
        try:
            with output.stdout_to_stderr():
                created = _create_worktree_core(
                    config,
                    no_mux=True,
                    kind="session",
                    recovery=getattr(args, "recovery", False),
                    identity_mode="tuple-v1",
                )
        except LaunchSeedStagingFailure as exc:
            return exc.emit(json_out=True)
        except _core().LaunchPreflightError as e:
            return output._json_error(str(e), exit_code=3)
        except Exception as e:
            return output._json_error(f"failed to create worktree: {e}")
        wt_id = created["worktree"]["id"]
        work_dir = created["worktree"]["path"]
    else:
        wt_id = worktree_identity._resolve_worktree_id(cast(str, raw_id))
        target["worktree_id"] = wt_id
        yaml_path = cfg.tracking_dir() / f"{wt_id}.yaml"
        if not yaml_path.exists():
            return output._json_error(f"Worktree not found: {wt_id}")
        work_dir = tracking.load_record(yaml_path).worktree_path

    target.update(worktree_id=wt_id, work_dir=work_dir, session=sessions.mux_session_name(wt_id))

    if refusal := agent_policy.json_refusal(work_dir):
        return refusal

    from . import dead_pane_recovery

    acquisition = getattr(args, "bridge_acquisition", None)

    def _occ(seed_val: object, extra_val: object) -> tuple[dead_pane_recovery.PaneOccupancy, str | None]:
        return dead_pane_recovery.check_embody_occupancy_gate(
            wt_id, make_new=make_new, anchor_mode=anchor_mode, fresh=bool(getattr(args, "fresh", False)),
            seed=seed_val, acquisition=acquisition, extra=extra_val, yaml_path=cfg.tracking_dir() / f"{wt_id}.yaml",
        )

    initial_occupancy, occ_err = _occ(getattr(args, "seed", None), getattr(args, "bridge_seed_operation", None))
    if occ_err:
        return output._json_error(occ_err, exit_code=3)
    dead_pane_present, already = initial_occupancy.status == "all-dead", initial_occupancy.status == "live"
    if getattr(args, "deliver_pending_seed", False) and not already: return output._json_error("--deliver-pending-seed requires an already-created live mux; nothing was started", exit_code=3)
    if acquisition and already: return output._json_error("bridge acquisition target already has a live mux", exit_code=3)
    seed = getattr(args, "seed", None)
    launch_preflight = None
    if getattr(args, "dry_run", False) or not already:
        launch_preflight = _preflight_launch(config, args, work_dir)
        if launch_preflight.error: return output._json_error(launch_preflight.error, exit_code=3)

    record = None
    profile_resume = None
    dead_pane_preflight: dict[str, Any] = {}
    dead_pane_deadline: float | None = None
    selection = profile_assignment.LaunchProfileSelection(profile=None)
    explicit_seed = bool(seed)
    if not already:
        try:
            record = tracking.load_record(cfg.tracking_dir() / f"{wt_id}.yaml")
        except Exception:
            if not make_new:
                return output._json_error(f"Worktree record not found: {wt_id}")
        if record is not None:
            if not seed and not acquisition and not dead_pane_present:
                seed = launch_seed_state.creation_text(cfg.tracking_dir() / f"{wt_id}.yaml", record)
            if backend_error := _unsupported_hosted_launch(record, "embody"):
                return output._json_error(backend_error, exit_code=3)
            try:
                profile_resume = embody_resume.resume_target(args, record, seed, make_new=make_new)
                if dead_pane_present and (refusal_reason := dead_pane_recovery.check_dead_pane_recovery_safety(
                    record, yaml_path=cfg.tracking_dir() / f"{wt_id}.yaml", resume_target=profile_resume, occupancy=initial_occupancy, preflight_state=dead_pane_preflight,
                )): return output._json_error(f"cannot recover dead PSMux pane for wt-{wt_id}: {refusal_reason}", exit_code=3)
                selection = _launch_profile_selection(
                    config, args, record, lane="new", generation_key=f"new:{wt_id}",
                    resume_session=profile_resume,
                    allocate_new=not profile_resume and not getattr(args, "dry_run", False),
                )
                _reflect_assignment(record, selection)
            except profile_assignment.ProfileAssignmentError as exc:
                return output._json_error(str(exc), exit_code=3)

    if getattr(args, "dry_run", False):
        if acquisition and (error := bridge_acquisition_launch.refusal(args, record, wt_id)):
            return output._json_error(error, exit_code=3)
        resume_target = None if already else embody_resume.resume_target(args, record, seed, make_new=make_new)
        from . import session_model_state

        persisted_model = session_model_state.record_selection(record, resume_target)
        launch_cmd = embody_resume.with_resume(_build_launch_cmd(
            config, args, work_dir, profile=selection.profile, preflight=launch_preflight,
            resume_session=resume_target,
            **({"session_model": persisted_model} if persisted_model is not None else {}),
        ), resume_target)
        if dead_pane_present and resume_target and (arg_err := dead_pane_recovery.check_prepared_native_arguments(launch_cmd, expected_head=resume_target)):
            return output._json_error(f"cannot recover dead PSMux pane for wt-{wt_id}: {arg_err}", exit_code=3)
        output._json_output({
            "ok": True, "dry_run": True, "worktree_id": wt_id,
            "session": sessions.mux_session_name(wt_id), "work_dir": work_dir,
            "would": "resume" if already else ("recover-dead-pane" if dead_pane_present else "create"),
            "resume_session": resume_target,
            **({"dead_pane_recovery": True, "dead_panes": list(initial_occupancy.pane_ids)} if dead_pane_present else {}),
            **({"native_admission_version": 1, "plugin_preparation_version": 1} if acquisition else {}),
            "cmd": list(launch_cmd), "seed_len": len(seed) if seed else 0,
        })
        return 0

    deferred: dict[str, Any] = {}
    if already:
        if refusal := agent_policy.json_refusal(work_dir):
            return refusal
        return embody_completion.existing_launch(
            args, wt_id=wt_id, work_dir=work_dir, deferred=deferred,
            cfg=cfg, sessions=sessions, output=output, tracking_write=tracking_write,
        )

    from . import session_model_state

    persisted_model = session_model_state.record_selection(record, profile_resume)
    launch_cmd = _build_launch_cmd(
        config, args, work_dir, profile=selection.profile, preflight=launch_preflight,
        resume_session=profile_resume,
        **({"session_model": persisted_model} if persisted_model is not None else {}),
    )
    if dead_pane_present and profile_resume and (arg_err := dead_pane_recovery.check_prepared_native_arguments(embody_resume.with_resume(launch_cmd, profile_resume), expected_head=profile_resume)):
        return output._json_error(f"cannot recover dead PSMux pane for wt-{wt_id}: {arg_err}", exit_code=3)
    env = _apply_assignment_env(
        _build_env(selection.profile, _repo_session_env(config, work_dir), work_dir=work_dir),
        selection,
    )
    record_path = cfg.tracking_dir() / f"{wt_id}.yaml"
    if record is None:
        try:
            record = tracking.load_record(record_path)
        except Exception:
            return output._json_error(f"Worktree record not found: {wt_id}")
    repo = _repo_for_record(config, record)
    if repo is None:
        return output._json_error(f"Repository not found for worktree: {record.repo}")
    _apply_bridge_scope(env, args)
    env = worktree_trust.launch_environment(env, work_dir)
    if getattr(args, "bridge_plugin_request", None):
        env = bridge_acquisition_launch.preparation_environment(env, work_dir)
    try:
        prepared_context, check_plugin_cancelled = bridge_acquisition_launch.prepare_plugins(
            args, wt_id, work_dir, env,
        )
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        if getattr(args, "bridge_plugin_request", None):
            output._json_output(bridge_acquisition_launch.preparation_failure(wt_id, work_dir, exc))
            return 3
        return output._json_error(str(exc), exit_code=3)
    native_seed_id = None
    admission = ExitStack()
    try:
        # Seed writers acquire admission themselves. Hold lifecycle while preparing
        # startup text, then acquire admission for process creation, not around an RPC.
        admission.enter_context(bridge_acquisition_launch.launch_fence(
            repo, cfg.tracking_dir() / f"{wt_id}.yaml", include_launch_admission=False,
        ))
    except (TimeoutError, ValueError) as exc:
        admission.close()
        return output._json_error(str(exc), exit_code=3)
    try:
        try:
            launch_record = embody_resume.checked_launch_record(
                cfg.tracking_dir() / f"{wt_id}.yaml", record, wt_id, work_dir,
            )
        except ValueError as exc:
            return output._json_error(str(exc), exit_code=3)
        if acquisition and (error := bridge_acquisition_launch.refusal(args, launch_record, wt_id)):
            return output._json_error(error, exit_code=3)
        fenced_occupancy, occ_err = _occ(seed, getattr(args, "bridge_seed_operation", None))
        if occ_err:
            return output._json_error(occ_err, exit_code=3)
        if fenced_occupancy.status == "live":
            return embody_completion.existing_launch(
                args, wt_id=wt_id, work_dir=work_dir, deferred=deferred,
                cfg=cfg, sessions=sessions, output=output, tracking_write=tracking_write,
            )
        # A freshly-provisioned remote venue (CodeSpace/container) virtually
        # never has tmux preinstalled (confirmed against a real CodeSpace
        # devcontainer, agent-bridge-cli-mode-sessions Phase 4 prep) --
        # self-heal it here, once, right before the one call that actually
        # needs it, rather than failing with a raw "not found" or silently
        # downgrading to a non-reattachable headless launch. Explicit opt-in
        # only (--ensure-mux): an operator who deliberately runs a BYO
        # terminal/session manager (e.g. Herdr) instead of tmux on their OWN
        # machine must never have tmux silently installed underneath them by
        # an ordinary `embody` call -- opt-in-not-ambient-default applies
        # here just as it does to CLI mode itself. Only a caller that KNOWS
        # it is preparing a venue with nothing else already managing
        # sessions (agent-bridge's `cli-mode launch`) sets this.
        if getattr(args, "ensure_mux", False):
            sessions.ensure_mux_available()
        # Resolved here, from the record re-read under the lifecycle fence, so
        # a head that advanced (or a process that started) during preflight or
        # the lock wait is what's resumed -- or refused.
        resume_target = embody_resume.resume_target(args, launch_record, seed, make_new=make_new)
        if bool(resume_target) != bool(profile_resume) or (
            selection.assignment is not None and resume_target != profile_resume
        ):
            return output._json_error(
                "Head changed after profile selection; refresh before resuming in a different context",
                exit_code=3,
            )
        head_refusal = embody_resume.live_head_refusal(resume_target, wt_id)
        if head_refusal:
            return output._json_error(head_refusal, exit_code=3)
        try:
            check_plugin_cancelled()
        except InterruptedError as exc:
            output._json_output(bridge_acquisition_launch.preparation_failure(wt_id, work_dir, exc))
            return 3
        if refusal := agent_policy.json_refusal(work_dir):
            return refusal
        if getattr(args, "bridge_seed_operation", None):
            try:
                deferred = bridge_seed_delivery.claim(args, cfg.tracking_dir() / f"{wt_id}.yaml")
                if not seed and deferred["deferred_creation_seed"].get("seed"):
                    seed = deferred["deferred_creation_seed"]["seed"]["text"]
            except (ValueError, OSError, TimeoutError) as exc:
                return output._json_error(str(exc), exit_code=3)
        if seed and not acquisition and not deferred:
            try:
                launch_cmd, native_seed_id = embody_completion.prepare_startup_seed(
                    launch_cmd, cfg.tracking_dir() / f"{wt_id}.yaml", seed, explicit=explicit_seed,
                    environment=env,
                )
            except (ValueError, OSError, TimeoutError, tracking_write.AmbiguousWriteOutcome, tracking_write.ResidentRecoveryHeld) as exc:
                return output._json_error(f"Could not prepare native startup prompt: {exc}", exit_code=3)
        try:
            admission.enter_context(launch_admission.guard(cfg.tracking_dir() / f"{wt_id}.yaml"))
        except ValueError as exc:
            return output._json_error(str(exc), exit_code=3)
        try:
            admitted_record = embody_resume.checked_launch_record(
                cfg.tracking_dir() / f"{wt_id}.yaml", record, wt_id, work_dir,
            )
        except ValueError as exc:
            return output._json_error(str(exc), exit_code=3)
        if acquisition and (error := bridge_acquisition_launch.refusal(args, admitted_record, wt_id)):
            return output._json_error(error, exit_code=3)
        admitted_resume = embody_resume.resume_target(args, admitted_record, seed, make_new=make_new)
        if admitted_resume != resume_target:
            return output._json_error(
                "Head changed during startup preparation; inspect staged text before retrying",
                exit_code=3,
            )
        admitted_occupancy, occ_err = _occ(seed, deferred)
        if occ_err:
            return output._json_error(occ_err, exit_code=3)
        if admitted_occupancy.status == "live":
            return embody_completion.existing_launch(
                args, wt_id=wt_id, work_dir=work_dir, deferred=deferred,
                cfg=cfg, sessions=sessions, output=output, tracking_write=tracking_write,
                native_seed_id=native_seed_id,
            )
        retiring_dead_pane = admitted_occupancy.status == "all-dead"
        if retiring_dead_pane:
            dead_pane_deadline = time.monotonic() + 2.5
            try: admission.enter_context(dead_pane_recovery.worktree_bridge_claim_guard(wt_id, deadline=dead_pane_deadline))
            except (TimeoutError, OSError): return output._json_error(f"cannot recover dead PSMux pane for wt-{wt_id}: bridge-owner-unverified", exit_code=3)
        if retiring_dead_pane and (dead_pane_preflight.get("at") is None or (time.monotonic() - dead_pane_preflight["at"]) > 5.0 or not dead_pane_recovery.embody_dead_pane_target_matches(
            dead_pane_present=dead_pane_present, record=record, admitted_record=admitted_record, profile_resume=profile_resume, admitted_resume=admitted_resume, initial_occupancy=initial_occupancy, admitted_occupancy=admitted_occupancy,
        )): return output._json_error(f"cannot recover dead PSMux pane for wt-{wt_id}: dead-pane-target-changed-retry-preflight", exit_code=3)
        if retiring_dead_pane and (refusal_reason := dead_pane_recovery.check_dead_pane_recovery_safety(admitted_record, yaml_path=record_path, resume_target=admitted_resume, occupancy=admitted_occupancy, fast_fenced=True, preflight_state=dead_pane_preflight, deadline=dead_pane_deadline)):
            return output._json_error(f"cannot recover dead PSMux pane for wt-{wt_id}: {refusal_reason}", exit_code=3)
        if head_refusal := embody_resume.live_head_refusal(admitted_resume, wt_id):
            return output._json_error(head_refusal, exit_code=3)
        if refusal := agent_policy.json_refusal(work_dir):
            return refusal
        try:
            worktree_trust.ensure_record_trusted(admitted_record, config, environment=env)
        except (FolderTrustError, ExecutionSpaceError) as exc:
            return output._json_error(str(exc), exit_code=3)
        try:
            driver = session_driver.apply_for_embody(env, getattr(args, "driver", None), admitted_record, record_path)
        except session_driver.DriverPersistenceError as exc:
            return output._json_error(str(exc), exit_code=3)
        try:
            full_cmd = embody_resume.with_resume(launch_cmd, resume_target)
            if retiring_dead_pane and admitted_resume and (arg_err := dead_pane_recovery.check_prepared_native_arguments(full_cmd, expected_head=admitted_resume)):
                return output._json_error(f"cannot recover dead PSMux pane for wt-{wt_id}: {arg_err}", exit_code=3)
            mux_command = embody_completion.prepare_mux_command(
                full_cmd, cfg.tracking_dir() / f"{wt_id}.yaml",
                admission_only=not seed and not acquisition and not deferred, environment=env,
                native_resume_session=admitted_resume if retiring_dead_pane else None,
            )
        except (OSError, ValueError) as exc:
            return output._json_error(f"Could not prepare launch-owned setup: {exc}", exit_code=3)
        if retiring_dead_pane:
            retired, retire_reason = dead_pane_recovery.retire_for_embody(
                wt_id, record_path, incarnation=admitted_occupancy.incarnation, pane_ids=admitted_occupancy.pane_ids, deadline=dead_pane_deadline,
            )
            if not retired: return output._json_error(f"could not safely retire dead PSMux pane for wt-{wt_id}: {retire_reason}", exit_code=3)
            target.update(dead_pane_recovered=True)
        target.update(launch_attempted=True, resume_session=resume_target)
        result = sessions.mux_new_session(wt_id, work_dir, mux_command, embody_receipt.launch_environment(target, env))
        if result.get("ok") and result.get("created") is not False:
            target.update(created=result.get("created", True), new_pane=result.get("new_pane"))
    finally:
        admission.close()
    if not result.get("ok"):
        return output._json_error(f"failed to create session wt-{wt_id}: {result.get('error')}", exit_code=4)

    return embody_completion.complete_launch(
        args, wt_id=wt_id, work_dir=work_dir, record=record, acquisition=acquisition,
        deferred=deferred, explicit_seed=explicit_seed, seed=seed, prepared_context=prepared_context,
        resume_target=resume_target, driver=driver, selection=selection, result=result,
        cfg=cfg, sessions=sessions, output=output, launch_seed_state=launch_seed_state,
        tracking_write=tracking_write, profile_assignment=profile_assignment, clock=time,
        native_seed_id=native_seed_id,
    )


def _cmd_embody_anchor(args: argparse.Namespace, config: cfg.Config, target: dict[str, Any] | None = None) -> int:
    """The ``--anchor`` half of :func:`cmd_embody`: create-or-resume a
    detached mux+Copilot session directly in the active project's anchor
    checkout, with no worktree involved at all.

    Deliberately parallels headless dispatch's own existing behavior: a
    CodeSpace/container ACP session already runs `copilot --acp --stdio`
    straight in the venue's anchor checkout (its ``workspace_folder``),
    never in a worktree -- CLI mode had no equivalent, forcing every
    interactive venue session through worktree creation/tracking it didn't
    actually need. This reuses the exact same launch-building primitives
    (:func:`_build_launch_cmd`, :func:`_build_env`, :func:`_repo_session_env`,
    :func:`_preflight_launch`) the worktree path uses -- none of them
    require a worktree tracking record; they only need a ``work_dir`` string,
    confirmed by ``_build_env``'s own docstring ("A non-worktree work_dir (the
    anchor) ... simply omits the var"). Skips entirely the worktree-specific
    machinery that genuinely doesn't apply here: tracking-record
    load/re-verify, launch-profile fleet assignment (`_launch_profile_selection`,
    meant for routing across many parallel worktrees), and the managed-kind/
    terminal-status guard.

    One live anchor session per repo (mirrors "one live session per
    worktree"): the synthesized id ``anchor-<repo_name>`` is what
    ``sessions.has_mux_session``/``mux_new_session`` key off, so a second
    ``--anchor`` call resumes the same session rather than duplicating it,
    identically to the worktree case.
    """
    repo_name = config.repo_name
    if not repo_name:
        return output._json_error(
            "--anchor requires an active project (cd into an adopted repo, "
            "or pass --project)",
            exit_code=2,
        )
    work_dir = config.default_repo.anchor
    if not work_dir:
        return output._json_error(
            f"project {repo_name!r} has no resolved anchor path", exit_code=2,
        )
    deferred: dict[str, Any] = {}
    wt_id = f"anchor-{repo_name}"
    target = target if target is not None else {}
    target.update(anchor=True, worktree_id=wt_id, work_dir=work_dir, session=sessions.mux_session_name(wt_id))
    seed = getattr(args, "seed", None)

    already = sessions.has_mux_session(wt_id)
    launch_preflight = None
    if getattr(args, "dry_run", False) or not already:
        launch_preflight = _preflight_launch(config, args, work_dir)
        if launch_preflight.error:
            return output._json_error(launch_preflight.error, exit_code=3)

    if getattr(args, "dry_run", False):
        launch_cmd = _build_launch_cmd(
            config, args, work_dir, profile=None, preflight=launch_preflight,
        )
        output._json_output({
            "ok": True,
            "dry_run": True,
            "worktree_id": wt_id,
            "anchor": True,
            **deferred,
            "session": sessions.mux_session_name(wt_id),
            "work_dir": work_dir,
            "would": "resume" if already else "create",
            "cmd": list(launch_cmd),
            "seed_len": len(seed) if seed else 0,
        })
        return 0

    if already:
        output._json_output({
            "ok": True,
            "worktree_id": wt_id,
            "anchor": True,
            **deferred,
            "session": sessions.mux_session_name(wt_id),
            "work_dir": work_dir,
            "created": False,
            "resumed": True,
            "new_pane": (sessions.mux_copilot_pane(wt_id) or sessions.mux_active_pane(wt_id)),
            "note": "a live mux session already embodies this repo's anchor",
        })
        return 0

    launch_cmd = _build_launch_cmd(
        config, args, work_dir, profile=None, preflight=launch_preflight,
    )
    env = _build_env(None, _repo_session_env(config, work_dir), work_dir=work_dir)
    driver = session_driver.apply_for_anchor(env, getattr(args, "driver", None))
    _apply_bridge_scope(env, args)

    # No worktree record, no repo.worktree_root-scoped lifecycle lock to
    # acquire -- there is no worktree lifecycle (create/finalize/GC) for the
    # anchor to race with here. The has_mux_session recheck above/below is
    # the only concurrency guard this path needs (mirrors the worktree path's
    # own re-check pattern, just without the record-staleness half of it).
    if sessions.has_mux_session(wt_id):
        output._json_output({
            "ok": True,
            "worktree_id": wt_id,
            "anchor": True,
            **deferred,
            "session": sessions.mux_session_name(wt_id),
            "work_dir": work_dir,
            "created": False,
            "resumed": True,
            "new_pane": (sessions.mux_copilot_pane(wt_id) or sessions.mux_active_pane(wt_id)),
            "note": "a live mux session already embodies this repo's anchor",
        })
        return 0
    if refusal := agent_policy.json_refusal(work_dir):
        return refusal
    if getattr(args, "ensure_mux", False):
        sessions.ensure_mux_available()

    if getattr(args, "bridge_seed_operation", None):
        try:
            deferred = bridge_seed_delivery.claim(args)
        except ValueError as exc:
            return output._json_error(str(exc), exit_code=3)
    target["launch_attempted"] = True
    result = sessions.mux_new_session(wt_id, work_dir, launch_cmd, env)
    if not result.get("ok"):
        return output._json_error(
            f"failed to create session wt-{wt_id}: {result.get('error')}",
            exit_code=4,
        )
    target.update(created=result.get("created", True), new_pane=result.get("new_pane"))
    if result.get("created") is False:
        output._json_output({
            "ok": True, "worktree_id": wt_id, "anchor": True, **deferred,
            "session": result["session"], "work_dir": work_dir,
            "created": False, "resumed": True, "new_pane": None,
            "note": "a live mux session already embodies this repo's anchor",
        })
        return 0

    new_pane = result.get("new_pane")
    if refusal := agent_policy.json_refusal(work_dir):
        return refusal
    seed_ready_timeout = getattr(args, "seed_ready_timeout", None) or 180.0
    seed_result = (
        getattr(sessions, "mux_seed_pane")(new_pane, seed, session_name=result.get("session"),
                               ready_timeout=seed_ready_timeout)
        if (new_pane and seed)
        else {}
    )

    verified = None
    verify_timeout = getattr(args, "verify_timeout", 0.0) or 0.0
    if verify_timeout > 0:
        deadline = time.monotonic() + verify_timeout
        verified = False
        while time.monotonic() < deadline:
            if sessions.has_mux_session(wt_id):
                verified = True
                break
            time.sleep(0.3)

    output._json_output({
        "ok": True,
        "worktree_id": wt_id,
        "anchor": True,
        **deferred,
        "session": sessions.mux_session_name(wt_id),
        "work_dir": work_dir,
        "created": True,
        "resumed": False,
        "new_pane": new_pane,
        "driven_by": driver,
        "seeded": bool(seed_result.get("sent")) if seed else False,
        "seed_ready": bool(seed_result.get("ready")) if seed else False,
        "seed_submitted": bool(seed_result.get("submitted")) if seed else False,
        "seed_reason": seed_result.get("reason") if seed else None,
        "mux_verified": verified,
        "verify_hint": (
            f"agent-bridge show {wt_id} --all-projects --json  "
            "(or `agent-bridge list --active --all-projects --json`; "
            "the embodied Copilot auto-registers with the local bridge)"
        ),
    })
    return 0


def _restore_before_resume(record: tracking.WorktreeRecord) -> bool:
    """Prepare one unreachable bound session for a normal muxed resume."""
    from . import restore_launch

    result = restore_launch.restore_for_launch(record, perform_remux=_perform_remux)
    if result.get("ok") and not result.get("requires_resume"):
        if result.get("verified"):
            return True
        output.err(
            result.get("reason", "the live process was not confirmed inside the mux pane",)
        )
        return False
    if result.get("ok"):
        return True
    output.err(result.get("reason", "could not restore the session"))
    return False



def cmd_handoffs_check(args: argparse.Namespace) -> int:
    """Diagnose (and optionally finish) a stalled handoff-cutover retirement.

    A confirmed handoff cutover (the successor is recorded) can still leave
    its predecessor's mux pane alive and un-retired -- the failure mode
    behind a worktree accumulating stale panes across serial handoffs
    (efforts/active/handoff-cutover-lifecycle-journal). This is the
    on-demand counterpart to the resident status-monitor's own automatic
    sweep: any agent can invoke it directly instead of waiting for (or
    debugging) the background daemon.

    ``--worktree-id`` checks one worktree; ``--all`` checks every tracked
    worktree in the current project. Without ``--execute`` this only
    reports what it finds (read-only). With ``--execute`` it retires each
    found predecessor now, via the identical choreography
    (:func:`_monitor_retire_handoff_predecessor`) the daemon uses --
    including its process-identity guard (never retires a pid-reused
    impostor process), just run synchronously instead of on the daemon's
    own schedule.
    """
    worktree_id = getattr(args, "worktree_id", None)
    check_all = bool(getattr(args, "all", False))
    if not worktree_id and not check_all:
        return output._json_error("handoffs-check requires --worktree-id or --all")
    if worktree_id and check_all:
        return output._json_error("handoffs-check: pass --worktree-id or --all, not both")

    if check_all:
        records = tracking.list_records(cfg.tracking_dir())
    else:
        resolved = worktree_identity._resolve_worktree_id(cast(str, worktree_id))
        record_path = cfg.tracking_dir() / f"{resolved}.yaml"
        if not record_path.exists():
            return output._json_error(f"Worktree not found: {resolved}")
        records = [tracking.load_record(record_path)]

    execute = bool(getattr(args, "execute", False))
    findings: list[dict[str, object]] = []
    for record in records:
        # ALL stale predecessors on this worktree, not just the first -- a
        # worktree can accumulate several in a row (the exact failure mode
        # this tool exists to clean up), and a single check/--execute pass
        # must not require re-invoking once per predecessor.
        for request in _pending_handoff_retire_requests(record):
            finding: dict[str, object] = {
                "worktree_id": request.get("worktree_id"),
                "handoff_token": request.get("handoff_token"),
                "predecessor_session_id": request.get("predecessor_session_id"),
                "successor_session_id": request.get("successor_session_id"),
                "retire_pane": request.get("retire_pane"),
                "executed": False,
            }
            if execute:
                rc, response = _monitor_retire_handoff_predecessor(request)
                finding["executed"] = True
                # `_handoff_cutover_retire_result`'s returned dict has no
                # "outcome" key (that string is only computed for the
                # activity-log event, never merged back) -- its actual
                # success signal is `rc == 0` (== `response["ok"]`, set from
                # `gone and proc_ok`). Checking a nonexistent "outcome" key
                # made every real successful retire report retired=False.
                finding["retired"] = rc == 0 and bool(response.get("ok"))
                finding["result"] = response
            findings.append(finding)

    payload = {
        "checked": len(records),
        "found": len(findings),
        "executed": execute,
        "findings": findings,
    }
    if getattr(args, "json", False):
        output._json_output(payload)
    else:
        if not findings:
            output.ok("handoffs-check: no stalled predecessor retirements found.")
        for finding in findings:
            if not execute:
                print(
                    f"  {finding['worktree_id']}: predecessor "
                    f"{finding['predecessor_session_id']} still alive "
                    f"(pane {finding['retire_pane']}) -- token "
                    f"{finding['handoff_token']}"
                )
            elif finding.get("retired"):
                output.ok(
                    f"{finding['worktree_id']}: retired predecessor "
                    f"{finding['predecessor_session_id']} (pane {finding['retire_pane']})"
                )
            else:
                output.err(
                    f"{finding['worktree_id']}: could not retire predecessor "
                    f"{finding['predecessor_session_id']}: "
                    f"{cast(dict[str, object], finding.get('result') or {}).get('method', 'unknown')}"
                )
    if execute and any(not f.get("retired") for f in findings):
        return 1
    return 0


def _arm_pending_handoff_from_session_state(record: tracking.WorktreeRecord) -> bool:
    """Best-effort: if a registered session's session-state
    ``handoff-request.json`` marker names an unconsumed handoff, (re-)open it
    now (``tracking.open_handoff``) with ``live_cutover=True`` -- mirroring
    what ``note-handoff`` (called when ``mode: auto``, or ``force``) would
    have done. This is what lets ``handoff-cutover-trigger`` work end-to-end
    even without a separate ``--force`` call: the session-state marker is
    written UNCONDITIONALLY regardless of mode; only the ledger entry
    ``_monitor_pending_handoff_request`` scans was ever mode-gated.
    ``open_handoff`` is idempotent AND upgrade-safe (an existing entry for
    the same token is returned as-is, with ``live_cutover`` promoted
    False -> True if not already armed, never downgraded) -- so this ALWAYS
    calls it for every unconsumed marker found, rather than skipping tokens
    already present in ``record.handoffs``, which would leave an entry
    opened without the flag permanently unarmed. Scoped to a session
    actually tracked on THIS record. Returns whether an entry was (already,
    or newly) armed."""
    open_handoff = getattr(tracking, "open_handoff")
    armed = False
    for entry in getattr(record, "sessions", None) or []:
        sid = entry.session_id
        path = _monitor_session_state_handoff_path(sid)
        if path is None or not path.exists():
            continue
        request = _monitor_read_session_state_handoff(path)
        if not request or request.get("consumed"):
            continue
        token = str(request.get("handoffId") or "").strip()
        if not token:
            continue
        # live_cutover=True: reaching this call site IS the explicit human
        # gate (Companion "Cut over", or a direct CLI call) -- without it,
        # `_monitor_pending_handoff_request`'s filter always skips the entry.
        try:
            open_handoff(record, sid, token, save=False, live_cutover=True)
        except Exception:
            continue
        armed = True
    return armed


def cmd_handoff_cutover_trigger(args: argparse.Namespace) -> int:
    """Explicit, on-demand invocation of the resident status-monitor's own
    per-worktree pending-handoff pickup+retire choreography, for exactly one
    worktree (mux-companion-manual-cutover-diagnostics, #4369).

    ``handoffs-check`` is the on-demand counterpart to the daemon's own
    automatic sweep for the RETIRE half only; this is the same pattern
    extended to the claim+spawn half too, via
    ``_monitor_maybe_process_handoff_record`` -- the exact function the
    resident daemon calls per worktree per tick. There is no read-only
    preview mode here: invoking this verb IS the explicit human action (the
    Mux Companion's "Cut over" button, or a direct CLI call) -- the same
    hardlink-based single-writer claim the daemon itself relies on makes a
    second concurrent call (or a genuinely running daemon) safely no-op
    rather than double-spawn.

    Before the pickup choreography runs, best-effort arms any pending
    session-state handoff marker that isn't yet reflected in the ledger
    (see :func:`_arm_pending_handoff_from_session_state`) -- so this verb
    works standing alone, whether or not the operator separately ran
    context-handoff's ``trigger --force``.

    A worktree with nothing actionable pending is a silent, successful
    no-op, not an error -- pressing "Cut over" when nothing is pending must
    never look like a bug. Reports the resolved head and session count
    before/after so a caller can tell whether anything actually changed,
    without needing its own copy of the daemon's internal checks (which
    cannot safely be called twice -- the claim step is one-shot)."""
    worktree_id = getattr(args, "worktree_id", None)
    resolved = worktree_identity._resolve_worktree_id(cast(str, worktree_id))
    record_path = cfg.tracking_dir() / f"{resolved}.yaml"
    if not record_path.exists():
        return output._json_error(f"Worktree not found: {resolved}")
    before = tracking.load_record(record_path)
    before_head = before.resolved_head_session
    before_sessions = len(getattr(before, "sessions", None) or [])

    if _arm_pending_handoff_from_session_state(before):
        tracking.save_record(before, record_path)
        before = tracking.load_record(record_path)

    _monitor_maybe_process_handoff_record(before)

    after = tracking.load_record(record_path)
    after_head = after.resolved_head_session
    after_sessions = len(getattr(after, "sessions", None) or [])
    payload = {
        "worktree_id": resolved,
        "head_before": before_head,
        "head_after": after_head,
        "session_count_before": before_sessions,
        "session_count_after": after_sessions,
        "changed": after_head != before_head or after_sessions != before_sessions,
    }
    if getattr(args, "json", False):
        output._json_output(payload)
    elif payload["changed"]:
        output.ok(
            f"{resolved}: head {before_head or '(none)'} -> {after_head or '(none)'}"
        )
    else:
        output.ok(f"{resolved}: no actionable pending handoff found.")
    return 0
