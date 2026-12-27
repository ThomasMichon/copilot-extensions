"""Fail-closed Windows PSMux post-hibernation same-head restoration.

Detects real Windows sleep/hibernation resume via the kernel's unbiased
``SleepTimeBias`` counter (``NtQuerySystemInformation(3)``, zero subprocesses
and zero elevation), waits past the observed post-resume teardown window, and
durably restores only verified dead same-head worktree sessions whose PSMux
server vanished unexpectedly.

Safety invariants:
- Never takes over or kills a live orphaned CLI head (preserves surviving
  conversations and in-memory scheduled wakes; Bridge keeps reporting
  ``hosting="cli"`` with ``hosting_reason="mux_server_dead"``).
- Never resurrects intentionally stopped (``ended_at`` / ``end_reason`` set),
  never-embodied, paused/held, finalizing/finalized, system, or non-native
  worktrees, or worktrees with pending handoffs or staged seeds.
- Never spawns when PSMux observation, native session liveness, or Bridge lock
  checks are ``unknown``/unavailable (fail closed).
- Uses per-worktree launch fencing and durable atomic receipts keyed by
  ``(worktree_id, head_session_id, resume_epoch)`` so repeated ticks or monitor
  restarts never create duplicate owners or retry uncertain launches.
- Strictly detached mux restoration only -- never opens terminal tabs (#4564).
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any
from uuid import UUID

from agent_remote_driver.mux_creation import is_psmux
from agent_remote_driver.mux_observation import observe_psmux
from agent_remote_driver.mux_observation_types import Observation

from . import (
    activity,
    bridge_acquisition_launch,
    config as cfg,
    embody_resume,
    output,
    reclaim,
    session_driver,
    session_model_state,
    sessions,
    tracking,
    worktree_identity,
)
from .session_liveness import session_liveness

CONTRACT = "agent-worktrees.psmux-hibernate-restore.v1"
_RESTORE_ENV = "AGENT_WORKTREES_PSMUX_RESTORE"
_OFF = frozenset({"0", "false", "no", "off"})
_DEFAULT_SETTLE_DELAY_S = 10.0
_MAX_RECEIPT_ENTRIES = 256
_MAX_SNAPSHOT_AGE_S = 86400.0


def restore_enabled() -> bool:
    """Automatic post-resume restoration killswitch (mirrors pane_reaper)."""
    return (
        os.environ.get(_RESTORE_ENV, "").strip().lower() not in _OFF
        and not (_receipt_dir() / "DISABLED").exists()
    )


def _receipt_dir() -> Path:
    return cfg.install_dir() / "psmux-restore"


def read_windows_sleep_bias() -> int | None:
    """Read cumulative kernel sleep/hibernation ticks (100ns) via NtQuerySystemInformation(3)."""
    if sys.platform != "win32":
        return None
    import ctypes

    class _SystemTimeOfDayInfo(ctypes.Structure):
        _fields_ = [
            ("BootTime", ctypes.c_int64),
            ("CurrentTime", ctypes.c_int64),
            ("TimeZoneBias", ctypes.c_int64),
            ("TimeZoneId", ctypes.c_uint32),
            ("Reserved", ctypes.c_uint32),
            ("BootTimeBias", ctypes.c_int64),
            ("SleepTimeBias", ctypes.c_int64),
        ]

    try:
        info = _SystemTimeOfDayInfo()
        ret_len = ctypes.c_ulong(0)
        ntdll = getattr(ctypes, "windll").ntdll
        status = int(ntdll.NtQuerySystemInformation(
            3, ctypes.byref(info), ctypes.sizeof(info), ctypes.byref(ret_len),
        ))
        if status != 0:
            return None
        bias = int(info.SleepTimeBias)
        return bias if bias >= 0 else None
    except (AttributeError, OSError, ValueError):
        return None


@dataclass(frozen=True)
class LiveMuxSnapshot:
    """Pre-resume proof that a worktree held a live PSMux session."""

    worktree_id: str
    worktree_path: str
    mux_session: str
    head_session_id: str
    head_revision: int
    creation_nonce: str
    observed_at: float


class RestoreReceiptStore:
    """Bounded, atomic per-epoch receipt store preventing duplicate restores."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path

    @property
    def path(self) -> Path:
        return self._path if self._path is not None else _receipt_dir() / "receipts.json"

    @staticmethod
    def key(worktree_id: str, head_session_id: str, resume_epoch: int) -> str:
        return f"{worktree_id}:{head_session_id}:{resume_epoch}"

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            raw = self.path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict) or data.get("version") != 1:
            return {}
        entries = data.get("entries")
        if not isinstance(entries, dict):
            return {}
        return {
            str(k): dict(v)
            for k, v in entries.items()
            if isinstance(k, str) and isinstance(v, dict)
        }

    def get(self, worktree_id: str, head_session_id: str, resume_epoch: int) -> dict[str, Any] | None:
        return self._load().get(self.key(worktree_id, head_session_id, resume_epoch))

    def record(
        self,
        worktree_id: str,
        head_session_id: str,
        resume_epoch: int,
        *,
        state: str,
        detail: str = "",
    ) -> dict[str, Any]:
        entries = self._load()
        entry_key = self.key(worktree_id, head_session_id, resume_epoch)
        entry: dict[str, Any] = {
            "worktree_id": worktree_id,
            "head_session_id": head_session_id,
            "resume_epoch": resume_epoch,
            "state": state,
            "detail": detail,
            "updated_at": time.time(),
        }
        entries[entry_key] = entry
        if len(entries) > _MAX_RECEIPT_ENTRIES:
            ordered = sorted(
                entries.items(),
                key=lambda item: float(item[1].get("updated_at") or 0.0),
                reverse=True,
            )
            entries = dict(ordered[:_MAX_RECEIPT_ENTRIES])
        target = self.path
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(
            prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                json.dump({"version": 1, "entries": entries}, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return entry


def _canonical_uuid(value: str | None) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        return str(UUID(value)) == value
    except (ValueError, TypeError, AttributeError):
        return False


def _default_observe_mux(mux_session: str) -> Observation:
    return observe_psmux(mux_session, timeout=1.5)


def _default_bound_copilots(worktree_id: str, worktree_path: str) -> list[dict[str, Any]]:
    table = reclaim.build_process_table()
    if not table:
        # Fail closed when process enumeration is unavailable.
        raise OSError("process table unavailable")
    return reclaim.resolve_bound_copilots(
        worktree_id=worktree_id, worktree_path=worktree_path, table=table,
    )


def _default_live_bridge_worktrees() -> set[str]:
    return reclaim.live_bridge_worktrees(strict=True)


def evaluate_worktree_for_restore(
    record: tracking.WorktreeRecord,
    *,
    snapshot: LiveMuxSnapshot | None = None,
    managed_mux_live: bool = False,
    observe_mux: Callable[[str], Observation] = _default_observe_mux,
    check_liveness: Callable[[str], str] = session_liveness,
    has_conversation: Callable[[str], bool] = sessions.session_has_conversation_data,
    find_bound_copilots: Callable[[str, str], list[dict[str, Any]]] = _default_bound_copilots,
    find_bridge_worktrees: Callable[[], set[str]] = _default_live_bridge_worktrees,
) -> dict[str, Any]:
    """Fail-closed eligibility decision for restoring one worktree's PSMux session."""
    mux_session = sessions.mux_session_name(record.worktree_id)
    base: dict[str, Any] = {
        "contract": CONTRACT,
        "worktree_id": record.worktree_id,
        "mux_session": mux_session,
        "eligible": False,
        "head_session_id": record.resolved_head_session,
    }
    if record.status != "active" or record.completed_at:
        return {**base, "reason": "terminal_worktree"}
    if record.kind in tracking.MANAGED_KINDS:
        return {**base, "reason": "managed_kind_excluded"}
    if record.paused:
        return {**base, "reason": "paused_hold"}
    if record.pending_handoffs:
        return {**base, "reason": "pending_handoff"}
    if record.pending_seed:
        return {**base, "reason": "pending_seed"}
    if (
        record.execution_leg_opaque
        or record.session_backend_opaque
        or tracking.derive_execution_leg(record) is not None
    ):
        return {**base, "reason": "non_native_execution"}
    if not record.worktree_path or not Path(record.worktree_path).is_dir():
        return {**base, "reason": "missing_worktree_path"}

    head_id = record.resolved_head_session
    if not _canonical_uuid(head_id):
        return {**base, "reason": "no_canonical_native_head"}
    assert head_id is not None

    if snapshot is not None:
        if snapshot.creation_nonce and record.creation_nonce != snapshot.creation_nonce:
            return {**base, "reason": "worktree_incarnation_changed"}
        if snapshot.head_session_id != head_id or snapshot.head_revision != record.head_revision:
            return {**base, "reason": "head_changed"}

    prior_live_proof = bool(
        snapshot is not None or record.mux_live is True or managed_mux_live
    )
    if not prior_live_proof:
        return {**base, "reason": "no_prior_live_mux_proof"}

    entry = record.session_entry(head_id)
    if entry is None or entry.state != "active" or entry.ended_at is not None:
        return {**base, "reason": "inactive_or_ended_head"}
    latest = max(entry.activations, key=lambda item: item.ordinal, default=None)
    if latest is not None and (latest.ended_at is not None or latest.end_reason is not None):
        return {**base, "reason": "ended_native_activation"}

    if not has_conversation(head_id):
        return {**base, "reason": "missing_native_conversation"}

    try:
        mux_obs = observe_mux(mux_session)
    except Exception:
        return {**base, "reason": "mux_observation_unverified"}
    if mux_obs.status == "present":
        return {**base, "reason": "mux_already_live"}
    if mux_obs.status != "absent":
        return {**base, "reason": "mux_observation_unverified"}

    liveness = check_liveness(head_id)
    if liveness == "live":
        return {**base, "reason": "live_orphaned_cli_head"}
    if liveness != "dead":
        return {**base, "reason": "head_liveness_unverified"}

    try:
        bound = find_bound_copilots(record.worktree_id, record.worktree_path)
    except Exception:
        return {**base, "reason": "process_owner_unverified"}
    if bound:
        return {**base, "reason": "active_owner_present"}

    try:
        bridge_live = find_bridge_worktrees()
    except Exception:
        return {**base, "reason": "bridge_owner_unverified"}
    if record.worktree_id in bridge_live:
        return {**base, "reason": "active_bridge_owner_present"}

    return {
        **base,
        "eligible": True,
        "reason": "qualified_for_same_head_restore",
        "head_session_id": head_id,
    }


def _launch_same_head_restore(
    config: cfg.Config,
    record: tracking.WorktreeRecord,
    head_session_id: str,
) -> dict[str, Any]:
    from . import handoff_cli as cli

    args = argparse.Namespace(
        worktree_id=record.worktree_id,
        recovery=False,
        driver=None,
        profile=None,
        copilot_args=None,
        copilot_process_launcher=None,
        bridge_scope_id=None,
    )
    preflight = cli._preflight_launch(config, args, record.worktree_path)
    if preflight.error:
        return {"ok": False, "created": False, "error": preflight.error}
    persisted_model = session_model_state.record_selection(record, head_session_id)
    command = cli._build_launch_cmd(
        config,
        args,
        record.worktree_path,
        profile=None,
        preflight=preflight,
        resume_session=head_session_id,
        **({"session_model": persisted_model} if persisted_model is not None else {}),
    )
    command = embody_resume.with_resume(command, head_session_id)
    env = cli._build_env(
        None,
        cli._repo_session_env(config, record.worktree_path),
        work_dir=record.worktree_path,
    )
    session_driver.apply_saved(env, record)
    return sessions.mux_new_session(
        record.worktree_id, record.worktree_path, command, env,
    )


def restore_worktree_mux(
    worktree_id: str,
    *,
    resume_epoch: int,
    dry_run: bool = False,
    snapshot: LiveMuxSnapshot | None = None,
    managed_mux_live: bool = False,
    receipts: RestoreReceiptStore | None = None,
    observe_mux: Callable[[str], Observation] = _default_observe_mux,
    check_liveness: Callable[[str], str] = session_liveness,
    has_conversation: Callable[[str], bool] = sessions.session_has_conversation_data,
    find_bound_copilots: Callable[[str, str], list[dict[str, Any]]] = _default_bound_copilots,
    find_bridge_worktrees: Callable[[], set[str]] = _default_live_bridge_worktrees,
    launcher: Callable[[cfg.Config, tracking.WorktreeRecord, str], dict[str, Any]] = _launch_same_head_restore,
) -> dict[str, Any]:
    """Evaluate and (unless dry_run) durably restore one worktree's lost PSMux session."""
    store = receipts if receipts is not None else RestoreReceiptStore()
    yaml_path = cfg.tracking_dir() / f"{worktree_id}.yaml"
    if not yaml_path.is_file():
        return {
            "contract": CONTRACT, "ok": False, "restored": False, "dry_run": dry_run,
            "worktree_id": worktree_id, "reason": "missing_worktree_record",
        }
    record = tracking.load_record(yaml_path)
    decision = evaluate_worktree_for_restore(
        record,
        snapshot=snapshot,
        managed_mux_live=managed_mux_live,
        observe_mux=observe_mux,
        check_liveness=check_liveness,
        has_conversation=has_conversation,
        find_bound_copilots=find_bound_copilots,
        find_bridge_worktrees=find_bridge_worktrees,
    )
    head_id = decision.get("head_session_id")
    if not decision["eligible"] or not isinstance(head_id, str):
        return {
            **decision, "ok": False, "restored": False, "dry_run": dry_run,
            "resume_epoch": resume_epoch,
        }

    prior = store.get(worktree_id, head_id, resume_epoch)
    if prior is not None:
        return {
            **decision,
            "ok": prior.get("state") == "restored",
            "restored": prior.get("state") == "restored",
            "already_attempted": True,
            "prior_state": prior.get("state"),
            "dry_run": dry_run,
            "resume_epoch": resume_epoch,
            "reason": "already_attempted",
        }

    if dry_run:
        return {
            **decision, "ok": True, "restored": False, "dry_run": True,
            "resume_epoch": resume_epoch,
        }

    config = cfg.load_config()
    repo = tracking._repo_for_record(config, record)
    if repo is None:
        return {
            **decision, "ok": False, "restored": False, "dry_run": False,
            "resume_epoch": resume_epoch, "reason": "missing_repository_config",
        }

    with bridge_acquisition_launch.launch_fence(repo, yaml_path):
        fresh = tracking.load_record(yaml_path)
        recheck = evaluate_worktree_for_restore(
            fresh,
            snapshot=snapshot,
            managed_mux_live=managed_mux_live,
            observe_mux=observe_mux,
            check_liveness=check_liveness,
            has_conversation=has_conversation,
            find_bound_copilots=find_bound_copilots,
            find_bridge_worktrees=find_bridge_worktrees,
        )
        recheck_head = recheck.get("head_session_id")
        if not recheck["eligible"] or recheck_head != head_id:
            return {
                **recheck, "ok": False, "restored": False, "dry_run": False,
                "resume_epoch": resume_epoch,
            }
        prior = store.get(worktree_id, head_id, resume_epoch)
        if prior is not None:
            return {
                **recheck,
                "ok": prior.get("state") == "restored",
                "restored": prior.get("state") == "restored",
                "already_attempted": True,
                "prior_state": prior.get("state"),
                "dry_run": False,
                "resume_epoch": resume_epoch,
                "reason": "already_attempted",
            }
        # Reserve as uncertain BEFORE spawning so any interrupted/failed launch
        # is never retried blindly into a duplicate session.
        store.record(
            worktree_id, head_id, resume_epoch,
            state="uncertain", detail="launch-dispatched",
        )
        try:
            launch_result = launcher(config, fresh, head_id)
        except Exception as exc:
            return {
                **recheck, "ok": False, "restored": False, "dry_run": False,
                "resume_epoch": resume_epoch, "reason": f"launch_uncertain:{exc}",
            }
        if launch_result.get("ok") is True and launch_result.get("created") is not False:
            store.record(
                worktree_id, head_id, resume_epoch,
                state="restored", detail=str(launch_result.get("session") or ""),
            )
            try:
                activity.log_event(
                    "psmux_hibernate_restored",
                    worktree_id=worktree_id,
                    session_id=head_id,
                    mux_session=recheck["mux_session"],
                    resume_epoch=resume_epoch,
                )
            except Exception:
                pass
            return {
                **recheck, "ok": True, "restored": True, "dry_run": False,
                "resume_epoch": resume_epoch, "reason": "restored",
                "launch": launch_result,
            }
        return {
            **recheck, "ok": False, "restored": False, "dry_run": False,
            "resume_epoch": resume_epoch,
            "reason": str(launch_result.get("error") or "launch_unconfirmed"),
            "launch": launch_result,
        }


def _managed_mux_live_for(
    managed_mux_cache: Any, worktree_id: str,
) -> bool:
    if managed_mux_cache is None:
        return False
    reader = getattr(managed_mux_cache, "entries", None)
    items = reader() if callable(reader) else managed_mux_cache
    values: Iterable[Any]
    if isinstance(items, Mapping):
        values = items.values()
    elif isinstance(items, (list, tuple, set)):
        values = items
    else:
        return False
    for entry in values:
        if (
            isinstance(entry, Mapping)
            and entry.get("worktree_id") == worktree_id
            and entry.get("live") is True
        ):
            return True
    return False


class ResidentPsmuxResumeRestorer:
    """Resident monitor hook: restores dead same-head PSMux sessions after Windows resume."""

    def __init__(
        self,
        *,
        activate_project: Callable[..., None],
        sleep_bias_reader: Callable[[], int | None] = read_windows_sleep_bias,
        clock: Callable[[], float] = time.monotonic,
        settle_delay_s: float = _DEFAULT_SETTLE_DELAY_S,
        receipts: RestoreReceiptStore | None = None,
        restore_fn: Callable[..., dict[str, Any]] = restore_worktree_mux,
    ) -> None:
        self._activate_project = activate_project
        self._sleep_bias_reader = sleep_bias_reader
        self._clock = clock
        self._settle_delay_s = max(0.0, float(settle_delay_s))
        self._receipts = receipts if receipts is not None else RestoreReceiptStore()
        self._restore_fn = restore_fn
        self._last_sleep_bias: int | None = None
        self._tracked_live: dict[str, LiveMuxSnapshot] = {}
        self._pending_epoch: int | None = None
        self._pending_settle_until: float = 0.0
        self._pending_queue: list[LiveMuxSnapshot] = []

    def observe(self, mux_session: str, worktree_path: str) -> None:
        """Record a live Windows ``wt-*`` session observed before hibernation."""
        if not mux_session.startswith("wt-") or not worktree_path:
            return
        try:
            self._activate_project(worktree_path, force=True)
            wt_id = sessions.worktree_id_from_mux_session(mux_session)
            yaml_path = cfg.tracking_dir() / f"{wt_id}.yaml"
            if not yaml_path.is_file():
                stems = [entry.stem for entry in cfg.tracking_dir().glob("*.yaml")]
                wt_id = sessions.worktree_id_from_mux_session(mux_session, stems)
                yaml_path = cfg.tracking_dir() / f"{wt_id}.yaml"
                if not yaml_path.is_file():
                    return
            record = tracking.load_record(yaml_path)
            head_id = record.resolved_head_session
            if record.status != "active" or not _canonical_uuid(head_id):
                return
            assert head_id is not None
            self._tracked_live[wt_id] = LiveMuxSnapshot(
                worktree_id=wt_id,
                worktree_path=record.worktree_path,
                mux_session=mux_session,
                head_session_id=head_id,
                head_revision=record.head_revision,
                creation_nonce=record.creation_nonce,
                observed_at=self._clock(),
            )
        except Exception:
            return

    def step(
        self, mux_bin: str | None, *, managed_mux_cache: Any = None,
    ) -> dict[str, Any] | None:
        """Check for Windows resume transition and process at most one candidate per tick."""
        if not mux_bin or not is_psmux(mux_bin) or not restore_enabled():
            return None
        now = self._clock()
        bias = self._sleep_bias_reader()
        if bias is not None:
            if self._last_sleep_bias is None:
                self._last_sleep_bias = bias
            elif bias > self._last_sleep_bias:
                self._last_sleep_bias = bias
                self._pending_epoch = bias
                self._pending_settle_until = now + self._settle_delay_s
                self._pending_queue = [
                    snap for snap in self._tracked_live.values()
                    if now - snap.observed_at <= _MAX_SNAPSHOT_AGE_S
                ]
        if self._pending_epoch is None or not self._pending_queue:
            self._pending_epoch = None
            return None
        if now < self._pending_settle_until:
            return None

        snapshot = self._pending_queue.pop(0)
        epoch = self._pending_epoch
        if not self._pending_queue:
            self._pending_epoch = None
        try:
            self._activate_project(snapshot.worktree_path, force=True)
            return self._restore_fn(
                snapshot.worktree_id,
                resume_epoch=epoch,
                dry_run=False,
                snapshot=snapshot,
                managed_mux_live=_managed_mux_live_for(managed_mux_cache, snapshot.worktree_id),
                receipts=self._receipts,
            )
        except Exception:
            return None


def fanout_pane_observer(
    *observers: Callable[[str, str], None],
) -> Callable[[str, str], None]:
    """Compose multiple resident pane observers cleanly."""
    def _observe(session_name: str, worktree_path: str) -> None:
        for observer in observers:
            observer(session_name, worktree_path)

    return _observe


def run_resident_reconcile_steps(
    *,
    reconciler: Any,
    pane_reconciler: Any,
    resume_restorer: ResidentPsmuxResumeRestorer,
    mux_bin: str | None,
    governance: Any,
    managed_mux_cache: Any,
    deferred_exc: type[BaseException],
) -> None:
    """Run resident session, pane, and post-resume PSMux restoration steps."""
    from . import loop_governance

    for checkpoint, action in (
        ("pre-mutation:reconcile-sessions", lambda: reconciler.step()),
        ("pre-mutation:reap-panes", lambda: pane_reconciler.step(mux_bin)),
        (
            "pre-mutation:restore-psmux",
            lambda: resume_restorer.step(mux_bin, managed_mux_cache=managed_mux_cache),
        ),
    ):
        try:
            loop_governance.recheck_status_monitor(governance, checkpoint)
            action()
        except deferred_exc:
            raise
        except Exception:
            pass


def add_restore_mux_parser(sub: argparse._SubParsersAction[Any]) -> None:
    p = sub.add_parser(
        "restore-mux",
        help="Safely restore a lost Windows PSMux session onto the exact same native head "
        "(fail-closed; never kills live orphaned CLI heads or opens terminal tabs)",
    )
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--worktree-id", default=None, help="Restore one tracked worktree")
    group.add_argument("--all", action="store_true", help="Check all active tracked worktrees")
    p.add_argument("--dry-run", action="store_true", help="Evaluate eligibility without launching")
    p.add_argument(
        "--resume-epoch", type=int, default=None,
        help="Explicit sleep/resume epoch integer (defaults to current kernel SleepTimeBias or 0)",
    )
    p.add_argument("--json", action="store_true", help="Emit JSON output")


def cmd_restore_mux(args: argparse.Namespace) -> int:
    """CLI surface for bounded same-head Windows PSMux restoration."""
    dry_run = bool(getattr(args, "dry_run", False))
    as_json = bool(getattr(args, "json", False))
    explicit_epoch = getattr(args, "resume_epoch", None)
    epoch = (
        int(explicit_epoch)
        if isinstance(explicit_epoch, int)
        else (read_windows_sleep_bias() or 0)
    )
    raw_wt = getattr(args, "worktree_id", None)
    if raw_wt:
        wt_id = worktree_identity._resolve_worktree_id(raw_wt)
        result = restore_worktree_mux(wt_id, resume_epoch=epoch, dry_run=dry_run)
        if as_json:
            output._json_output(result)
        else:
            output.info(f"{wt_id}: {result.get('reason')}")
        return 0 if result.get("ok") else 1

    records = tracking.list_records(cfg.tracking_dir())
    results = [
        restore_worktree_mux(rec.worktree_id, resume_epoch=epoch, dry_run=dry_run)
        for rec in records
        if rec.status == "active"
    ]
    payload = {
        "contract": CONTRACT,
        "ok": True,
        "dry_run": dry_run,
        "resume_epoch": epoch,
        "results": results,
    }
    if as_json:
        output._json_output(payload)
    else:
        for item in results:
            output.info(f"{item.get('worktree_id')}: {item.get('reason')}")
    return 0
