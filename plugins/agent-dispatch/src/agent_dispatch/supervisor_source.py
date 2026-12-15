"""Source preparation within the supervisor's existing status and singleton owners."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import json
import hashlib
import logging
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, cast

from . import __version__
from .supervisor_registration import supervisor_lease_scope
from .supervisor_status_io import read_status

log = logging.getLogger("agent-dispatch.supervisor-source")
_CANDIDATE_HANDOFF_POLL_MIN_S = 0.5
_CANDIDATE_HANDOFF_POLL_MAX_S = 5.0
_SOURCE_HANDOFF_WAIT_SLICE_S = 1.0


def _directory(root: Path) -> Path:
    return root / "run" / "supervisor-candidates"


def read_prepared(
    root: Path,
    version: str,
    scope: str,
    *,
    authority: str | None = None,
    instance_id: str | None = None,
    pid: int | None = None,
    exclude_pid: int | None = None,
    expected: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    from agent_procutil._daemon_instance_identity import identity_state, path_identity
    from agent_procutil.daemon_instances import inspect_instances
    from .source_start import _path_name
    from .companion import process_start_token

    directory = _directory(root)
    try:
        directory.lstat()
    except FileNotFoundError:
        return None
    if _path_name(directory.resolve(strict=True)) != _path_name(directory.absolute()):
        raise RuntimeError("supervisor preparation directory is redirected")
    paths = sorted(path for path in directory.iterdir() if path.suffix == ".json")
    if len(paths) > 128:
        raise RuntimeError("supervisor preparation inventory exceeds its bound")
    for path in paths:
        if instance_id is not None and path.stem != instance_id:
            continue
        info = path.lstat()
        if (
            re.fullmatch(r"[0-9a-f]{32}", path.stem) is None
            or path.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400
            or info.st_nlink != 1 or info.st_size > 16384
        ):
            raise RuntimeError("supervisor preparation is not an ordinary bounded status file")
        document, error = read_status(path)
        if error or document is None:
            raise RuntimeError("supervisor preparation status is unavailable")
        if document.get("runtime_version") != version or document.get("scope") != scope:
            continue
        generation = document.get("generation")
        if exclude_pid is not None and isinstance(generation, dict) and generation.get("pid") == exclude_pid:
            continue
        if pid is not None and isinstance(generation, dict) and generation.get("pid") != pid:
            continue
        if expected is not None and any(document.get(key) != value for key, value in expected.items()):
            continue
        owner = document.get("owner", {})
        if not isinstance(owner, dict):
            raise RuntimeError("supervisor preparation owner is malformed")
        if authority is not None and owner.get("authority_target") != authority:
            continue
        if (
            not isinstance(document.get("progress"), dict)
            or document["progress"].get("phase") != "prepared"
            or document.get("instance_id") != path.stem
            or not isinstance(generation, dict)
            or type(generation.get("pid")) is not int
            or not generation.get("start_token")
            or not isinstance(document.get("birth"), str)
        ):
            raise RuntimeError("supervisor preparation does not bind its native generation")
        observed = identity_state(generation["pid"], document["birth"])
        if observed in {"dead", "reused"}:
            continue
        if observed != "matching" or process_start_token(generation["pid"]) != generation["start_token"]:
            raise RuntimeError("supervisor preparation native generation is unavailable")
        registry = Path(document.get("registry_root", ""))
        if not registry.is_absolute():
            raise RuntimeError("supervisor preparation has no instance custody")
        native = next(
            (row for row in inspect_instances(registry) if row.get("instance_id") == path.stem),
            None,
        )
        if native is None or native.get("state") != "running":
            continue
        if (
            not Path(native.get("runtime_root", "")).samefile(root)
            or native.get("pid") != str(generation["pid"])
            or native.get("birth") != document["birth"]
            or identity_state(generation["pid"], document["birth"]) != "matching"
        ):
            raise RuntimeError("supervisor preparation native ownership changed")
        device, inode = path_identity(path)
        if not any(
            _path_name(Path(native.get(f"artifact_{index}_path", "")).absolute()) == _path_name(path.absolute())
            and native.get(f"artifact_{index}_device") == device
            and native.get(f"artifact_{index}_inode") == inode
            for index in range(int(native.get("artifact_count", "0")))
        ):
            continue
        return document
    return None


class CandidateAdmission:
    def __init__(
        self,
        root: Path,
        version: str,
        guard: Any,
        admitted: Callable[[], None],
        *,
        probe: Callable[[], None],
    ) -> None:
        self.root, self.version, self.guard = root, version, guard
        self.admitted, self.probe = admitted, probe
        self.record: dict[str, Any] | None = None
        self.artifact: tuple[Path, tuple[str, str]] | None = None

    def prepare(self, daemon: Any) -> None:
        from .action_controls import action_inhibited
        from .source_start import require_selected_source

        if not require_selected_source().samefile(self.root) or self.version != __version__:
            raise RuntimeError("supervisor bootstrap does not match the selected Source")
        if action_inhibited("supervisor-reconcile", root=self.root, automatic=False, logger=log):
            raise RuntimeError("supervisor bootstrap is inhibited")
        verdict = daemon._recheck_governance("source-passive-bootstrap")
        if verdict is not None and verdict.get("status") != "ready":
            raise RuntimeError("supervisor bootstrap governance is unconfirmed")
        declarations = daemon.declared_source() if daemon.declared_source is not None else None
        if declarations is None or getattr(declarations, "complete", False) is not True:
            raise RuntimeError("supervisor bootstrap cohort source is unconfirmed")
        self.probe()
        self._publish(daemon)

    def _publish(self, daemon: Any) -> None:
        from agent_procutil._daemon_instance_identity import birth_identity, path_identity
        from .client_authority import supervisor_authority_target
        from .companion import process_start_token
        from .supervise_registration_cli import parse_supervisor_arguments

        receipt = self.guard.receipt
        directory = _directory(self.root)
        from .source_start import _path_name

        for parent in (self.root, self.root / "run", directory):
            if parent.exists() and _path_name(parent.resolve(strict=True)) != _path_name(parent.absolute()):
                raise RuntimeError("supervisor preparation directory is redirected")
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / (receipt.instance_id + ".json")
        arguments = parse_supervisor_arguments(daemon._self_update_argv)
        self.record = {
            "runtime_version": self.version, "scope": supervisor_lease_scope(daemon.machine, daemon.env),
            "generation": {"pid": os.getpid(), "start_token": process_start_token(os.getpid())},
            "progress": {"phase": "prepared"}, "cycle_id": 0, "updated_at": time.time(),
            "owner": {"pid": os.getpid(), "authority_target": supervisor_authority_target(arguments)},
            "instance_id": receipt.instance_id, "registry_root": str(receipt.registry_root),
            "birth": birth_identity(os.getpid()),
            "settings": effective_settings(arguments),
        }
        binding = getattr(daemon, "_master_profile", None)
        if binding is not None:
            self.record["profile_binding"] = binding.preparation()
        if not self.record["generation"]["start_token"] or not self.record["birth"]:
            raise RuntimeError("supervisor preparation native birth is unavailable")
        pending = path.with_suffix(".pending")
        with pending.open("x", encoding="utf-8") as stream:
            json.dump(self.record, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        if path.exists():
            raise RuntimeError("supervisor preparation already has a publisher")
        os.rename(pending, path)
        self.artifact = path, path_identity(path)
        self.guard.add_artifact(path)

    def check_selection(self) -> None:
        from .self_update import read_current_version

        record = self.record
        if record is None:
            raise RuntimeError("supervisor candidate preparation is uninitialized")
        if read_current_version(self.root) != self.version:
            raise RuntimeError("supervisor candidate Source selection changed")
        if not _profile_current(record.get("profile_binding")):
            raise RuntimeError("supervisor candidate profile generation changed")

    def check(self) -> None:
        self.check_selection()
        record = self.record
        assert record is not None
        if read_prepared(
            self.root, self.version, record["scope"],
            instance_id=record["instance_id"],
            expected={key: record.get(key) for key in ("settings", "profile_binding")},
        ) is None:
            raise RuntimeError("supervisor candidate preparation lost native custody")

    def close(self) -> None:
        if self.artifact is not None:
            from agent_procutil._daemon_instance_identity import delete_owned_file

            path, identity = self.artifact
            delete_owned_file(path, identity)


def _settle_registration_child_row(registry_root: Path, row: Mapping[str, Any]) -> bool:
    """Identity-bound retirement and receipt settlement for one dead-launcher child."""
    from agent_procutil._daemon_instance_identity import identity_state, stop_identity
    from agent_procutil.daemon_instances import DaemonInstanceReceipt, cleanup_instance

    raw_pid = row.get("pid", "")
    child_birth = row.get("birth")
    instance_id = row.get("instance_id")
    if row.get("state") in {"starting", "reserved"} and not raw_pid:
        if isinstance(instance_id, str) and instance_id:
            try:
                cleanup_instance(DaemonInstanceReceipt(instance_id, registry_root), terminate=False)
            except (OSError, RuntimeError, ValueError):
                pass
        log.warning("ignoring stale pre-bind registration reservation %s from dead predecessor", instance_id)
        return True
    try:
        child_pid = int(raw_pid)
    except (TypeError, ValueError):
        return False
    if child_pid <= 0 or child_pid == os.getpid() or not isinstance(child_birth, str) or not child_birth:
        return False
    observed = identity_state(child_pid, child_birth)
    if observed in {"dead", "reused"}:
        if isinstance(instance_id, str) and instance_id:
            try:
                cleanup_instance(DaemonInstanceReceipt(instance_id, registry_root), terminate=False)
            except (OSError, RuntimeError, ValueError):
                pass
        return True
    if observed != "matching":
        return False
    try:
        stopped = bool(stop_identity(child_pid, child_birth, timeout=5.0, graceful=True))
    except (OSError, RuntimeError, ValueError):
        stopped = False
    if not stopped and identity_state(child_pid, child_birth) not in {"dead", "reused"}:
        return False
    if isinstance(instance_id, str) and instance_id:
        try:
            cleanup_instance(DaemonInstanceReceipt(instance_id, registry_root), terminate=False)
        except (OSError, RuntimeError, ValueError):
            pass
    return True


def _settle_orphaned_registration_children(admission: Any) -> bool:
    """Retire any orphaned registration child whose predecessor supervisor is dead."""
    from agent_procutil._daemon_instance_identity import identity_state
    from agent_procutil.daemon_instances import inspect_instances
    from .source_start import _path_name

    record = getattr(admission, "record", None)
    raw_registry = record.get("registry_root") if isinstance(record, dict) else None
    if not isinstance(raw_registry, str) or not raw_registry:
        return True
    registry_root = Path(raw_registry)
    if not registry_root.is_absolute():
        return True
    try:
        rows = inspect_instances(registry_root)
    except (OSError, RuntimeError, ValueError):
        return False
    install_root = _path_name(Path(admission.root).resolve(strict=False))
    root_supervisors: set[tuple[str, str]] = set()
    for row in rows:
        if row.get("service") not in {"agent-dispatch", "agent-dispatch-supervisor"}:
            continue
        raw_root = row.get("runtime_root")
        row_pid = row.get("pid")
        row_birth = row.get("birth")
        if not isinstance(raw_root, str) or not raw_root or not isinstance(row_pid, str) or not isinstance(row_birth, str):
            continue
        try:
            if Path(raw_root).samefile(admission.root):
                root_supervisors.add((row_pid, row_birth))
        except OSError:
            if _path_name(Path(raw_root).resolve(strict=False)) == install_root:
                root_supervisors.add((row_pid, row_birth))
    all_settled = True
    for row in rows:
        if (
            row.get("service") != "agent-dispatch-registration"
            or row.get("state") not in {"running", "bound", "starting", "reserved"}
        ):
            continue
        launcher_pid_raw = row.get("launcher_pid", "")
        launcher_birth = row.get("launcher_birth")
        try:
            launcher_pid = int(launcher_pid_raw)
        except (TypeError, ValueError):
            continue
        if launcher_pid <= 0 or launcher_pid == os.getpid() or not isinstance(launcher_birth, str) or not launcher_birth:
            continue
        owned_by_root = (str(launcher_pid), launcher_birth) in root_supervisors
        if not owned_by_root:
            raw_root = row.get("runtime_root")
            if isinstance(raw_root, str) and raw_root:
                owned_by_root = _path_name(Path(raw_root).resolve(strict=False)).is_relative_to(install_root)
        if not owned_by_root:
            continue
        if identity_state(launcher_pid, launcher_birth) not in {"dead", "reused"}:
            continue
        if not _settle_registration_child_row(registry_root, row):
            all_settled = False
    return all_settled


def acquire_candidate(
    daemon: Any, admission: Any, *, once: bool, single_instance: bool,
) -> bool:
    from .companion import process_start_token
    from .config import run_dir
    from .single_instance import is_locked, lock_path_for, read_holder_pid
    from .supervisor_status_io import runtime_status_path

    if once or not single_instance:
        raise ValueError("passive supervisor cannot bypass singleton admission")
    admission.prepare(daemon)
    fast_check = cast(Callable[[], None], getattr(admission, "check_selection", admission.check))
    backoff = min(float(daemon.poll_interval), _CANDIDATE_HANDOFF_POLL_MIN_S)
    max_backoff = min(float(daemon.poll_interval), _CANDIDATE_HANDOFF_POLL_MAX_S)
    waited_since_full_check = 0.0
    first_iteration = True
    while True:
        if first_iteration or waited_since_full_check >= float(daemon.poll_interval):
            admission.check()
            waited_since_full_check = 0.0
            first_iteration = False
        else:
            fast_check()
        verdict = daemon._recheck_governance("source-passive-admission")
        if verdict is None or verdict.get("status") == "ready":
            if daemon.acquire_singleton():
                if not _settle_orphaned_registration_children(admission):
                    daemon.release_singleton()
                    daemon.sleep(backoff)
                    waited_since_full_check += backoff
                    backoff = min(backoff * 2.0, max_backoff)
                    continue
                try:
                    admission.check()
                    admission.probe()
                    admission.admitted()
                    return True
                except BaseException:
                    daemon.release_singleton()
                    raise
            scope = supervisor_lease_scope(daemon.machine, daemon.env)
            status, error = read_status(runtime_status_path(scope))
            peer = status.get("generation") if isinstance(status, dict) else None
            if (
                error is None and isinstance(status, dict) and isinstance(peer, dict)
                and peer.get("pid") != os.getpid()
                and status.get("runtime_version") == admission.version
                and peer.get("start_token")
                and process_start_token(peer["pid"]) == peer["start_token"]
                and is_locked(lock_path_for(run_dir(), scope))
                and read_holder_pid(lock_path_for(run_dir(), scope)) == peer["pid"]
            ):
                record = getattr(admission, "record", None)
                peer_authority = (
                    record["owner"]["authority_target"] if isinstance(record, dict) else None
                )
                peer_expected = (
                    {key: record.get(key) for key in ("settings", "profile_binding")}
                    if isinstance(record, dict) else None
                )
                if read_prepared(
                    admission.root, admission.version, scope, pid=peer["pid"],
                    authority=peer_authority, expected=peer_expected,
                ) is not None:
                    return False
            daemon.sleep(backoff)
            waited_since_full_check += backoff
            backoff = min(backoff * 2.0, max_backoff)
        else:
            daemon.sleep(daemon.poll_interval)
            waited_since_full_check += float(daemon.poll_interval)
            backoff = min(float(daemon.poll_interval), _CANDIDATE_HANDOFF_POLL_MIN_S)


def try_self_update(daemon: Any) -> bool:
    """Invoke ``_maybe_self_update`` without letting a transient error kill the incumbent."""
    try:
        return bool(daemon._maybe_self_update())
    except Exception:
        log.exception("supervisor self-update check failed; incumbent retained")
        return False


def wait_or_handoff(daemon: Any, interval: float) -> bool:
    """Poll active source handoff preparation without accelerating reconcile cadence."""
    state = daemon._source_handoff
    if (
        state is None
        or state.get("phase") != "preparing"
        or daemon._managed_uncertain
        or interval <= 0
    ):
        daemon.sleep(interval)
        return False
    waited = 0.0
    while waited < interval:
        step = min(interval - waited, _SOURCE_HANDOFF_WAIT_SLICE_S)
        daemon.sleep(step)
        waited += step
        if try_self_update(daemon):
            return True
        current = daemon._source_handoff
        if current is None or current.get("phase") != "preparing":
            return False
    return False


def configure_admission(daemon: Any, args: Any, guard: Any, clients: Any) -> CandidateAdmission:
    from zdd.diagnostics import process_start_time
    from .client_authority import supervisor_authority_target
    from .config import load_config
    from .install_paths import install_dir
    from .source_start import _path_name, config_identity, require_selected_source
    from .supervise_cli import _client, _write_supervisor_cycle_start

    root = _path_name(require_selected_source())
    if args is not None and getattr(daemon, "_master_profile", None) is None:
        _adopt_declared_primary(daemon, args, root)
    if getattr(args, "no_declared", False):
        daemon.declared_source = lambda: read_legacy_declarations(enabled=args.legacy_env)

    def probe() -> None:
        with _client(args, ensure=False, allow_ssh_failover=False) as peer:
            health = peer.health()
        slot = health.get("slot", {})
        pid = slot.get("pid")
        if (
            health.get("status") != "ok"
            or health.get("runtime_config_identity") != config_identity(load_config(), base_dir=install_dir())
            or type(pid) is not int or pid <= 0
            or not slot.get("process_start_time")
            or process_start_time(pid) != slot["process_start_time"]
        ):
            raise RuntimeError("supervisor bootstrap data access is not ready")

    def admitted() -> None:
        daemon.client = clients.enter_context(_client(args, ensure=False, allow_ssh_failover=False))
        _write_supervisor_cycle_start(
            supervisor_lease_scope(daemon.machine, daemon.env), 0, time.time(),
            authority_target=supervisor_authority_target(args),
        )

    admission = CandidateAdmission(
        root, __version__, guard, admitted, probe=probe,
    )
    clients.callback(admission.close)
    return admission


def _adopt_declared_primary(daemon: Any, args: Any, root: Path) -> None:
    from .client_authority import supervisor_authority_target
    from .source_start import SupervisorStartupPlan, supervisor_plan
    from .supervisor_profile import MasterProfile, configure_master_profile
    from .supervisor_registration import registration_scope
    from .registrar import RegistrarError

    try:
        (root / "supervisor.env").lstat()
        plan = supervisor_plan(root)
        if (
            not isinstance(plan, SupervisorStartupPlan) or plan.profile is None
            or getattr(args, "once", False) or getattr(args, "no_single_instance", False)
            or registration_scope(args) != (daemon.machine, daemon.env)
            or (plan.machine, plan.env) != (daemon.machine, daemon.env)
            or effective_settings(args) != effective_settings(plan.args)
            or supervisor_authority_target(args) != supervisor_authority_target(plan.args)
        ):
            return
        binding = cast(Callable[..., Any], MasterProfile)(
            plan.profile, plan.profile_generation, daemon._self_update_argv, source_primary=True,
        )
    except (OSError, ValueError, RuntimeError, RegistrarError):
        # An unknown primary is not evidence that an unmarked custom role owns it.
        log.warning("Source primary binding is unconfirmed; unmarked candidate remains unbound")
        return
    cast(Callable[..., None], configure_master_profile)(daemon, binding)


def spawn_candidate(
    python: str | Path,
    argv: Sequence[str],
    *,
    root: Path,
    version: str,
    profile_binding: Mapping[str, str] | None = None,
) -> Any:
    from .procutil import spawn_dispatch_daemon

    child_env = dict(os.environ, **profile_binding) if profile_binding is not None else None
    return spawn_dispatch_daemon(
        [str(python), "-m", "agent_dispatch", *argv, "--source-candidate", version],
        log_name="logs/supervisor-candidate.log",
        cwd=root,
        env=child_env,
    )


def _authority(daemon: Any) -> str:
    from .supervise_registration_cli import parse_supervisor_arguments
    from .client_authority import supervisor_authority_target

    return supervisor_authority_target(parse_supervisor_arguments(daemon._self_update_argv))


def is_profiled_application(root: Path, version: str, target: str | Path) -> bool:
    from .source_build import _SOURCE_VERSION
    from .source_start import _path_name

    return (
        ".profile." in version and _SOURCE_VERSION.fullmatch(version) is not None
        and _path_name(Path(target).absolute().parent.parent)
        == _path_name(Path(root).absolute() / "versions" / version / ".venv")
    )


def effective_settings(args: Any) -> dict[str, Any]:
    from .supervisor_registration import registration_scope

    machine, env = registration_scope(args)
    return {
        "machine": machine, "env": env, "interval": float(args.interval),
        "legacy_env": bool(args.legacy_env), "no_declared": bool(getattr(args, "no_declared", False)),
    }


def read_legacy_declarations(*, enabled: bool) -> Any:
    from .pool_source_snapshot import DeclarationRead
    from .registrar import RegistrarError
    from .registrar_discovery import read_legacy_env_profiles

    try:
        profiles = read_legacy_env_profiles(strict=True) if enabled else ()
    except (OSError, UnicodeError, RegistrarError):
        return DeclarationRead((), False, "legacy-source-unavailable")
    return DeclarationRead(tuple(profiles), True)


def _expected_preparation(daemon: Any) -> dict[str, Any]:
    from .supervise_registration_cli import parse_supervisor_arguments

    binding = getattr(daemon, "_master_profile", None)
    return {
        "settings": effective_settings(parse_supervisor_arguments(daemon._self_update_argv)),
        "profile_binding": None if binding is None else binding.preparation(incoming=True),
    }


def _profile_current(binding: Mapping[str, Any] | None) -> bool:
    if binding is None:
        return True
    try:
        return bool(hashlib.sha256(Path(binding["path"]).read_bytes()).hexdigest() == binding["generation"])
    except OSError:
        return False


def _cancel_owned_candidate(child: Any, root: Path) -> bool:
    from agent_procutil.daemon_instances import cleanup_instance, inspect_instances
    from agent_procutil._daemon_instance_identity import identity_state, stop_identity

    receipt = getattr(child, "instance_receipt", None)
    if receipt is None:
        return False
    result = cleanup_instance(receipt, terminate=False)
    if result.status == "settled":
        return True
    if result.status == "missing":
        return bool(child.poll() is not None)
    if result.status != "live":
        return False
    row = next((item for item in inspect_instances(receipt.registry_root)
                if item.get("instance_id") == receipt.instance_id), None)
    if (
        row is None or row.get("state") != "running"
        or type(getattr(child, "pid", None)) is not int or child.pid <= 0
        or row.get("pid") != str(child.pid)
        or not Path(row.get("runtime_root", "")).samefile(root)
    ):
        return False
    targets: list[tuple[int, str, bool]] = []
    for pid_key, birth_key in (("supervisor_pid", "supervisor_birth"), ("pid", "birth")):
        if not row.get(pid_key):
            continue
        if not isinstance(row.get(birth_key), str) or not row[birth_key]:
            return False
        pid, birth = int(row[pid_key]), row[birth_key]
        observed = identity_state(pid, birth)
        if observed == "dead":
            continue
        if observed != "matching":
            return False
        targets.append((pid, birth, pid_key == "supervisor_pid"))
    for pid, birth, graceful in targets:
        if not stop_identity(pid, birth, graceful=graceful):
            return False
    return bool(cleanup_instance(receipt, terminate=False).status in {"settled", "missing"})


def _settled_launch_error(state: dict[str, Any]) -> bool:
    from agent_procutil.daemon_instances import cleanup_instance, inspect_instances
    from agent_procutil._daemon_instance_identity import identity_state

    error = state.get("spawn_error")
    receipt = getattr(error, "instance_receipt", None)
    if receipt is None or not getattr(receipt, "registry_root", None) or not getattr(receipt, "instance_id", None):
        return False
    try:
        row = next((item for item in inspect_instances(receipt.registry_root)
                    if item.get("instance_id") == receipt.instance_id), None)
        if row is None:
            identity = state.get("spawn_binding")
            if identity is None or identity_state(*identity) != "dead":
                return False
            return bool(cleanup_instance(receipt, terminate=False).status == "settled")
        if (
            row.get("state") in {"reserved", "pending", "starting"}
            or not Path(row.get("runtime_root", "")).samefile(state["root"])
        ):
            return False
        pid, birth = int(row.get("pid", "0")), row.get("birth")
        if pid <= 0 or not isinstance(birth, str) or not birth:
            return False
        identity = (pid, birth)
        retained = getattr(error, "process_identity", None)
        if retained is not None and retained != identity:
            return False
        state["spawn_binding"] = identity
        if identity_state(*identity) != "dead":
            return False
        return bool(cleanup_instance(receipt, terminate=False).status == "settled")
    except (OSError, RuntimeError, TypeError, ValueError):
        log.warning("retained supervisor launch outcome is still unconfirmed", exc_info=True)
        return False


def _restore_admission(daemon: Any, state: dict[str, Any]) -> bool:
    from .supervisor_retirement import _retire_owned_workers, _tracked_work
    from .supervisor_daemon import _SHUTDOWN_GRACE_SECONDS

    tracked_work = cast(Callable[[Any], set[Any]], _tracked_work)
    retire_workers = cast(Callable[[set[Any], float], bool], _retire_owned_workers)
    pools = state.get("pools", set())
    if any(not future.done() for future in tracked_work(daemon)):
        return False
    if pools and not retire_workers(pools, time.monotonic() + _SHUTDOWN_GRACE_SECONDS):
        return False
    if daemon._owns_runtime_executor and daemon._runtime_executor in pools:
        daemon._runtime_executor = None
    daemon._shutdown_drained = True
    with daemon._pool_metadata_admission_lock:
        daemon._pool_metadata_closed.clear()
    state.pop("pools", None)
    return True


def _settle_handoff_candidate(daemon: Any, state: dict[str, Any]) -> bool:
    child = state.get("child")
    if child is None:
        ready = state.get("prepared")
        if ready is None:
            if not state.get("spawn_settled"):
                if not _settled_launch_error(state):
                    return False
                state["spawn_settled"] = True
                daemon._self_update_last_spawn = daemon.clock()
        else:
            from agent_procutil._daemon_instance_identity import identity_state

            # A discovered peer is not ours to terminate, even while we hold the lock.
            if identity_state(ready["generation"]["pid"], ready["birth"]) not in {"dead", "reused"}:
                return False
    else:
        try:
            settled = _cancel_owned_candidate(child, state["root"])
        except (OSError, RuntimeError, ValueError):
            log.warning("obsolete supervisor candidate custody is unconfirmed", exc_info=True)
            return False
        if not settled:
            return False
    return True


def _retarget_handoff(daemon: Any, state: dict[str, Any]) -> bool:
    if not _settle_handoff_candidate(daemon, state):
        return False
    if _restore_admission(daemon, state):
        daemon._source_handoff = None
    return False


def _pause_handoff(daemon: Any) -> bool:
    state = daemon._source_handoff
    if state is not None:
        settled = _settle_handoff_candidate(daemon, state)
        if _restore_admission(daemon, state):
            if settled:
                daemon._source_handoff = None
            else:
                state["phase"] = "unconfirmed" if state.get("spawn_error") is not None else "preparing"
    return False


def advance_handoff(daemon: Any, root: Path, version: str, target: str | Path) -> bool:
    from .action_controls import action_inhibited
    from .self_update import read_current_version
    from .supervisor_retirement import _owned_pools, _retire_owned_workers, _tracked_work
    from .supervisor_daemon import _SHUTDOWN_GRACE_SECONDS
    from .supervisor_daemon import native_restart_unit

    owned_pools = cast(Callable[[Any], set[Any]], _owned_pools)
    retire_workers = cast(Callable[[set[Any], float], bool], _retire_owned_workers)
    tracked_work = cast(Callable[[Any], set[Any]], _tracked_work)
    state = daemon._source_handoff
    if action_inhibited("supervisor-self-update", root=root, automatic=True, logger=log):
        return _pause_handoff(daemon)
    if read_current_version(root) != version or (state is not None and state.get("retargeting")):
        if state is not None:
            state["retargeting"] = True
            return _retarget_handoff(daemon, state)
        return False
    try:
        native_unit = native_restart_unit()
    except RuntimeError:
        log.warning("Source supervisor native service ownership is unconfirmed")
        return False
    if native_unit is not None:
        log.warning("Source supervisor handoff remains with its native service owner")
        return False
    verdict = daemon._recheck_governance("source-handoff")
    if verdict is not None and verdict.get("status") != "ready":
        return _pause_handoff(daemon)
    scope = supervisor_lease_scope(daemon.machine, daemon.env)
    try:
        expected = _expected_preparation(daemon)
        if not _profile_current(expected["profile_binding"]):
            return _retarget_handoff(daemon, state) if state is not None else False
        ready = read_prepared(
            root, version, scope, authority=_authority(daemon),
            exclude_pid=os.getpid(), expected=expected,
        )
    except (OSError, RuntimeError, ValueError):
        log.warning("source supervisor preparation is unconfirmed; original custody retained", exc_info=True)
        return False
    state = daemon._source_handoff
    if ready is None:
        if state is None:
            from agent_procutil import DaemonSpawnError
            from agent_procutil.daemon_instances import cleanup_instance

            daemon._self_update_last_spawn = daemon.clock()
            try:
                binding_env = (
                    daemon._master_profile.environment()
                    if getattr(daemon, "_master_profile", None) is not None else None
                )
                child = spawn_candidate(
                    target, list(daemon._self_update_argv), root=root, version=version,
                    profile_binding=binding_env,
                )
            except Exception as error:
                if (
                    isinstance(error, DaemonSpawnError) and error.process_created is False
                    and error.cleanup_confirmed and error.process_identity is None
                ):
                    receipt = getattr(error, "instance_receipt", None)
                    try:
                        settled = receipt is None or cleanup_instance(receipt, terminate=False).status in {"settled", "missing"}
                    except (OSError, RuntimeError, ValueError):
                        settled = False
                    if settled:
                        log.warning("source supervisor confirmed nonstart; retry deferred to cooldown")
                        return False
                daemon._source_handoff = {
                    "root": root, "version": version, "target": target,
                    "phase": "unconfirmed", "child": None, "spawn_error": error,
                }
                log.warning("source supervisor creation outcome is unconfirmed; original retained", exc_info=True)
                return False
            daemon._source_handoff = {
                "root": root, "version": version, "target": target, "phase": "preparing", "child": child,
            }
            if getattr(child, "instance_receipt", None) is None:
                raise RuntimeError("supervisor candidate has no native instance custody")
        elif (
            state.get("child") is not None and state["child"].poll() is not None
        ) or state.get("prepared") is not None or state.get("spawn_error") is not None:
            return _retarget_handoff(daemon, state)
        return False
    if state is None:
        state = {"root": root, "version": version, "target": target, "phase": "preparing"}
        daemon._source_handoff = state
    state["prepared"] = ready
    if daemon._managed_uncertain:
        return False
    state["phase"] = "withdrawing"
    if any(not future.done() for future in tracked_work(daemon)):
        return False
    pools = state.setdefault("pools", set())
    pools.update(owned_pools(daemon))
    if not daemon.shutdown() or daemon._units or daemon._managed_uncertain:
        return False
    pools.update(owned_pools(daemon))
    if not retire_workers(pools, time.monotonic() + _SHUTDOWN_GRACE_SECONDS):
        return False
    if any(not future.done() for future in tracked_work(daemon)):
        return False
    try:
        confirmed = read_prepared(
            root, version, scope, instance_id=ready["instance_id"],
            authority=_authority(daemon), exclude_pid=os.getpid(), expected=expected,
        )
        if not _profile_current(expected["profile_binding"]):
            return _retarget_handoff(daemon, state)
    except (OSError, RuntimeError, ValueError):
        return False
    if confirmed is None:
        return False
    if read_current_version(root) != version:
        return False
    if action_inhibited("supervisor-self-update", root=root, automatic=True, logger=log):
        return _pause_handoff(daemon)
    verdict = daemon._recheck_governance("source-pre-release")
    if verdict is not None and verdict.get("status") != "ready":
        return _pause_handoff(daemon)
    daemon.release_singleton()
    return True


def _retire_predecessor_registration_children(
    registry_root: Path, holder_pid: int, holder_birth: str,
) -> bool:
    """Retire registration children natively attributed to the retired predecessor."""
    from agent_procutil.daemon_instances import inspect_instances

    try:
        rows = inspect_instances(registry_root)
    except (OSError, RuntimeError, ValueError):
        return False
    all_retired = True
    for row in rows:
        if (
            row.get("service") != "agent-dispatch-registration"
            or row.get("state") not in {"running", "bound", "starting", "reserved"}
            or row.get("launcher_pid") != str(holder_pid)
            or row.get("launcher_birth") != holder_birth
        ):
            continue
        if not _settle_registration_child_row(registry_root, row):
            all_retired = False
    return all_retired


def retire_superseded_predecessor(
    root: Path,
    scope: str,
    old_version: str,
    holder_pid: int,
    holder_start_token: str,
) -> bool:
    """Identity-scoped fallback retirement for a verified superseded supervisor."""
    from agent_procutil._daemon_instance_identity import identity_state, stop_identity
    from agent_procutil.daemon_instances import default_registry_root, inspect_instances
    from .companion import process_start_token
    from .source_start import require_selected_source

    if old_version == __version__ or holder_pid <= 0 or holder_pid == os.getpid():
        return False
    birth: str | None = None
    registry_root: Path | None = None
    try:
        old_prepared = read_prepared(root, old_version, scope, pid=holder_pid)
    except (OSError, RuntimeError, ValueError):
        old_prepared = None
    if isinstance(old_prepared, dict) and isinstance(old_prepared.get("birth"), str) and old_prepared["birth"]:
        birth = old_prepared["birth"]
        raw_registry = old_prepared.get("registry_root")
        if isinstance(raw_registry, str) and raw_registry:
            registry_root = Path(raw_registry)
    else:
        try:
            default_registry = default_registry_root()
            for row in inspect_instances(default_registry):
                if (
                    row.get("state") == "running"
                    and row.get("pid") == str(holder_pid)
                    and isinstance(row.get("birth"), str)
                    and row["birth"]
                    and row.get("runtime_root")
                    and Path(row["runtime_root"]).samefile(root)
                ):
                    birth = row["birth"]
                    registry_root = default_registry
                    break
        except (OSError, RuntimeError, ValueError):
            return False
    if not birth:
        return False
    require_selected_source()
    if (
        identity_state(holder_pid, birth) != "matching"
        or process_start_token(holder_pid) != holder_start_token
    ):
        return False
    try:
        if not stop_identity(holder_pid, birth, timeout=5.0, graceful=True):
            return False
    except (OSError, RuntimeError, ValueError):
        return False
    if registry_root is None:
        registry_root = default_registry_root()
    return _retire_predecessor_registration_children(registry_root, holder_pid, birth)


def unconfirmed_readiness_detail(
    *,
    elapsed: float,
    lock: Path,
    status: dict[str, Any] | None,
    child: Any,
    read_prepared_pid: Callable[[], int | None],
    fallback_attempted: bool = False,
    fallback_retired: bool = False,
) -> str:
    from .single_instance import is_locked, read_holder_pid

    locked = is_locked(lock)
    holder_pid = read_holder_pid(lock) if locked else None
    status_version = status.get("runtime_version") if isinstance(status, dict) else None
    cycle_state = status.get("cycle_state") if isinstance(status, dict) else None
    try:
        prepared_pid = read_prepared_pid()
    except Exception:
        prepared_pid = None
    candidate_pid = getattr(child, "pid", None) if child is not None else None
    candidate_exit = child.poll() if child is not None else None
    return (
        f"elapsed={elapsed:.1f}s, locked={locked}, holder_pid={holder_pid}, "
        f"status_version={status_version}, cycle_state={cycle_state}, "
        f"prepared_pid={prepared_pid}, candidate_pid={candidate_pid}, "
        f"candidate_exit={candidate_exit}, fallback_attempted={fallback_attempted}, "
        f"fallback_retired={fallback_retired}"
    )


def entry(args: Any) -> int:
    from agent_procutil.daemon_instances import admit_daemon_instance
    from .source_start import _path_name, require_selected_source
    from .supervise_cli import _cmd_supervise_serve

    root = _path_name(require_selected_source())
    arguments = list(sys.argv[1:])
    if args.source_candidate != __version__ or arguments[-2:] != ["--source-candidate", __version__]:
        raise ValueError("supervisor candidate is not the selected complete Source")
    with admit_daemon_instance(
        "agent-dispatch", runtime_root=root, source=__file__, purpose="production",
    ) as guard:
        return int(cast(Callable[..., int], _cmd_supervise_serve)(
            args, source_guard=guard, source_argv=arguments[:-2],
        ))
