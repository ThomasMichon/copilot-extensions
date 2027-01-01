"""Native Copilot argument validation and cross-namespace conflict checks for dead-pane recovery."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
import json
import os
from pathlib import Path, PureWindowsPath
import re
import tempfile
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
        elif token.startswith("-") and not token.startswith("--") and len(token) > 2 and not sep:
            return "unverified-native-arguments-during-dead-pane-recovery"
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


class RetirementMarkerError(RuntimeError):
    """Raised when the atomic dead-pane retirement visibility marker cannot be published."""


def retirement_marker_path(yaml_path: Path) -> Path:
    return yaml_path.parent / f".{yaml_path.stem}.dead-pane-retire.json"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".retire-", suffix=".tmp", dir=str(path.parent))
    except OSError as exc:
        raise RetirementMarkerError(f"cannot create retirement marker: {exc}") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except OSError as exc:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise RetirementMarkerError(f"cannot publish retirement marker: {exc}") from exc
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def retirement_state(
    yaml_path: Path | None, *, pid_running: Any = None,
) -> tuple[bool, int, str, tuple[str, ...]]:
    """Return ``(active_or_unverified, generation, uncertain_incarnation, uncertain_panes)``."""
    if yaml_path is None:
        return False, 0, "", ()
    marker = retirement_marker_path(yaml_path)
    try:
        raw = marker.read_text(encoding="utf-8")
    except FileNotFoundError:
        return False, 0, "", ()
    except (OSError, UnicodeError):
        return True, -1, "", ()
    try:
        data = json.loads(raw)
    except ValueError:
        return True, -1, "", ()
    if not isinstance(data, dict):
        return True, -1, "", ()
    gen = data.get("generation", 0)
    if type(gen) is not int or gen < 0:
        return True, -1, "", ()
    u_inc = str(data.get("incarnation") or "")
    raw_panes = data.get("panes")
    u_panes = tuple(str(p) for p in raw_panes) if isinstance(raw_panes, list) else ()
    if data.get("active") is False:
        if data.get("uncertain") is True:
            return False, gen, u_inc, u_panes
        return False, gen, "", ()
    pid = data.get("pid")
    started = data.get("started_at")
    if type(pid) is not int or pid <= 0 or not isinstance(started, (int, float)):
        return True, gen, "", ()
    if pid == os.getpid():
        return False, gen, "", ()
    if pid_running is None:
        from . import dead_pane_recovery

        pid_running = dead_pane_recovery._pane_pid_running
    if time.time() - float(started) <= 60.0 and bool(pid_running(pid)):
        return True, gen, u_inc, u_panes
    # Abandoned active marker (sender died or timed out): treat target as uncertain until gone.
    return (not bool(u_inc)), gen, u_inc, u_panes


def retirement_in_progress(yaml_path: Path | None, *, pid_running: Any = None) -> bool:
    """True while another live process is actively retiring a dead pane (or marker is unreadable)."""
    active, _gen, _u_inc, _u_panes = retirement_state(yaml_path, pid_running=pid_running)
    return active


class RetirementOutcome:
    """Mutable outcome handle inside ``retirement_marker`` controlling clear vs uncertain retention."""

    def __init__(self, *, incarnation: str = "", panes: Sequence[str] = ()) -> None:
        self.incarnation = incarnation
        self.panes = [str(p) for p in panes]
        self.resolved = False


@contextmanager
def retirement_marker(
    yaml_path: Path | None,
    *,
    incarnation: str = "",
    panes: Sequence[str] = (),
) -> Iterator[RetirementOutcome]:
    """Atomically advertise in-progress dead-pane retirement; retain uncertain state unless explicitly resolved."""
    outcome = RetirementOutcome(incarnation=incarnation, panes=panes)
    if yaml_path is None:
        yield outcome
        return
    marker = retirement_marker_path(yaml_path)
    prev_gen = 0
    try:
        existing = json.loads(marker.read_text(encoding="utf-8"))
        if isinstance(existing, dict) and type(existing.get("generation")) is int and existing["generation"] >= 0:
            prev_gen = int(existing["generation"])
    except (FileNotFoundError, OSError, UnicodeError, ValueError):
        prev_gen = 0
    next_gen = prev_gen + 1
    _atomic_write_json(
        marker,
        {
            "active": True,
            "generation": next_gen,
            "incarnation": outcome.incarnation,
            "panes": outcome.panes,
            "pid": os.getpid(),
            "started_at": time.time(),
        },
    )
    try:
        yield outcome
    finally:
        payload: dict[str, Any] = {
            "active": False,
            "uncertain": not outcome.resolved,
            "generation": next_gen,
            "pid": os.getpid(),
            "ended_at": time.time(),
        }
        if not outcome.resolved:
            payload["incarnation"] = outcome.incarnation
            payload["panes"] = outcome.panes
        try:
            _atomic_write_json(marker, payload)
        except RetirementMarkerError:
            pass


def _bridge_owner_rev_path(worktree_id: str) -> Path:
    from . import sessions

    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", worktree_id)
    return sessions._session_state_dir() / ".worktree-bridge-owners" / f"{safe}.json"


def record_worktree_bridge_owner_revision(worktree_id: str, session_id: str, pid: int) -> None:
    """Bump the O(1) worktree-scoped Bridge ownership revision whenever ``session-lock write`` claims a worktree."""
    if not worktree_id or not session_id or pid <= 0:
        return
    path = _bridge_owner_rev_path(worktree_id)
    prev = 0
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(existing, dict) and type(existing.get("revision")) is int and existing["revision"] >= 0:
            prev = int(existing["revision"])
    except (FileNotFoundError, OSError, UnicodeError, ValueError):
        prev = 0
    try:
        _atomic_write_json(
            path,
            {"revision": prev + 1, "worktree_id": worktree_id, "session_id": session_id, "pid": pid, "updated_at": time.time()},
        )
    except RetirementMarkerError:
        pass


def snapshot_worktree_bridge_revision(worktree_id: str) -> int | None:
    """Read the O(1) worktree-scoped Bridge ownership revision (0 if absent, None if unreadable)."""
    if not worktree_id:
        return 0
    path = _bridge_owner_rev_path(worktree_id)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return 0
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(data, dict) or type(data.get("revision")) is not int or data["revision"] < 0:
        return None
    return int(data["revision"])


def snapshot_session_state_mtime_ns() -> int | None:
    """Single O(1) ``stat()`` of ``session-state`` dir to detect any new unregistered session/Bridge dir."""
    from . import sessions

    state_dir = sessions._session_state_dir()
    try:
        return int(state_dir.stat().st_mtime_ns)
    except FileNotFoundError:
        return 0
    except OSError:
        return None


def _check_single_bridge_lock(lock_path: Path) -> str | None:
    from . import locks

    try:
        raw = lock_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError):
        return "bridge-owner-unverified"
    try:
        data = json.loads(raw)
    except ValueError:
        return "bridge-owner-unverified"
    if (
        not isinstance(data, dict)
        or type(data.get("pid")) is not int
        or data["pid"] <= 0
        or not isinstance(data.get("worktree_id"), str)
        or not data["worktree_id"]
    ):
        return "bridge-owner-unverified"
    if locks.lock_is_running(data):
        return "active-bridge-owner"
    return None


def check_target_session_owners(
    record: Any,
    head_id: str | None,
    *,
    check_liveness: Any,
    preflight_session_dir_mtime_ns: int | None = None,
    preflight_bridge_revision: int | None = None,
) -> str | None:
    """O(1) target-session ownership + worktree-scoped Bridge revision check safe inside ``.finalize.lock``."""
    from . import sessions

    state_dir = sessions._session_state_dir()
    if preflight_bridge_revision is not None:
        current_rev = snapshot_worktree_bridge_revision(record.worktree_id)
        if current_rev is None or current_rev != preflight_bridge_revision:
            return "owner-evidence-stale-retry-preflight"
    # Also check the latest worktree-scoped Bridge claim's lock directly if present!
    rev_path = _bridge_owner_rev_path(record.worktree_id)
    try:
        rev_data = json.loads(rev_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        rev_data = None
    except (OSError, UnicodeError, ValueError):
        return "bridge-owner-unverified"
    if isinstance(rev_data, dict):
        claimed_sid = rev_data.get("session_id")
        if isinstance(claimed_sid, str) and claimed_sid:
            if err := _check_single_bridge_lock(state_dir / claimed_sid / "bridge.lock"):
                return err
    if preflight_session_dir_mtime_ns is not None:
        current_mtime = snapshot_session_state_mtime_ns()
        if current_mtime is None or current_mtime != preflight_session_dir_mtime_ns:
            return "owner-evidence-stale-retry-preflight"
    seen: set[str] = set()
    for candidate in (head_id, *(item.session_id for item in (getattr(record, "sessions", None) or ()) if item.session_id)):
        if not isinstance(candidate, str) or not candidate or candidate in seen:
            continue
        seen.add(candidate)
        if candidate == head_id or not sessions._is_detached_session(state_dir / candidate):
            state = check_liveness(candidate)
            if state == "live":
                return "active-copilot-owner"
            if state != "dead":
                return "process-owner-unverified"
        if err := _check_single_bridge_lock(state_dir / candidate / "bridge.lock"):
            return err
    return None


def check_checkout_occupancy_at_admission(
    worktree_path: str,
    *,
    worktree_id: str,
    checkout_blocker: Any = None,
) -> str | None:
    """Revalidate actual checkout occupancy at admission (catches existing PIDs that ``cd`` into checkout)."""
    from . import dead_pane_recovery, procs

    blocker_fn = checkout_blocker if checkout_blocker is not None else procs.checkout_retirement_blocker
    try:
        if blocker_fn(worktree_path):
            return "active-checkout-process"
    except Exception:
        return "checkout-process-unverified"
    if checkout_blocker is None or checkout_blocker is procs.checkout_retirement_blocker or checkout_blocker is dead_pane_recovery._default_checkout_blocker:
        assoc = dead_pane_recovery._associated_unreadable_process_blocker(worktree_path, worktree_id=worktree_id)
        if assoc:
            return "checkout-process-unverified" if "unreadable" in assoc or "unverified" in assoc else "active-checkout-process"
    return None


def observe_occupancy_with_retirement_guard(
    wt_id: str,
    *,
    yaml_path: Path | None = None,
    probe_fn: Any = None,
) -> Any:
    """Read-only guard detecting active, overlapping, OR unresolved uncertain dead-pane retirement."""
    from . import dead_pane_recovery

    before_active, before_gen, u_inc, u_panes = retirement_state(yaml_path)
    if before_active:
        return dead_pane_recovery.PaneOccupancy(status="unknown", reason="dead-pane-retirement-in-progress")
    occ = probe_fn(wt_id) if probe_fn is not None else dead_pane_recovery.embody_mux_occupancy(wt_id)
    after_active, after_gen, after_u_inc, after_u_panes = retirement_state(yaml_path)
    if after_active or after_gen != before_gen:
        return dead_pane_recovery.PaneOccupancy(status="unknown", reason="dead-pane-retirement-in-progress")
    eff_inc = after_u_inc or u_inc
    eff_panes = after_u_panes or u_panes
    if eff_inc and occ.status in {"present", "live", "all-dead"}:
        if occ.incarnation == eff_inc and (not eff_panes or bool(set(occ.pane_ids) & set(eff_panes))):
            return dead_pane_recovery.PaneOccupancy(status="unknown", reason="dead-pane-retirement-uncertain")
    return occ


def retire_for_embody(
    worktree_id: str,
    record_path: Path,
    *,
    incarnation: str,
    pane_ids: Sequence[str],
    retire_fn: Any,
) -> tuple[bool, str]:
    """Run ``embody`` dead-pane retirement inside an atomic generation-stamped marker."""
    state: dict[str, bool] = {"sent": False, "refused": False}

    def _on_before() -> bool:
        state["sent"] = True
        return True

    def _on_refused() -> None:
        state["refused"] = True

    try:
        with retirement_marker(record_path, incarnation=incarnation, panes=pane_ids) as outcome:
            retired, reason = retire_fn(
                worktree_id,
                expected_incarnation=incarnation,
                expected_pane_ids=frozenset(str(p) for p in pane_ids),
                namespace_verified=True,
                on_before_dispatch=_on_before,
                on_confirmed_refused=_on_refused,
            )
            outcome.resolved = bool(retired or not state["sent"] or state["refused"])
            return bool(retired), str(reason)
    except RetirementMarkerError:
        return False, "retirement-marker-unavailable"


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
    max_preflight_age_s: float = 5.0,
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
        # Apply staleness cutoff ONLY when reusing preflight dead-pane evidence;
        # absent-mux restores recheck ownership directly at admission.
        if (
            expected_dead_panes
            and preflight_monotonic is not None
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

            try:
                with retirement_marker(
                    yaml_path if isinstance(yaml_path, Path) else Path(yaml_path),
                    incarnation=dead_incarnation,
                    panes=[str(p) for p in dead_panes],
                ) as marker_outcome:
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
                    marker_outcome.resolved = bool(
                        retired or not dispatch_state["sent"] or dispatch_state["confirmed_refused"]
                    )
            except RetirementMarkerError:
                store.release_if_detail(
                    worktree_id, head_id, resume_epoch, expected_detail="pre-retire-reserved",
                )
                return None, recheck, None, {
                    **recheck, "ok": False, "restored": False, "dry_run": False,
                    "resume_epoch": resume_epoch,
                    "reason": "dead_pane_retire_failed:retirement-marker-unavailable",
                }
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
