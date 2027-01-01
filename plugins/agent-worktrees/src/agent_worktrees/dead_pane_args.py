"""Native Copilot argument validation and cross-namespace conflict checks for dead-pane recovery."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
import json
import os
from pathlib import Path, PureWindowsPath
import re
import time
from typing import Any

from agent_remote_driver import mux_inventory as mux_inventory
from agent_remote_driver.mux_observation import (
    _data_dir as _driver_psmux_data_dir,
    _namespace as _driver_psmux_namespace,
)
from agent_remote_driver.mux_observation_types import ObservationUnavailable

from .native_arguments import (
    SETUP_VALUE_OPTIONS,
    VALUE_OPTIONS,
    powershell_invocation,
)

_PROMPT_FLAGS = frozenset({"-i", "--interactive", "-p", "--prompt"})
_CONFLICT_FLAGS = frozenset({"--continue", "--session-id"})
_RESUME_FLAGS = frozenset({"-r", "--resume"})
_NON_INTERACTIVE_FLAGS = frozenset({
    "--acp", "--stdio", "--connect", "--ahp",
    "--environment-host", "--environment-compute-id",
    "--help", "-h", "--version", "-v",
})


def _extract_setup_sh_args(tokens: Sequence[str]) -> list[str] | None:
    setup_values = SETUP_VALUE_OPTIONS | {"--execution-directory"}
    result: list[str] = []
    index = 0
    while index < len(tokens):
        token = str(tokens[index])
        if token == "--":
            result.extend(str(item) for item in tokens[index:])
            break
        name, sep, _ = token.partition("=")
        if name.casefold() in setup_values:
            if not sep:
                if index + 1 >= len(tokens):
                    return None
                index += 1
            index += 1
            continue
        result.append(token)
        index += 1
    return result


def extract_native_copilot_args(command: Sequence[str]) -> list[str] | None:
    """Extract the actual Copilot CLI arguments from a prepared launch command."""
    tokens = [str(item) for item in command]
    if not tokens:
        return None
    has_default_setup_ps1 = any(
        index and tokens[index - 1].casefold() == "-file"
        and PureWindowsPath(arg).name.casefold() == "default-setup.ps1"
        for index, arg in enumerate(tokens)
    )
    if has_default_setup_ps1:
        if "-NativeArgumentsJson" not in tokens:
            return None
        payload_idx = tokens.index("-NativeArgumentsJson") + 1
        if payload_idx >= len(tokens):
            return None
        try:
            envelope = json.loads(tokens[payload_idx])
        except ValueError:
            return None
        native = envelope.get("args") if isinstance(envelope, dict) else None
        if not isinstance(native, list) or any(not isinstance(arg, str) for arg in native):
            return None
        return list(native)

    for index, arg in enumerate(tokens):
        if PureWindowsPath(arg).stem.casefold() not in {"pwsh", "powershell"}:
            continue
        for target in range(index + 1, len(tokens) - 1):
            if tokens[target].casefold() == "-file":
                break
            if tokens[target].casefold() in {"-c", "-command"}:
                source = tokens[target + 1]
                if not source.startswith("& "):
                    return None
                values = [
                    val.replace("''", "'")
                    for val in re.findall(r"'((?:[^']|'')*)'", source)
                ]
                if not values or powershell_invocation(values) != source:
                    return None
                if PureWindowsPath(values[0]).stem.casefold() != "copilot":
                    return None
                return values[1:]

    start = 0
    for index, arg in enumerate(tokens):
        if not index or PureWindowsPath(arg).name.casefold() not in {
            "launch-command.ps1", "launch-command.sh",
        }:
            continue
        prev = tokens[index - 1]
        if prev.casefold() != "-file" and PureWindowsPath(prev).stem.casefold() != "bash":
            continue
        delimiter = index + 1
        if delimiter < len(tokens) and tokens[delimiter] == "--recovery":
            delimiter += 1
        if delimiter < len(tokens) and tokens[delimiter] == "--":
            start = delimiter + 1
        else:
            return None

    if start >= len(tokens):
        return None
    executable = PureWindowsPath(tokens[start]).stem.casefold()
    if executable == "copilot":
        return tokens[start + 1:]
    if executable == "bash" and start + 1 < len(tokens):
        if PureWindowsPath(tokens[start + 1]).name == "default-setup.sh":
            return _extract_setup_sh_args(tokens[start + 2:])
    return None


def check_prepared_native_arguments(
    command: Sequence[str],
    *,
    expected_head: str,
) -> str | None:
    """Reject startup prompts, non-interactive modes, or conflicting selectors."""
    native_args = extract_native_copilot_args(command)
    if native_args is None:
        return "unverified-native-arguments-during-dead-pane-recovery"
    matched_head = 0
    index = 0
    while index < len(native_args):
        token = native_args[index]
        if token == "--":
            if index + 1 < len(native_args):
                return "startup-prompt-disallowed-during-dead-pane-recovery"
            break
        name, sep, value = token.partition("=")
        if name in _NON_INTERACTIVE_FLAGS:
            return "non-interactive-mode-disallowed-during-dead-pane-recovery"
        if name in _PROMPT_FLAGS or (
            not token.startswith("--") and len(token) > 2 and token[:2] in {"-i", "-p"}
        ):
            return "startup-prompt-disallowed-during-dead-pane-recovery"
        if name in _CONFLICT_FLAGS:
            return "conflicting-session-selector-during-dead-pane-recovery"
        if name in _RESUME_FLAGS or (
            not token.startswith("--") and len(token) > 2 and token.startswith("-r")
        ):
            if not token.startswith("--") and len(token) > 2 and not sep:
                val = token[2:]
            elif sep:
                val = value
            else:
                if index + 1 >= len(native_args) or native_args[index + 1].startswith("-"):
                    return "conflicting-session-selector-during-dead-pane-recovery"
                val = native_args[index + 1]
                index += 1
            if val != expected_head:
                return "conflicting-session-selector-during-dead-pane-recovery"
            matched_head += 1
        elif not sep and (name in VALUE_OPTIONS or name == "-C"):
            if index + 1 >= len(native_args):
                return "unverified-native-arguments-during-dead-pane-recovery"
            index += 1
        elif not token.startswith("-"):
            return "startup-prompt-disallowed-during-dead-pane-recovery"
        index += 1
    if matched_head == 0:
        return "conflicting-session-selector-during-dead-pane-recovery"
    return None


def check_other_namespace_conflict(
    session_name: str,
    *,
    namespace: str | None = None,
    timeout: float = 1.5,
) -> str | None:
    """Refuse before retirement when default-namespace recovery collides with another namespace."""
    if namespace is not None:
        return None
    if _driver_psmux_namespace():
        return "named-namespace-unscoped"
    bounded = min(max(float(timeout), 0.1), 5.0)
    try:
        registrations = mux_inventory.observe_registrations(
            timeout=bounded, data_dir=_driver_psmux_data_dir(),
        )
    except (ObservationUnavailable, OSError, ValueError, TimeoutError):
        return "other-namespace-unverified"
    for base, (registered_name, _clients) in registrations.items():
        if registered_name == session_name and base != session_name:
            return "other-namespace"
    return None


def retirement_marker_path(yaml_path: Path) -> Path:
    return yaml_path.parent / f".{yaml_path.stem}.dead-pane-retire.json"


def retirement_in_progress(yaml_path: Path | None, *, pid_running: Any = None) -> bool:
    """True while another live process is actively retiring a dead pane for ``yaml_path``."""
    if yaml_path is None:
        return False
    marker = retirement_marker_path(yaml_path)
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    pid = data.get("pid")
    started = data.get("started_at")
    if not isinstance(pid, int) or pid <= 0 or not isinstance(started, (int, float)):
        return False
    if time.time() - float(started) > 60.0:
        return False
    if pid == os.getpid():
        return False
    if pid_running is None:
        from . import dead_pane_recovery

        pid_running = dead_pane_recovery._pane_pid_running
    return bool(pid_running(pid))


@contextmanager
def retirement_marker(yaml_path: Path | None) -> Iterator[None]:
    """Advertise in-progress dead-pane retirement so concurrent ``embody`` never reuses the exit helper."""
    if yaml_path is None:
        yield
        return
    marker = retirement_marker_path(yaml_path)
    wrote = False
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(json.dumps({"pid": os.getpid(), "started_at": time.time()}), encoding="utf-8")
        wrote = True
    except OSError:
        wrote = False
    try:
        yield
    finally:
        if wrote:
            try:
                marker.unlink()
            except OSError:
                pass


def supports_automatic_restore(
    command: list[str],
    record_path: Any,
    *,
    environment: dict[str, str] | None = None,
    mux: bool = True,
) -> bool:
    """Read-only prerequisite probe matching ``deferred_command(..., automatic_restore=True)``."""
    from . import launch_seed_exec

    return (
        launch_seed_exec._native_setup_command(
            command, record_path, seed_id=None, admission_only=True,
            preserve_seed_id=None, native_resume_session=None,
            automatic_restore=True, correlation=None, copy_only=False,
            environment=environment, mux=mux, dry_run=True,
        )
        is not None
    )


def embody_dead_pane_target_matches(
    *,
    dead_pane_present: bool,
    record: Any,
    admitted_record: Any,
    profile_resume: str | None,
    admitted_resume: str | None,
    initial_occupancy: Any,
    admitted_occupancy: Any,
) -> bool:
    """Require fenced dead-pane retirement to match the exact preflight-qualified target."""
    return bool(
        dead_pane_present
        and record is not None
        and getattr(admitted_record, "creation_nonce", "") == getattr(record, "creation_nonce", "")
        and admitted_resume == profile_resume
        and admitted_occupancy.incarnation == initial_occupancy.incarnation
        and frozenset(admitted_occupancy.pane_ids) == frozenset(initial_occupancy.pane_ids)
    )


def already_attempted_result(
    decision: dict[str, Any],
    prior_state: Any,
    *,
    dry_run: bool,
    resume_epoch: int,
) -> dict[str, Any]:
    """Never report ``ok=True, restored=True`` for a target just observed dead or absent."""
    return {
        **decision,
        "ok": False,
        "restored": False,
        "already_attempted": True,
        "prior_state": prior_state,
        "dry_run": dry_run,
        "resume_epoch": resume_epoch,
        "reason": "already_attempted",
    }


def prepare_restore_under_admission(
    worktree_id: str,
    yaml_path: Any,
    head_id: str,
    resume_epoch: int,
    *,
    store: Any,
    receipt_error_cls: type[Exception],
    evaluate: Any,
    observe_mux: Any,
    kill_pane: Any,
    retire_fn: Any,
    expected_record: Any | None = None,
    expected_dead_incarnation: str | None = None,
    expected_dead_panes: list[str] | None = None,
    preflight_monotonic: float | None = None,
    max_preflight_age_s: float = 1.0,
    prepared: Any | None = None,
) -> tuple[Any | None, dict[str, Any], Any | None, dict[str, Any] | None]:
    """Hold ``launch_admission.guard`` across bounded revalidation, durable receipt reservation, and retirement."""
    from . import launch_admission, tracking

    try:
        guard_cm = launch_admission.guard(yaml_path)
        guard_cm.__enter__()
    except launch_admission.LaunchAdmissionBusy:
        return None, {}, None, {
            "worktree_id": worktree_id, "head_session_id": head_id, "eligible": False,
            "ok": False, "restored": False, "dry_run": False,
            "resume_epoch": resume_epoch, "reason": "launch_admission_busy",
        }
    try:
        if (
            preflight_monotonic is not None
            and (time.monotonic() - preflight_monotonic) > max_preflight_age_s
        ):
            return None, {}, None, {
                "worktree_id": worktree_id, "head_session_id": head_id, "eligible": False,
                "ok": False, "restored": False, "dry_run": False,
                "resume_epoch": resume_epoch, "reason": "owner_evidence_stale_retry_preflight",
            }
        try:
            fresh = tracking.load_record(yaml_path)
        except FileNotFoundError:
            return None, {}, None, {
                "worktree_id": worktree_id, "head_session_id": head_id, "eligible": False,
                "ok": False, "restored": False, "dry_run": False,
                "resume_epoch": resume_epoch, "reason": "missing_worktree_record",
            }
        if expected_record is not None and (
            fresh.worktree_path != expected_record.worktree_path
            or fresh.head_revision != expected_record.head_revision
            or fresh.creation_nonce != expected_record.creation_nonce
        ):
            return None, {}, None, {
                "worktree_id": worktree_id, "head_session_id": head_id, "eligible": False,
                "ok": False, "restored": False, "dry_run": False,
                "resume_epoch": resume_epoch, "reason": "record_changed_before_launch",
            }
        recheck = evaluate(fresh)
        if not recheck["eligible"] or recheck.get("head_session_id") != head_id:
            return None, recheck, None, {
                **recheck, "ok": False, "restored": False, "dry_run": False,
                "resume_epoch": resume_epoch,
            }
        dead_panes = recheck.get("dead_mux_panes")
        dead_incarnation = recheck.get("dead_mux_incarnation")
        needs_retire = bool(isinstance(dead_panes, list) and dead_panes and isinstance(dead_incarnation, str))
        if needs_retire:
            assert isinstance(dead_panes, list) and isinstance(dead_incarnation, str)
            if (
                not expected_dead_panes
                or expected_dead_incarnation != dead_incarnation
                or set(str(p) for p in dead_panes) != set(str(p) for p in expected_dead_panes)
            ):
                return None, recheck, None, {
                    **recheck, "ok": False, "restored": False, "dry_run": False,
                    "resume_epoch": resume_epoch, "reason": "dead_pane_target_changed_retry_preflight",
                }
        reserve_detail = "pre-retire-reserved" if needs_retire else "launch-dispatched"
        try:
            reserved, receipt_entry = store.reserve_uncertain(
                worktree_id, head_id, resume_epoch, detail=reserve_detail,
            )
            if (
                not reserved
                and receipt_entry.get("state") == "uncertain"
                and receipt_entry.get("detail") == "pre-retire-reserved"
            ):
                # Prior process crashed before sending any retirement command; reclaim safely under admission.
                store.release_if_detail(
                    worktree_id, head_id, resume_epoch, expected_detail="pre-retire-reserved",
                )
                reserved, receipt_entry = store.reserve_uncertain(
                    worktree_id, head_id, resume_epoch, detail=reserve_detail,
                )
        except receipt_error_cls:
            return None, recheck, None, {
                **recheck, "ok": False, "restored": False, "dry_run": False,
                "resume_epoch": resume_epoch, "reason": "receipt_store_unavailable",
            }
        if not reserved:
            return None, recheck, None, already_attempted_result(
                recheck, receipt_entry.get("state"), dry_run=False, resume_epoch=resume_epoch,
            )
        if needs_retire:
            assert isinstance(dead_panes, list) and isinstance(dead_incarnation, str)
            dispatch_state: dict[str, bool] = {"sent": False, "confirmed_refused": False, "receipt_error": False}

            def _on_before_dispatch() -> bool:
                try:
                    store.mark_detail(worktree_id, head_id, resume_epoch, detail="retire-dispatched")
                except receipt_error_cls:
                    dispatch_state["receipt_error"] = True
                    return False
                dispatch_state["sent"] = True
                return True

            def _on_confirmed_refused() -> None:
                dispatch_state["confirmed_refused"] = True

            with retirement_marker(yaml_path if isinstance(yaml_path, Path) else Path(yaml_path)):
                retired, retire_reason = retire_fn(
                    worktree_id,
                    expected_incarnation=dead_incarnation,
                    expected_pane_ids=frozenset(str(p) for p in dead_panes),
                    observe_mux=observe_mux,
                    kill_pane=kill_pane,
                    namespace_verified=True,
                    on_before_dispatch=_on_before_dispatch,
                    on_confirmed_refused=_on_confirmed_refused,
                )
            if not retired:
                if dispatch_state["receipt_error"]:
                    store.release_if_detail(
                        worktree_id, head_id, resume_epoch, expected_detail="pre-retire-reserved",
                    )
                    return None, recheck, None, {
                        **recheck, "ok": False, "restored": False, "dry_run": False,
                        "resume_epoch": resume_epoch, "reason": "receipt_store_unavailable",
                    }
                if not dispatch_state["sent"]:
                    store.release_if_detail(
                        worktree_id, head_id, resume_epoch, expected_detail="pre-retire-reserved",
                    )
                elif dispatch_state["confirmed_refused"]:
                    store.release_if_detail(
                        worktree_id, head_id, resume_epoch, expected_detail="retire-dispatched",
                    )
                else:
                    try:
                        store.mark_detail(worktree_id, head_id, resume_epoch, detail="retire-uncertain")
                    except receipt_error_cls:
                        pass
                return None, recheck, None, {
                    **recheck, "ok": False, "restored": False, "dry_run": False,
                    "resume_epoch": resume_epoch,
                    "reason": f"dead_pane_retire_failed:{retire_reason}",
                }
            try:
                store.mark_detail(worktree_id, head_id, resume_epoch, detail="launch-dispatched")
            except receipt_error_cls:
                return None, recheck, None, {
                    **recheck, "ok": False, "restored": False, "dry_run": False,
                    "resume_epoch": resume_epoch, "reason": "receipt_store_unavailable",
                }
        return fresh, recheck, prepared, None
    finally:
        guard_cm.__exit__(None, None, None)
