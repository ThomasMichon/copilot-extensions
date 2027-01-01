"""Fail-closed Windows PSMux dead-pane occupancy inspection and same-head recovery.

When a Windows PSMux session (``wt-<worktree-id>``) remains present under
``remain-on-exit failed`` with only positively dead pane(s) and no live CLI,
Bridge, checkout-process, or attached-client incumbent, ordinary ``embody``
presence checks would otherwise treat the name as a live incumbent and report
``reuse`` without starting a process.

Safety invariants:
- Never disturbs any live pane, attached client, live native CLI, bound Copilot,
  live Bridge owner, or surviving non-Copilot process using the checkout.
- Fails closed on any unknown, unavailable, malformed, or empty pane observation.
- Fails closed on any unresolved launch seed (unclaimed or ``handoff_id`` set,
  never inferring terminal disposition from file age/mtime); only absent seed
  state or an explicit qualified terminal disposition (``finished: true`` or
  superseded ``pending_seed_revision > seed.revision``) passes.
- Targets only exact ``<session_name>:<pane_id>`` pairs after re-verifying server
  incarnation, pane set, deadness, and zero clients immediately before each kill,
  and confirms ``obs.status == "absent"`` before admitting a replacement spawn.
"""

from __future__ import annotations

from collections.abc import Callable
import contextvars
from dataclasses import dataclass
import inspect
import platform
import re
import socket
import sys
import time
from pathlib import Path
from typing import Any, Literal
from uuid import UUID

from agent_remote_driver.mux_observation import (
    _data_dir as _driver_psmux_data_dir,
    _namespace as _driver_psmux_namespace,
    observe_psmux,
    observe_psmux_many,
)
from agent_remote_driver.mux_observation_types import Observation, Pane

from . import (
    launch_seed_exec,
    launch_seed_state,
    locks,
    managed_mux_registry,
    procs,
    psmux_restore_store,
    reap_audit,
    reclaim,
    sessions,
    tracking,
    windows_process_census,
    windows_worktree_mux,
)
from .dead_pane_args import (
    CheckoutCensusSnapshot as CheckoutCensusSnapshot,
    RetirementMarkerError as RetirementMarkerError,
    already_attempted_result as already_attempted_result,
    capture_checkout_census as capture_checkout_census,
    check_checkout_occupancy_at_admission as check_checkout_occupancy_at_admission,
    check_detached_historical_sessions as check_detached_historical_sessions,
    check_other_namespace_conflict as check_other_namespace_conflict,
    check_prepared_native_arguments as check_prepared_native_arguments,
    check_target_session_owners as check_target_session_owners,
    check_worktree_bridge_claims as check_worktree_bridge_claims,
    embody_dead_pane_target_matches as embody_dead_pane_target_matches,
    observe_occupancy_with_retirement_guard as observe_occupancy_with_retirement_guard,
    retirement_in_progress as retirement_in_progress,
    retirement_marker as retirement_marker,
    retirement_state as retirement_state,
    retire_for_embody as _retire_for_embody_impl,
    snapshot_session_state_mtime_ns as snapshot_session_state_mtime_ns,
    snapshot_worktree_bridge_revision as snapshot_worktree_bridge_revision,
    supports_automatic_restore as supports_automatic_restore,
    worktree_bridge_claim_guard as worktree_bridge_claim_guard,
)
from .session_end_helpers import parse_psmux_major_minor
from .session_liveness import session_liveness

OccupancyStatus = Literal["absent", "live", "all-dead", "unknown", "not-applicable"]
_INCARNATION_RE = re.compile(r"^\$[0-9]{1,20}:[0-9]{1,20}$")
_PANE_ID_RE = re.compile(r"^%[0-9]{1,20}$")
_SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,160}$")
_LAST_TCP_BYTES_SENT: contextvars.ContextVar[bool] = contextvars.ContextVar("dead_pane_last_tcp_bytes_sent", default=True)


@dataclass(frozen=True)
class PaneOccupancy:
    status: OccupancyStatus
    reason: str = ""
    incarnation: str = ""
    clients: int | None = None
    panes: tuple[Pane, ...] = ()

    @property
    def pane_ids(self) -> tuple[str, ...]:
        return tuple(pane.pane_id for pane in self.panes)


def _canonical_uuid(value: str | None) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        return str(UUID(value)) == value
    except (ValueError, TypeError, AttributeError):
        return False


def _valid_incarnation(value: str) -> bool:
    return isinstance(value, str) and bool(_INCARNATION_RE.fullmatch(value))


def classify_observation(observed: Observation) -> PaneOccupancy:
    """Classify one native PSMux observation without guessing on missing fields."""
    if observed.status == "absent":
        return PaneOccupancy(status="absent")
    if observed.status != "present":
        return PaneOccupancy(
            status="unknown",
            reason=observed.reason or "mux-observation-unavailable",
        )
    if not observed.panes:
        return PaneOccupancy(
            status="unknown",
            reason="empty-pane-observation",
            incarnation=observed.incarnation,
            clients=observed.clients,
        )
    pane_ids = [pane.pane_id for pane in observed.panes]
    if (
        not _valid_incarnation(observed.incarnation)
        or len(set(pane_ids)) != len(pane_ids)
        or any(not _PANE_ID_RE.fullmatch(pane_id) for pane_id in pane_ids)
    ):
        return PaneOccupancy(
            status="unknown",
            reason="unverified-pane-identity",
            incarnation=observed.incarnation,
            clients=observed.clients,
            panes=observed.panes,
        )
    if any(not pane.dead for pane in observed.panes):
        return PaneOccupancy(
            status="live",
            incarnation=observed.incarnation,
            clients=observed.clients,
            panes=observed.panes,
        )
    return PaneOccupancy(
        status="all-dead",
        incarnation=observed.incarnation,
        clients=observed.clients,
        panes=observed.panes,
    )


def _call_observe_mux(
    observe_mux: Callable[..., Observation],
    session_name: str,
    *,
    timeout: float,
) -> Observation:
    try:
        params = inspect.signature(observe_mux).parameters
    except (TypeError, ValueError):
        return observe_mux(session_name)
    if "timeout" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return observe_mux(session_name, timeout=timeout)
    return observe_mux(session_name)


def inspect_windows_psmux_occupancy(
    worktree_id: str,
    *,
    observe_mux: Callable[..., Observation] | None = None,
    timeout: float = 2.0,
    namespace: str | None = None,
) -> PaneOccupancy:
    """Observe exact Windows PSMux session pane liveness (fail-closed)."""
    if observe_mux is None and platform.system() != "Windows":
        return PaneOccupancy(status="not-applicable")
    bounded = min(float(timeout), 5.0)
    if bounded <= 0:
        return PaneOccupancy(status="unknown", reason="retire-deadline-exceeded")
    session_name = sessions.mux_session_name(worktree_id)
    try:
        if observe_mux is not None:
            observed = _call_observe_mux(observe_mux, session_name, timeout=bounded)
        elif namespace is not None:
            observed = observe_psmux(session_name, timeout=bounded, namespace=namespace)
        else:
            observed = observe_psmux_many([session_name], timeout=bounded).get(
                session_name, Observation("unknown", "mux-observation-unavailable"),
            )
    except Exception:
        return PaneOccupancy(status="unknown", reason="mux-observation-unavailable")
    return classify_observation(observed)


def _observe_panes_with_pid(
    session_name: str, *, timeout: float = 2.0, namespace: str | None = None, deadline: float | None = None,
) -> Observation:
    if deadline is not None:
        rem = deadline - time.monotonic()
        if rem <= 0: raise TimeoutError("dead-pane-pid-deadline-exceeded")
        bounded = min(rem, 2.0)
    else:
        bounded = min(max(timeout, 0.2), 5.0)
    if namespace is not None: return observe_psmux(session_name, timeout=bounded, namespace=namespace, with_pid=True)
    return observe_psmux(session_name, timeout=bounded, with_pid=True)


def _pane_pid_running(pid: int) -> bool:
    """Return True if ``pid`` is still running or unprovably dead (fail-closed).

    On Windows, PSMux retains an open process handle to an exited pane child
    while ``remain-on-exit`` keeps the dead pane visible, so ``OpenProcess``
    alone succeeds even after exit. Check ``GetExitCodeProcess == STILL_ACTIVE``
    to distinguish a truly running process from a retained exited handle.
    """
    if pid <= 0:
        return False
    if sys.platform != "win32":
        return bool(locks.pid_alive(pid))
    try:
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        ERROR_INVALID_PARAMETER = 87
        STILL_ACTIVE = 259
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL
        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return bool(ctypes.get_last_error() != ERROR_INVALID_PARAMETER)
        try:
            code = wintypes.DWORD(0)
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return True
            return bool(code.value == STILL_ACTIVE)
        finally:
            k32.CloseHandle(handle)
    except (OSError, ctypes.ArgumentError):
        return True


def verify_dead_pane_pids(
    session_name: str,
    occupancy: PaneOccupancy,
    *,
    observe_with_pid: Callable[[str], Observation] | None = None,
    namespace: str | None = None,
    deadline: float | None = None,
) -> str | None:
    """Require a PID-aware read of the exact same incarnation/pane set before retirement."""
    if occupancy.status != "all-dead" or not _valid_incarnation(occupancy.incarnation) or not occupancy.panes:
        return "unverified-dead-pane-identity"
    if deadline is not None and time.monotonic() >= deadline:
        return "pane-pid-unverified"
    try:
        pid_obs = (
            observe_with_pid(session_name)
            if observe_with_pid is not None
            else _observe_panes_with_pid(session_name, namespace=namespace, deadline=deadline)
        )
    except Exception:
        return "pane-pid-unverified"
    pid_occ = classify_observation(pid_obs)
    if pid_occ.status == "live":
        return "live-pane-present"
    if pid_occ.status != "all-dead":
        return "pane-pid-unverified"
    if pid_occ.incarnation != occupancy.incarnation or set(pid_occ.pane_ids) != set(occupancy.pane_ids):
        return "pane-pid-identity-changed"
    if pid_occ.clients is None:
        return "pane-clients-unknown"
    if pid_occ.clients > 0:
        return "attached-client-present"
    for pane in pid_occ.panes:
        if not isinstance(pane.pid, int) or pane.pid <= 0:
            return "pane-pid-unverified"
        if _pane_pid_running(pane.pid):
            return "pane-process-alive"
    return None


def verify_mux_incarnation_provenance(
    record: tracking.WorktreeRecord,
    occupancy: PaneOccupancy,
) -> str | None:
    """Require trusted worktree-to-mux incarnation provenance before dead-pane retirement."""
    session_name = sessions.mux_session_name(record.worktree_id)
    if not _valid_incarnation(occupancy.incarnation):
        return "unverified-mux-provenance"
    try:
        saved = psmux_restore_store.load_last_live(record.worktree_id, project=record.repo)
    except Exception:
        saved = None
    if isinstance(saved, dict):
        saved_nonce = str(saved.get("creation_nonce") or "")
        if (
            saved.get("mux_session") == session_name
            and saved.get("session_incarnation") == occupancy.incarnation
            and (not saved_nonce or not getattr(record, "creation_nonce", "") or saved_nonce == record.creation_nonce)
        ):
            return None
    try:
        mapping = managed_mux_registry.live_mapping_for_session(session_name)
    except Exception:
        mapping = None
    if isinstance(mapping, dict):
        if (
            mapping.get("worktree_id") == record.worktree_id
            and (not record.repo or mapping.get("project") == record.repo)
            and mapping.get("session_incarnation") == occupancy.incarnation
        ):
            return None
    return "unverified-mux-provenance"


def _default_creation_binary_check() -> str | None:
    """Passively verify a 3.4.0+ local Windows PSMux creation path before retirement."""
    if platform.system() != "Windows":
        return None
    if windows_worktree_mux.ssh_caller():
        return "mux-creation-ssh-route-unverified"
    from agent_remote_driver.windows_mux_version import require_creation_binary

    try:
        require_creation_binary("psmux")
    except Exception:
        return "mux-creation-binary-unsupported"
    return None


def _read_psmux_rendezvous(
    session_name: str,
    *,
    namespace: str | None = None,
) -> tuple[Path, Path, bytes, bytes, int, str] | None:
    if namespace is None and _driver_psmux_namespace():
        return None
    try:
        root = _driver_psmux_data_dir()
        effective_ns = namespace if namespace is not None else _driver_psmux_namespace()
        base = f"{effective_ns}__{session_name}" if effective_ns else session_name
        port_path = root / f"{base}.port"
        key_path = root / f"{base}.key"
        port_raw = port_path.read_bytes()
        key_raw = key_path.read_bytes()
    except (OSError, ValueError):
        return None
    if not port_raw or len(port_raw) > 4096 or not key_raw or len(key_raw) > 4096:
        return None
    port_text = port_raw.decode("ascii", errors="ignore").strip()
    key = key_raw.decode("utf-8", errors="ignore").strip()
    if not port_text.isdecimal() or not 0 < int(port_text) < 65536 or not key or any(c in key for c in "\r\n\0"):
        return None
    return port_path, key_path, port_raw, key_raw, int(port_text), key


def _verify_rendezvous_endpoint(
    session_name: str,
    *,
    expected_incarnation: str,
    namespace: str | None = None,
    deadline: float | None = None,
) -> tuple[int, str, str | None]:
    """Read `.port`/`.key` ONCE and verify matching incarnation + PSMux 3.4+ on that endpoint."""
    if not _valid_incarnation(expected_incarnation):
        return 0, "", "mux-server-version-unsupported"
    rendezvous = _read_psmux_rendezvous(session_name, namespace=namespace)
    if rendezvous is None:
        return 0, "", "mux-server-version-unsupported"
    port_path, key_path, port_raw, key_raw, port, key = rendezvous
    eff_deadline = deadline if deadline is not None else (time.monotonic() + 2.0)
    identity_body = _tcp_exchange(
        port, key,
        "display-message -p '#{session_name}\t#{session_id}:#{session_created}\t#{version}'",
        deadline=eff_deadline,
    )
    if identity_body is None:
        return 0, "", "mux-server-version-unsupported"
    lines = [line for line in identity_body.splitlines() if line]
    if len(lines) != 1:
        return 0, "", "mux-server-version-unsupported"
    parts = lines[0].split("\t")
    if len(parts) != 3 or parts[0] != session_name or parts[1] != expected_incarnation:
        return 0, "", "mux-server-identity-mismatch"
    parsed_version = parse_psmux_major_minor(parts[2])
    if parsed_version is None or parsed_version < (3, 4):
        return 0, "", "mux-server-version-unsupported"
    try:
        if port_path.read_bytes() != port_raw or key_path.read_bytes() != key_raw:
            return 0, "", "mux-server-identity-mismatch"
    except OSError:
        return 0, "", "mux-server-version-unsupported"
    return port, key, None


def verify_running_server_version(
    session_name: str, *, expected_incarnation: str, namespace: str | None = None, deadline: float | None = None,
) -> str | None:
    _port, _key, err = _verify_rendezvous_endpoint(session_name, expected_incarnation=expected_incarnation, namespace=namespace, deadline=deadline)
    return err


def _associated_unreadable_process_blocker(
    worktree_path: str,
    *,
    worktree_id: str,
) -> str | None:
    """On Windows, refuse if a worktree-associated process has an unreadable CWD."""
    if platform.system() != "Windows":
        return None
    import os

    norm_path = os.path.normcase(os.path.abspath(worktree_path))
    wt_token = worktree_id.casefold()
    self_pid = os.getpid()
    ancestors: set[int] = {self_pid}
    cur: int | None = self_pid
    for _ in range(16):
        nxt = procs.parent_pid(cur) if cur else None
        if not nxt or nxt in ancestors:
            break
        ancestors.add(nxt)
        cur = nxt
    try:
        k32 = procs._win_kernel32()
        pids = procs._win_enum_pids(strict=True)
    except OSError:
        return "checkout-process-unverified"
    for pid in pids:
        if pid in ancestors:
            continue
        cmd = (windows_process_census.command_line(pid) or "").casefold()
        if not cmd:
            continue
        if wt_token not in cmd and norm_path.casefold() not in cmd:
            continue
        cwd, _exe = procs._win_read_cwd(k32, pid)
        if not cwd:
            if not _pane_pid_running(pid):
                continue
            return f"associated process {pid} has an unreadable working directory"
        if procs._is_under(cwd, norm_path):
            return f"associated process {pid} still uses checkout"
    return None


def embody_mux_occupancy(
    worktree_id: str,
    *,
    observe_mux: Callable[[str], Observation] | None = None,
) -> PaneOccupancy:
    """Return mux occupancy for ``embody`` (POSIX falls back to ``has_mux_session``)."""
    if observe_mux is None and platform.system() != "Windows":
        return PaneOccupancy(status="live" if sessions.has_mux_session(worktree_id) else "absent")
    return inspect_windows_psmux_occupancy(worktree_id, observe_mux=observe_mux)


def _default_bound_copilots(worktree_id: str, worktree_path: str, session_ids: list[str] | None = None) -> list[dict[str, Any]]:
    from . import psmux_restore_store
    return psmux_restore_store.strict_bound_copilots_for_worktree(worktree_id, worktree_path, session_ids=session_ids)


def _default_bridge_worktrees() -> set[str]: return reclaim.live_bridge_worktrees(strict=True)
def _default_checkout_blocker(worktree_path: str) -> str | None: return procs.checkout_retirement_blocker(worktree_path)
_ORIGINAL_DEFAULT_CHECKOUT_BLOCKER = _default_checkout_blocker


def check_unresolved_launch_seed(
    record: tracking.WorktreeRecord,
    yaml_path: Path,
) -> str | None:
    """Fail closed on any unresolved launch seed; never infer terminal state from age."""
    if getattr(record, "pending_seed", None):
        return "unresolved-launch-seed"
    try:
        staged = launch_seed_state.peek(yaml_path, read_only=True)
    except (OSError, ValueError):
        return "launch-seed-unverified"
    if staged is not None:
        return "unresolved-launch-seed"
    return None


def check_dead_pane_recovery_safety(
    record: tracking.WorktreeRecord,
    *,
    yaml_path: Path,
    resume_target: str | None,
    occupancy: PaneOccupancy,
    check_liveness: Callable[[str], str] | None = None,
    has_conversation: Callable[[str], bool] | None = None,
    find_bound_copilots: Callable[..., list[dict[str, Any]]] | None = None,
    find_bridge_worktrees: Callable[[], set[str]] | None = None,
    checkout_blocker: Callable[[str], str | None] | None = None,
    observe_with_pid: Callable[[str], Observation] | None = None,
    check_provenance: Callable[[tracking.WorktreeRecord, PaneOccupancy], str | None] | None = None,
    check_creation_binary: Callable[[], str | None] | None = None,
    check_namespace_conflict: Callable[[str], str | None] | None = None,
    check_server_version: Callable[[str, str], str | None] | None = None,
    namespace: str | None = None,
    fast_fenced: bool = False,
    preflight_session_dir_mtime_ns: int | None = None,
    preflight_bridge_revision: int | None = None,
    preflight_state: dict[str, Any] | None = None,
    deadline: float | None = None,
) -> str | None:
    """Return ``None`` only when retiring a dead occupying PSMux pane is strictly safe."""
    liveness_fn = check_liveness if check_liveness is not None else session_liveness
    has_conv_fn = has_conversation if has_conversation is not None else sessions.session_has_conversation_data
    bound_fn = find_bound_copilots
    bridge_fn = find_bridge_worktrees if find_bridge_worktrees is not None else _default_bridge_worktrees
    prov_fn = check_provenance if check_provenance is not None else verify_mux_incarnation_provenance
    creation_fn = check_creation_binary if check_creation_binary is not None else _default_creation_binary_check
    if not fast_fenced and preflight_state is not None:
        preflight_state["mtime_ns"] = snapshot_session_state_mtime_ns()
        preflight_state["bridge_rev"] = snapshot_worktree_bridge_revision(record.worktree_id)
    if occupancy.status == "live":
        return "live-pane-present"
    if occupancy.status != "all-dead":
        return occupancy.reason or "pane-liveness-unknown"
    if not _valid_incarnation(occupancy.incarnation) or not occupancy.panes:
        return "unverified-dead-pane-identity"
    if len(occupancy.panes) != 1:
        return "multi-pane-session-unsupported"
    if occupancy.clients is None:
        return "pane-clients-unknown"
    if occupancy.clients > 0:
        return "attached-client-present"
    if namespace is None and _driver_psmux_namespace():
        return "named-namespace-unscoped"
    session_name = sessions.mux_session_name(record.worktree_id)
    if not fast_fenced:
        if check_namespace_conflict is not None:
            if ns_reason := check_namespace_conflict(session_name):
                return ns_reason
        elif namespace is None and observe_with_pid is None:
            if ns_reason := check_other_namespace_conflict(session_name):
                return ns_reason
    if creation_reason := creation_fn():
        return creation_reason
    if check_server_version is not None:
        if ver_reason := check_server_version(session_name, occupancy.incarnation):
            return ver_reason
    elif observe_with_pid is None and platform.system() == "Windows":
        if ver_reason := verify_running_server_version(
            session_name, expected_incarnation=occupancy.incarnation, namespace=namespace, deadline=deadline,
        ):
            return ver_reason
    if prov_reason := prov_fn(record, occupancy):
        return prov_reason
    if launch_seed_exec._native_status_refused(record, None):
        return "ineligible-worktree-status"
    if getattr(record, "pending_handoffs", None):
        return "pending-handoff"
    if seed_reason := check_unresolved_launch_seed(record, yaml_path):
        return seed_reason
    retained_head = getattr(record, "resolved_head_session", None)
    if not _canonical_uuid(resume_target) or resume_target != retained_head:
        return "no-retained-canonical-head"
    assert resume_target is not None
    if not has_conv_fn(resume_target):
        return "missing-native-conversation"
    liveness = liveness_fn(resume_target)
    if liveness == "live":
        return "live-native-head"
    if liveness != "dead":
        return "head-liveness-unverified"
    for pane in occupancy.panes:
        if isinstance(pane.pid, int) and pane.pid > 0 and _pane_pid_running(pane.pid):
            return "pane-process-alive"
    if pid_reason := verify_dead_pane_pids(
        session_name,
        occupancy,
        observe_with_pid=observe_with_pid,
        namespace=namespace,
        deadline=deadline,
    ):
        return pid_reason
    if detached_err := check_detached_historical_sessions(record, resume_target):
        return detached_err
    if fast_fenced:
        if bound_fn is not None and bound_fn is not _default_bound_copilots:
            try:
                if bound_fn(record.worktree_id, record.worktree_path):
                    return "active-copilot-owner"
            except Exception:
                return "process-owner-unverified"
        if find_bridge_worktrees is not None and find_bridge_worktrees is not _default_bridge_worktrees:
            try:
                if record.worktree_id in bridge_fn():
                    return "active-bridge-owner"
            except Exception:
                return "bridge-owner-unverified"
        eff_mtime = preflight_session_dir_mtime_ns if preflight_session_dir_mtime_ns is not None else (preflight_state.get("mtime_ns") if preflight_state else None)
        eff_brev = preflight_bridge_revision if preflight_bridge_revision is not None else (preflight_state.get("bridge_rev") if preflight_state else None)
        if owner_err := check_target_session_owners(
            record, resume_target, check_liveness=liveness_fn,
            preflight_session_dir_mtime_ns=eff_mtime,
            preflight_bridge_revision=eff_brev,
        ):
            return owner_err
        worktree_path = getattr(record, "worktree_path", "")
        if occ_err := check_checkout_occupancy_at_admission(
            worktree_path, worktree_id=record.worktree_id, checkout_blocker=checkout_blocker,
            preflight_census=(preflight_state.get("census") if preflight_state else None),
            deadline=deadline,
        ):
            return occ_err
        return None
    registered_sids = [
        item.session_id for item in (getattr(record, "sessions", None) or ()) if item.session_id
    ]
    try:
        if bound_fn is None or bound_fn is _default_bound_copilots:
            bound = _default_bound_copilots(
                record.worktree_id, record.worktree_path, session_ids=registered_sids or None,
            )
        else:
            bound = bound_fn(record.worktree_id, record.worktree_path)
    except Exception:
        return "process-owner-unverified"
    if bound:
        return "active-copilot-owner"
    try:
        bridge_live = bridge_fn()
    except Exception:
        return "bridge-owner-unverified"
    if record.worktree_id in bridge_live:
        return "active-bridge-owner"
    if claim_err := check_worktree_bridge_claims(record.worktree_id):
        return claim_err
    worktree_path = getattr(record, "worktree_path", "")
    if not worktree_path or not Path(worktree_path).is_dir():
        return "missing-worktree-path"
    census, census_err = capture_checkout_census(
        worktree_path, worktree_id=record.worktree_id, checkout_blocker=checkout_blocker,
    )
    if census_err is not None:
        return census_err
    if preflight_state is not None:
        preflight_state["census"] = census
        preflight_state["at"] = time.monotonic()
    return None


def _tcp_exchange(
    port: int,
    key: str,
    command: str,
    *,
    timeout: float = 2.0,
    deadline: float | None = None,
) -> str | None:
    """Send one authenticated command to a verified PSMux server under one monotonic deadline."""
    _LAST_TCP_BYTES_SENT.set(False)
    eff_deadline = deadline if deadline is not None else (time.monotonic() + max(0.1, float(timeout)))
    scheme = "AU" + "TH "
    payload = (scheme + key + "\n" + command + "\n").encode("utf-8")
    try:
        remaining = eff_deadline - time.monotonic()
        if remaining <= 0:
            return None
        with socket.create_connection(("127.0.0.1", port), timeout=remaining) as stream:
            remaining = eff_deadline - time.monotonic()
            if remaining <= 0:
                return None
            stream.settimeout(remaining)
            _LAST_TCP_BYTES_SENT.set(True)
            stream.sendall(payload)
            chunks = bytearray()
            while len(chunks) < 65536:
                remaining = eff_deadline - time.monotonic()
                if remaining <= 0:
                    return None
                stream.settimeout(remaining)
                block = stream.recv(4096)
                if not block:
                    break
                chunks.extend(block)
    except OSError:
        return None
    ack, sep, body = chunks.partition(b"\n")
    if not sep or ack.removesuffix(b"\r") != b"OK":
        return None
    return body.decode("utf-8", errors="replace").replace("\r\n", "\n")


def _default_kill_pane(
    session_name: str,
    pane_id: str,
    *,
    expected_incarnation: str = "",
    sole_pane: bool = True,
    mux: str = "psmux",
    namespace: str | None = None,
    deadline: float | None = None,
    on_before_dispatch: Callable[[], bool] | None = None,
    on_confirmed_refused: Callable[[], None] | None = None,
) -> bool:
    """Atomically retire one verified single-pane dead session on its single verified PSMux 3.4+ TCP endpoint."""
    del mux, sole_pane
    eff_deadline = deadline if deadline is not None else (time.monotonic() + 2.0)
    if (
        not _SESSION_NAME_RE.fullmatch(session_name)
        or not _valid_incarnation(expected_incarnation)
        or not _PANE_ID_RE.fullmatch(pane_id)
    ):
        return False
    port, key, err = _verify_rendezvous_endpoint(
        session_name, expected_incarnation=expected_incarnation,
        namespace=namespace, deadline=eff_deadline,
    )
    if err is not None:
        return False
    orig_opt_reply = _tcp_exchange(
        port, key, f"show-options -p -t {pane_id} -v remain-on-exit", deadline=eff_deadline,
    )
    if orig_opt_reply is None or "ERROR:" in orig_opt_reply:
        return False
    orig_opt = orig_opt_reply.strip()
    if on_before_dispatch is not None and not on_before_dispatch():
        return False
    lhs = "#{session_name}|#{session_id}:#{session_created}|#{session_windows}|#{window_panes}|#{session_attached}|#{pane_dead}"
    guard = f"#{{==:{lhs},{session_name}|{expected_incarnation}|1|1|0|1}}"
    retire_cmd = (
        f'if-shell -t {pane_id} -F "{guard}" '
        f'"set-option -p -t {pane_id} remain-on-exit off ; '
        f'respawn-pane -t {pane_id} \\"cmd.exe /d /c exit 0\\" ; '
        f'display-message -p RETIRED" '
        '"display-message -p REFUSED"'
    )
    _LAST_TCP_BYTES_SENT.set(True)
    retire_reply = _tcp_exchange(port, key, retire_cmd, deadline=eff_deadline)
    if retire_reply is not None and retire_reply.strip() == "RETIRED":
        return True
    if (retire_reply is not None and retire_reply.strip() == "REFUSED") or (
        retire_reply is None and not _LAST_TCP_BYTES_SENT.get()
    ):
        if on_confirmed_refused is not None:
            on_confirmed_refused()
        return False
    if retire_reply is not None and "ERROR:" in retire_reply:
        restore_opt = (
            f"set-option -p -t {pane_id} remain-on-exit {orig_opt}"
            if orig_opt in {"on", "off", "failed"}
            else f"set-option -p -u -t {pane_id} remain-on-exit"
        )
        rollback_cmd = f'if-shell -t {pane_id} -F "{guard}" "{restore_opt}" "display-message -p SKIP"'
        _tcp_exchange(port, key, rollback_cmd, deadline=eff_deadline)
    return False


def retire_dead_psmux_session(
    worktree_id: str,
    *,
    expected_incarnation: str,
    expected_pane_ids: frozenset[str],
    observe_mux: Callable[..., Observation] | None = None,
    kill_pane: Callable[..., bool] | None = None,
    mux: str = "psmux",
    namespace: str | None = None,
    confirm_timeout_s: float = 2.5,
    poll_s: float = 0.05,
    namespace_verified: bool = False,
    on_before_dispatch: Callable[[], bool] | None = None,
    on_confirmed_refused: Callable[[], None] | None = None,
    deadline: float | None = None,
) -> tuple[bool, str]:
    """Re-verify exact single-pane incarnation/deadness/zero-clients and atomically retire it."""
    if namespace is None and observe_mux is None and _driver_psmux_namespace():
        return False, "named-namespace-unscoped"
    if not _valid_incarnation(expected_incarnation) or not expected_pane_ids:
        return False, "unverified-dead-pane-identity"
    if len(expected_pane_ids) != 1:
        return False, "multi-pane-session-unsupported"
    if any(not _PANE_ID_RE.fullmatch(pane_id) for pane_id in expected_pane_ids):
        return False, "unverified-dead-pane-identity"
    session_name = sessions.mux_session_name(worktree_id)
    deadline = deadline if deadline is not None else (time.monotonic() + max(0.05, float(confirm_timeout_s)))
    if not namespace_verified and namespace is None and observe_mux is None:
        rem = deadline - time.monotonic()
        if rem <= 0:
            return False, "retire-deadline-exceeded"
        if ns_reason := check_other_namespace_conflict(session_name, timeout=rem):
            return False, ns_reason
    pane_id = next(iter(expected_pane_ids))

    def _observe() -> PaneOccupancy:
        rem = deadline - time.monotonic()
        if rem <= 0:
            return PaneOccupancy(status="unknown", reason="retire-deadline-exceeded")
        occ = inspect_windows_psmux_occupancy(
            worktree_id, observe_mux=observe_mux, timeout=min(rem, 2.0), namespace=namespace,
        )
        if time.monotonic() > deadline:
            return PaneOccupancy(status="unknown", reason="retire-deadline-exceeded")
        return occ

    current = _observe()
    if current.status == "absent":
        return True, "already-absent"
    if current.status == "live":
        return False, "pane-became-live"
    if current.status != "all-dead":
        return False, current.reason or "pane-liveness-unknown"
    if current.incarnation != expected_incarnation:
        return False, "mux-incarnation-changed"
    if current.clients is None:
        return False, "pane-clients-unknown"
    if current.clients > 0:
        return False, "attached-client-present"
    if set(current.pane_ids) != {pane_id}:
        return False, "mux-panes-changed"
    if kill_pane is None:
        killed = _default_kill_pane(
            session_name, pane_id, expected_incarnation=expected_incarnation,
            sole_pane=True, mux=mux, namespace=namespace, deadline=deadline,
            on_before_dispatch=on_before_dispatch, on_confirmed_refused=on_confirmed_refused,
        )
    else:
        if on_before_dispatch is not None and not on_before_dispatch():
            return False, "kill-pane-failed"
        killed = kill_pane(session_name, pane_id)
    try:
        reap_audit.record(
            "dead-mux-pane", f"{session_name}:{pane_id}",
            reason="same-head-dead-pane-recovery", killed=killed, worktree_id=worktree_id,
        )
    except Exception:
        pass
    if not killed:
        return False, "kill-pane-failed"
    while True:
        after = _observe()
        if after.status == "absent":
            return True, "retired"
        if time.monotonic() >= deadline:
            return False, "post-retire-unconfirmed"
        time.sleep(min(poll_s, max(0.0, deadline - time.monotonic())))


def embody_dead_pane_intent_error(
    wt_id: str, *, make_new: bool, anchor_mode: bool, fresh: bool, seed: object, acquisition: object, extra: object = None,
) -> str | None:
    if make_new or anchor_mode or fresh or seed or acquisition or extra:
        return f"positively dead PSMux pane occupies wt-{wt_id}; automatic dead-pane replacement is restricted to seedless same-head recovery"
    return None


def embody_unknown_occupancy_error(wt_id: str, occupancy: PaneOccupancy) -> str:
    return f"cannot verify Windows PSMux pane liveness for wt-{wt_id} ({occupancy.reason or 'unknown'}); refusing to reuse or replace"


def evaluate_restore_present_mux(
    record: tracking.WorktreeRecord, mux_obs: Observation, *, snapshot: Any,
    checkout_blocker: Callable[[str], str | None] = _default_checkout_blocker,
    observe_with_pid: Callable[[str], Observation] | None = None,
    check_creation_binary: Callable[[], str | None] | None = None,
    namespace: str | None = None, allow_dead_pane_recovery: bool = False, fast_fenced: bool = False,
    preflight_state: dict[str, Any] | None = None, deadline: float | None = None,
) -> tuple[str | None, dict[str, Any]]:
    """Classify a ``present`` PSMux observation for ``restore-mux`` (fail-closed)."""
    occupancy = classify_observation(mux_obs)
    if occupancy.status == "live":
        return "mux_already_live", {}
    if not allow_dead_pane_recovery:
        return "mux_already_live" if occupancy.status == "all-dead" else "mux_observation_unverified", {}
    if occupancy.status != "all-dead" or occupancy.clients is None:
        return "mux_observation_unverified", {}
    if len(occupancy.panes) != 1:
        return "mux_dead_pane_multi_pane_unsupported", {}
    if occupancy.clients > 0:
        return "mux_dead_pane_attached", {}
    if namespace is None and _driver_psmux_namespace():
        return "mux_observation_unverified", {}
    session_name = sessions.mux_session_name(record.worktree_id)
    if not fast_fenced and namespace is None and observe_with_pid is None:
        if check_other_namespace_conflict(session_name) is not None:
            return "mux_observation_unverified", {}
    creation_fn = check_creation_binary if check_creation_binary is not None else _default_creation_binary_check
    if creation_fn() is not None:
        return "mux_creation_binary_unsupported", {}
    if observe_with_pid is None and platform.system() == "Windows":
        if verify_running_server_version(
            session_name, expected_incarnation=occupancy.incarnation, namespace=namespace, deadline=deadline,
        ) is not None:
            return "mux_creation_binary_unsupported", {}
    snap_inc = getattr(snapshot, "session_incarnation", "") if snapshot is not None else ""
    provenance_ok = bool(snap_inc and snap_inc == occupancy.incarnation)
    if not provenance_ok:
        try:
            mapping = managed_mux_registry.live_mapping_for_session(session_name)
        except Exception:
            mapping = None
        if (
            isinstance(mapping, dict)
            and mapping.get("worktree_id") == record.worktree_id
            and (not record.repo or mapping.get("project") == record.repo)
            and mapping.get("session_incarnation") == occupancy.incarnation
        ):
            provenance_ok = True
    if not provenance_ok:
        return "mux_dead_pane_unverified_provenance", {}
    for pane in occupancy.panes:
        if isinstance(pane.pid, int) and pane.pid > 0 and _pane_pid_running(pane.pid):
            return "active_owner_present", {}
    pid_reason = verify_dead_pane_pids(session_name, occupancy, observe_with_pid=observe_with_pid, namespace=namespace, deadline=deadline)
    if pid_reason == "pane-process-alive": return "active_owner_present", {}
    if pid_reason == "attached-client-present": return "mux_dead_pane_attached", {}
    if pid_reason == "live-pane-present": return "mux_already_live", {}
    if pid_reason is not None: return "mux_observation_unverified", {}
    if check_detached_historical_sessions(record, record.resolved_head_session) is not None: return "process_owner_unverified", {}
    if fast_fenced:
        if occ_err := check_checkout_occupancy_at_admission(
            record.worktree_path, worktree_id=record.worktree_id, checkout_blocker=checkout_blocker,
            preflight_census=(preflight_state.get("census") if preflight_state else None),
            deadline=deadline,
        ):
            return ("process_owner_unverified" if "unverified" in occ_err else "active_owner_present"), {}
    else:
        census, census_err = capture_checkout_census(
            record.worktree_path, worktree_id=record.worktree_id, checkout_blocker=checkout_blocker,
        )
        if census_err is not None:
            return ("process_owner_unverified" if "unverified" in census_err else "active_owner_present"), {}
        if preflight_state is not None:
            preflight_state["census"] = census
    return None, {
        "dead_mux_incarnation": occupancy.incarnation,
        "dead_mux_panes": list(occupancy.pane_ids),
    }


def check_embody_occupancy_gate(
    wt_id: str, *, make_new: bool, anchor_mode: bool, fresh: bool, seed: object, acquisition: object, extra: object = None, yaml_path: Path | None = None,
) -> tuple[PaneOccupancy, str | None]:
    occ = observe_occupancy_with_retirement_guard(wt_id, yaml_path=yaml_path)
    if occ.status == "unknown":
        return occ, embody_unknown_occupancy_error(wt_id, occ)
    if occ.status == "all-dead":
        return occ, embody_dead_pane_intent_error(wt_id, make_new=make_new, anchor_mode=anchor_mode, fresh=fresh, seed=seed, acquisition=acquisition, extra=extra)
    return occ, None


def retire_for_embody(
    worktree_id: str, record_path: Path, *, incarnation: str, pane_ids: tuple[str, ...], deadline: float | None = None,
) -> tuple[bool, str]:
    return _retire_for_embody_impl(
        worktree_id, record_path, incarnation=incarnation, pane_ids=pane_ids,
        retire_fn=retire_dead_psmux_session, deadline=deadline,
    )


def prepare_restore_under_admission(
    worktree_id: str, yaml_path: Path, head_id: str, resume_epoch: int, *, store: Any,
    receipt_error_cls: type[Exception], evaluate: Callable[[tracking.WorktreeRecord], dict[str, Any]],
    observe_mux: Callable[..., Observation], kill_pane: Callable[..., bool] | None,
    expected_record: tracking.WorktreeRecord | None = None, expected_dead_incarnation: str | None = None,
    expected_dead_panes: list[str] | None = None, preflight_monotonic: float | None = None,
    prepared: Any | None = None, deadline_box: list[float | None] | None = None,
    hold_stack: Any | None = None, hold_launch_admission: bool = True,
) -> tuple[tracking.WorktreeRecord | None, dict[str, Any], Any | None, dict[str, Any] | None]:
    from . import dead_pane_args

    return dead_pane_args.prepare_restore_under_admission(
        worktree_id, yaml_path, head_id, resume_epoch, store=store, receipt_error_cls=receipt_error_cls,
        evaluate=evaluate, observe_mux=observe_mux, kill_pane=kill_pane, retire_fn=retire_dead_psmux_session,
        expected_record=expected_record, expected_dead_incarnation=expected_dead_incarnation,
        expected_dead_panes=expected_dead_panes, preflight_monotonic=preflight_monotonic, prepared=prepared,
        deadline_box=deadline_box, hold_stack=hold_stack, hold_launch_admission=hold_launch_admission,
    )


