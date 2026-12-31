"""One daemon-mediated, typed launch seed in a worktree's external state."""

from __future__ import annotations

import dataclasses
import json
import logging
import platform
import re
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterator, Literal

from . import launch_admission, locks, tracking, tracking_write
from .execution_spaces import ExecutionSpaceError, require_project_record_mutation

_UNSAFE_TOKEN = re.compile(r"[/\\]|\.\.|\x00")
_UNSAFE_EXACT = frozenset({".", ".."})


def _is_safe_identity_token(value: str) -> bool:
    return bool(value) and value not in _UNSAFE_EXACT and not _UNSAFE_TOKEN.search(value)

_local_launch_custody: ContextVar[bool] = ContextVar("local_launch_custody", default=False)


@contextmanager
def local_launch_custody() -> Iterator[None]:
    """Execute launch-critical CAS/receipt verbs directly under local file locks."""
    token = _local_launch_custody.set(True)
    try:
        yield
    finally:
        _local_launch_custody.reset(token)


class NativeSeedTransportError(ValueError):
    """A provider transition and a native prompt cannot both be admitted."""


@dataclasses.dataclass(frozen=True)
class LaunchSeed:
    seed_id: str
    kind: Literal["new", "resume"]
    text: str
    revision: int
    handoff_id: str | None = None


def state_path(yaml_path: Path) -> Path:
    if not _is_safe_identity_token(yaml_path.stem) or yaml_path.suffix != ".yaml":
        raise ValueError("Invalid launch-seed worktree identity")
    return yaml_path.parent / yaml_path.stem / "launch-seed.json"


def _read(yaml_path: Path) -> LaunchSeed | None:
    try:
        data = json.loads(state_path(yaml_path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ValueError("Invalid launch-seed state schema")
    if data.get("finished") is True:
        return None
    seed_id, kind, text, revision = (
        data.get("seed_id"), data.get("kind"), data.get("text"), data.get("revision"),
    )
    if (
        not isinstance(seed_id, str) or not seed_id
        or kind not in ("new", "resume")
        or not isinstance(text, str) or not text
        or not isinstance(revision, int) or isinstance(revision, bool) or revision < 0
    ):
        raise ValueError("Invalid launch-seed state")
    handoff_id = data.get("handoff_id")
    if handoff_id is not None and (not isinstance(handoff_id, str) or not handoff_id):
        raise ValueError("Invalid launch-seed handoff identity")
    return LaunchSeed(seed_id, "new" if kind == "new" else "resume", text, revision, handoff_id)


def peek(yaml_path: Path, *, read_only: bool = False) -> LaunchSeed | None:
    """Read staged intent; previews never create a writer's lock sidecar."""
    if not state_path(yaml_path).exists():
        return None
    if read_only:
        return _peek_snapshot(yaml_path, read_only=True)
    with tracking._RecordLock(yaml_path, require_sidecar=True):
        return _peek_snapshot(yaml_path)


def _peek_snapshot(yaml_path: Path, *, read_only: bool = False) -> LaunchSeed | None:
    current = _read(yaml_path)
    if current is None:
        return None
    try:
        record = tracking.load_record(yaml_path)
    except FileNotFoundError:
        return None
    if (
        (read_only or not getattr(record, "pending_seed", None))
        and record.pending_seed_revision > current.revision
    ):
        return None
    return current


def _write(yaml_path: Path, seed: LaunchSeed) -> None:
    path = state_path(yaml_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tracking._atomic_write(
        path, json.dumps({"version": 1, **dataclasses.asdict(seed)}, ensure_ascii=False) + "\n",
    )


def _record(args: dict[str, Any]) -> tracking.WorktreeRecord:
    path = Path(args["yaml_path"])
    state_path(path)
    record = tracking.load_record(path)
    if record.worktree_id != path.stem or args.get("worktree_id") != record.worktree_id:
        raise ValueError("Launch-seed record identity mismatch")
    require_project_record_mutation(record)
    return record


def _require_known_execution_leg(record: tracking.WorktreeRecord) -> None:
    if record.execution_leg_opaque:
        raise NativeSeedTransportError("worktree uses a newer unsupported execution_leg schema")
    if record.session_backend_opaque:
        raise NativeSeedTransportError("worktree uses a newer unsupported session_backend schema")


def _require_native_transport(record: tracking.WorktreeRecord) -> None:
    _require_known_execution_leg(record)
    leg = tracking.derive_execution_leg(record)
    if leg is not None and leg.state in {"active", "unknown"}:
        raise NativeSeedTransportError(
            "Launch prompt requires a native execution leg; pending intent was not changed"
        )


@contextmanager
def execution_leg_mutation(
    path: Path, action: str, leg_state: str | None,
) -> Iterator[tracking.WorktreeRecord]:
    """Serialize provider activation against the same record as seed staging."""
    with tracking._RecordLock(path, require_sidecar=True):
        record = tracking.load_record(path)
        _require_known_execution_leg(record)
        if action == "reserve" or (action == "set" and leg_state in {"active", "unknown"}):
            if record.pending_seed or peek(path) is not None:
                raise NativeSeedTransportError(
                    "execution-leg activation is blocked by a pending native launch prompt"
                )
        yield record


def _apply_stage(args: dict[str, Any]) -> dict[str, Any]:
    from . import agent_policy

    path = Path(args["yaml_path"])
    agent_policy.require_record(path)
    with tracking._RecordLock(path, require_sidecar=True):
        record = _record(args)
        agent_policy.require(record.worktree_path)
        current = peek(path)
        text = args.get("text")
        kind = args.get("kind")
        snapshot = args.get("creation_snapshot")
        if snapshot is not None:
            if not isinstance(snapshot, dict) or set(snapshot) != {"seed"} or kind != "new":
                raise ValueError("Invalid creation-prompt replacement snapshot")
            actual = dataclasses.asdict(current) if current is not None else None
            if (
                actual != snapshot["seed"] or record.pending_seed
                or (current is not None and (current.kind != "new" or current.handoff_id))
            ):
                raise ValueError("Staged prompt custody changed before replacement; refresh and retry")
        if text is not None or current is not None or record.pending_seed:
            _require_native_transport(record)
        if text is None:
            legacy = getattr(record, "pending_seed", None)
            if current is not None and not (
                legacy and record.pending_seed_revision > current.revision
            ):
                if legacy or record.pending_seed_revision < current.revision:
                    record.pending_seed = None
                    record.pending_seed_revision = max(
                        record.pending_seed_revision, current.revision,
                    )
                    tracking.save_record(record, path)
                return {"seed": dataclasses.asdict(current)}
            if not legacy:
                return {"seed": None}
            text, kind = legacy, "new"
        if not isinstance(text, str) or not text or kind not in ("new", "resume"):
            raise ValueError("Launch seed requires nonempty text and New/Resume provenance")
        if current is not None and current.seed_id == args["seed_id"]:
            if current.text != text or current.kind != kind:
                raise ValueError("Launch-seed identity was reused for a different intent")
            return {"seed": dataclasses.asdict(current)}
        if not isinstance(args["seed_id"], str) or not args["seed_id"]:
            raise ValueError("Invalid launch-seed identity")
        revision = max(record.pending_seed_revision, current.revision if current else 0) + 1
        seed = LaunchSeed(
            args["seed_id"], "new" if kind == "new" else "resume", text, revision,
        )
        _write(path, seed)
        record.pending_seed = None
        record.pending_seed_revision = revision
        tracking.save_record(record, path)
        return {"seed": dataclasses.asdict(seed)}


def _apply_take(args: dict[str, Any]) -> dict[str, Any]:
    from . import agent_policy

    path = Path(args["yaml_path"])
    agent_policy.require_record(path)
    with tracking._RecordLock(path, require_sidecar=True):
        record = _record(args)
        agent_policy.require(record.worktree_path)
        current = peek(path)
        if current is None:
            return {"seed": None, "reason": "missing"}
        _require_native_transport(record)
        if args.get("seed_id") and current.seed_id != args["seed_id"]:
            return {"seed": None, "reason": "superseded"}
        if args.get("kind") and current.kind != args["kind"]:
            return {"seed": None, "reason": "different-launch-kind"}
        handoff_id = args["handoff_id"]
        if not isinstance(handoff_id, str) or not handoff_id:
            raise ValueError("Invalid launch-seed handoff identity")
        if current.handoff_id and current.handoff_id != handoff_id:
            return {"seed": None, "reason": "handoff-in-progress-or-unconfirmed"}
        claimed = dataclasses.replace(current, handoff_id=handoff_id)
        _write(path, claimed)
        return {"seed": dataclasses.asdict(claimed)}


def _apply_restore(args: dict[str, Any]) -> dict[str, Any]:
    path = Path(args["yaml_path"])
    with tracking._RecordLock(path, require_sidecar=True):
        _record(args)
        current = peek(path)
        original = LaunchSeed(**args["seed"])
        if not original.handoff_id:
            raise ValueError("A handoff receipt is required for restoration")
        if (
            current is None or current.seed_id != original.seed_id
            or current.handoff_id != original.handoff_id
        ):
            return {"restored": False, "reason": "superseded"}
        _write(path, dataclasses.replace(current, handoff_id=None))
        return {"restored": True}


def _apply_finish(args: dict[str, Any]) -> dict[str, Any]:
    path = Path(args["yaml_path"])
    with tracking._RecordLock(path, require_sidecar=True):
        record = _record(args)
        current = peek(path)
        original = LaunchSeed(**args["seed"])
        if not original.handoff_id:
            raise ValueError("A handoff receipt is required for completion")
        if current is None:
            return {"finished": True}
        if current.seed_id != original.seed_id or current.handoff_id != original.handoff_id:
            return {"finished": False, "reason": "superseded"}
        record.pending_seed_revision = max(record.pending_seed_revision, current.revision) + 1
        tracking._atomic_write(state_path(path), json.dumps({
            "version": 1, "finished": True, "seed_id": current.seed_id,
            "revision": record.pending_seed_revision,
        }) + "\n")
        tracking.save_record(record, path)
        state_path(path).unlink()
        return {"finished": True}


def _remove_record_state(path: Path, target: Path, receipt: Path) -> None:
    files = (path, target, receipt)
    if any(file.is_symlink() for file in files):
        raise ExecutionSpaceError("cannot authorize record-state removal through a symbolic link")
    snapshots = {file: file.read_bytes() for file in files if file.exists()}
    try:
        target.unlink(missing_ok=True)
        receipt.unlink(missing_ok=True)
        # Keep authorization available across interrupted sidecar teardown.
        path.unlink(missing_ok=True)
    except OSError:
        # Retain the authorized record and its evidence for a normal retry,
        # without reserializing through a separate record writer.
        for file, content in snapshots.items():
            if not file.exists():
                tracking._atomic_write(file, content)
        raise


def _apply_remove(args: dict[str, Any]) -> dict[str, Any]:
    from . import terminal_pair_progress

    path = Path(args["yaml_path"])
    target = state_path(path)
    receipt = terminal_pair_progress.receipt_path(path)
    if args.get("worktree_id") != path.stem:
        raise ValueError("Launch-seed removal identity mismatch")
    with tracking._RecordLock(path, require_sidecar=True):
        if path.exists():
            record = _record(args)
            from .retirement_safety import retains_artifact_metadata
            if args.get("remove_record") and retains_artifact_metadata(record):
                raise ValueError("retained artifact metadata requires record retirement, not deletion")
        elif target.exists() or (args.get("remove_record") and receipt.exists()):
            raise ExecutionSpaceError("cannot authorize launch-seed removal without its worktree record")
        if args.get("remove_record"):
            _remove_record_state(path, target, receipt)
        else:
            target.unlink(missing_ok=True)
    return {"removed": True, "record_removed": bool(args.get("remove_record"))}


def _apply_clear(args: dict[str, Any]) -> dict[str, Any]:
    path = Path(args["yaml_path"])
    target = state_path(path)
    if args.get("worktree_id") != path.stem:
        return {"error": "seed_guard", "message": "Launch-seed clear identity mismatch"}
    expected_seed_id = args.get("expected_seed_id")
    has_expected_handoff = "expected_handoff_id" in args
    expected_handoff_id = args.get("expected_handoff_id")
    require_handoff = bool(args.get("require_handoff", True))
    with tracking._RecordLock(path, require_sidecar=True):
        if not path.exists():
            return {"error": "seed_guard", "message": f"Worktree not found: {path.stem}"}
        _record(args)
        current = _peek_snapshot(path)
        if current is None:
            if expected_seed_id is not None or (has_expected_handoff and expected_handoff_id is not None):
                return {
                    "error": "seed_guard",
                    "message": "Staged launch seed disappeared before removal; refresh and retry",
                }
            return {"cleared": False, "reason": "no-pending-seed"}
        if require_handoff and not current.handoff_id:
            return {
                "error": "seed_guard",
                "message": (
                    "Staged launch prompt has no unconfirmed handoff_id; "
                    "pass --include-unclaimed to clear an unclaimed seed."
                ),
            }
        if expected_seed_id is not None and current.seed_id != expected_seed_id:
            return {
                "error": "seed_guard",
                "message": "Staged launch seed changed before removal; refresh and retry",
            }
        if has_expected_handoff and current.handoff_id != expected_handoff_id:
            return {
                "error": "seed_guard",
                "message": (
                    f"Staged launch prompt handoff_id ({current.handoff_id!r}) does not match "
                    f"--handoff-id ({expected_handoff_id!r})."
                ),
            }
        target.unlink(missing_ok=True)
    return {
        "cleared": True,
        "seed_id": current.seed_id,
        "kind": current.kind,
        "handoff_id": current.handoff_id,
    }


def _valid_birth_token(value: object) -> bool:
    if not isinstance(value, str):
        return False
    pattern = (
        r"[1-9][0-9]*:(?:0|[1-9][0-9]{0,5})"
        if platform.system() == "Darwin" else r"(?:0|[1-9][0-9]*)"
    )
    return re.fullmatch(pattern, value) is not None


def _dispatch(verb: str, args: dict[str, Any], *, min_version: int = 4) -> dict[str, Any]:
    if verb in {"launch_seed_stage", "launch_seed_take"}:
        min_version = max(min_version, 7)
    if verb == "launch_seed_stage" and args.get("creation_snapshot") is not None:
        min_version = max(min_version, 8)
    if _local_launch_custody.get():
        result = tracking_write.run_direct(verb, args, reason="launch-critical-local-custody")
        if result.get("error") in {
            "execution_space", "launch_admission",
            "repository-agent-exposure-invalid", "repository-agent-exposure-denied",
        }:
            raise ValueError(result["message"])
        if result.get("error") == "native_transport":
            raise NativeSeedTransportError(result["message"])
        return result
    from . import status_monitor_runtime

    enabled = status_monitor_runtime._status_monitor_enabled()

    def _is_live_incompatible(data: dict[str, Any] | None) -> bool:
        if not isinstance(data, dict):
            return False
        pid = data.get("pid")
        if type(pid) is int and pid > 0:
            if not locks.pid_alive(pid):
                return False
            recorded = data.get("start_time")
            if _valid_birth_token(recorded):
                current = locks.process_start_time(pid)
                if _valid_birth_token(current) and current != recorded:
                    return False
        return True

    def read_authority() -> dict[str, Any] | None:
        data = locks.read_lock(status_monitor_runtime._monitor_lock_path())
        if (verb == "launch_seed_remove"
                and tracking_write.endpoint_from_rendezvous(data, verb=verb, min_version=1)
                and not tracking_write.endpoint_from_rendezvous(data, verb=verb, min_version=5)):
            if not _is_live_incompatible(data):
                return None
            raise ValueError("launch_seed_remove requires verb version 5; existing monitor is incompatible")
        if (verb == "launch_seed_clear"
                and isinstance(data, dict)
                and bool(data.get("tracking_write_endpoint"))
                and not tracking_write.endpoint_from_rendezvous(data, verb=verb, min_version=1)):
            if not _is_live_incompatible(data):
                return None
            raise ValueError("launch_seed_clear requires verb version 1; existing monitor is incompatible")
        return data

    result = tracking_write.dispatch(
        verb, args,
        read_lock_data=read_authority,
        ensure_monitor=status_monitor_runtime._ensure_status_monitor if enabled else None,
        boot_wait_s=tracking_write.BOOT_WAIT_S if enabled else 0.0,
        min_version=min_version,
    )
    if result.get("error") in {
        "execution_space", "launch_admission", "seed_guard",
        "repository-agent-exposure-invalid", "repository-agent-exposure-denied",
    }:
        raise ValueError(result["message"])
    if result.get("error") == "native_transport":
        raise NativeSeedTransportError(result["message"])
    return result


def stage(
    yaml_path: Path, *, kind: Literal["new", "resume"] | None = None, text: str | None = None,
    seed_id: str | None = None,
    creation_snapshot: dict[str, Any] | None = None,
) -> LaunchSeed | None:
    from . import agent_policy

    agent_policy.require_record(yaml_path)
    result = _dispatch("launch_seed_stage", {
        "yaml_path": str(yaml_path), "worktree_id": yaml_path.stem,
        "seed_id": seed_id or uuid.uuid4().hex, "kind": kind, "text": text,
        **({"creation_snapshot": creation_snapshot} if creation_snapshot is not None else {}),
    })
    return LaunchSeed(**result["seed"]) if result["seed"] is not None else None


def take(yaml_path: Path, *, seed_id: str | None = None, kind: str | None = None,
         handoff_id: str | None = None) -> dict[str, Any]:
    from . import agent_policy

    agent_policy.require_record(yaml_path)
    return _dispatch("launch_seed_take", {
        "yaml_path": str(yaml_path), "worktree_id": yaml_path.stem,
        "seed_id": seed_id, "kind": kind,
        "handoff_id": handoff_id or uuid.uuid4().hex,
    })


def restore(yaml_path: Path, receipt: dict[str, Any]) -> dict[str, Any]:
    return _dispatch("launch_seed_restore", {
        "yaml_path": str(yaml_path), "worktree_id": yaml_path.stem,
        "seed": receipt["seed"],
    })


def finish(yaml_path: Path, receipt: dict[str, Any]) -> dict[str, Any]:
    return _dispatch("launch_seed_finish", {
        "yaml_path": str(yaml_path), "worktree_id": yaml_path.stem,
        "seed": receipt["seed"],
    })


_UNSET: Any = object()


def remove(yaml_path: Path, *, remove_record: bool = False) -> dict[str, Any]:
    return _dispatch("launch_seed_remove", {
        "yaml_path": str(yaml_path), "worktree_id": yaml_path.stem,
        "remove_record": remove_record,
    }, min_version=5)


def clear(
    yaml_path: Path,
    *,
    expected_seed_id: str | None = None,
    expected_handoff_id: Any = _UNSET,
    require_handoff: bool = True,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "yaml_path": str(yaml_path),
        "worktree_id": yaml_path.stem,
        "require_handoff": require_handoff,
    }
    if expected_seed_id is not None:
        payload["expected_seed_id"] = expected_seed_id
    if expected_handoff_id is not _UNSET:
        payload["expected_handoff_id"] = expected_handoff_id
    return _dispatch("launch_seed_clear", payload, min_version=1)


def pending(yaml_path: Path, record: tracking.WorktreeRecord | None = None) -> LaunchSeed | None:
    current = peek(yaml_path)
    if record is None:
        record = tracking.load_record(yaml_path)
    if getattr(record, "pending_seed", None):
        return stage(yaml_path)
    return current


def claim_creation(yaml_path: Path) -> dict[str, Any]:
    snapshot = peek(yaml_path, read_only=True)
    if snapshot is not None and snapshot.handoff_id:
        return {"seed": None}
    current = pending(yaml_path)
    if current is None or current.kind != "new" or current.handoff_id:
        return {"seed": None}
    return take(yaml_path, seed_id=current.seed_id, kind="new")


def creation_text(yaml_path: Path, record: tracking.WorktreeRecord) -> str | None:
    current = peek(yaml_path)
    legacy = getattr(record, "pending_seed", None)
    if current is None or (legacy and record.pending_seed_revision > current.revision):
        return legacy
    if current.kind != "new" or current.handoff_id:
        return None
    return current.text


def settle_creation(
    yaml_path: Path, receipt: dict[str, Any], result: dict[str, Any],
) -> dict[str, Any]:
    from .pending_seed import nothing_typed

    if not receipt.get("seed"):
        return {}
    if result.get("ok"):
        finish(yaml_path, receipt)
        return {}
    report = {"seed_reason": result.get("reason") or "not-attempted"}
    if not nothing_typed(result):
        finish(yaml_path, receipt)
        return {**report, "seed_unconfirmed": True}
    restored = restore(yaml_path, receipt)
    return {
        **report,
        **({"seed_deferred": True} if restored["restored"] else {"seed_superseded": True}),
    }


def _authority_checked(
    handler: Callable[[dict[str, Any]], dict[str, Any]],
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    def apply(args: dict[str, Any]) -> dict[str, Any]:
        from . import agent_policy
        from repository_policy import AgentHostingError

        try:
            if handler in {_apply_stage, _apply_take}:
                agent_policy.require_record(Path(args["yaml_path"]))
            with launch_admission.guard(Path(args["yaml_path"]), timeout=2.0):
                return handler(args)
        except AgentHostingError as exc:
            return {"error": exc.code, "message": str(exc)}
        except launch_admission.LaunchAdmissionBusy as exc:
            logging.getLogger(__name__).warning(
                "Rejecting launch-seed mutation for %s: %s", args.get("worktree_id"), exc,
            )
            return {"error": "launch_admission", "message": str(exc)}
        except NativeSeedTransportError as exc:
            return {"error": "native_transport", "message": str(exc)}
        except ExecutionSpaceError as exc:
            logging.getLogger(__name__).warning(
                "Rejecting launch-seed mutation for %s: %s", args.get("worktree_id"), exc,
            )
            return {"error": "execution_space", "message": str(exc)}
    return apply


tracking_write.register_verb("launch_seed_stage", _authority_checked(_apply_stage), version=8)
tracking_write.register_verb("launch_seed_take", _authority_checked(_apply_take), version=7)
tracking_write.register_verb("launch_seed_restore", _authority_checked(_apply_restore), version=4)
tracking_write.register_verb("launch_seed_finish", _authority_checked(_apply_finish), version=4)
tracking_write.register_verb("launch_seed_remove", _authority_checked(_apply_remove), version=5)
tracking_write.register_verb("launch_seed_clear", _authority_checked(_apply_clear), version=1)
