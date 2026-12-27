"""Private persistent pipe adapter; the original shell remains the instance."""

from __future__ import annotations

import base64
import errno
import json
import os
import sys
import threading
import traceback
import uuid
from dataclasses import asdict
from io import BufferedReader
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO, Callable, ContextManager, Protocol, cast

from . import _daemon_instance_store as store
from ._daemon_instance_clock import WallLeaseObservation
from ._daemon_instance_bootstrap import BootstrapObservation
from ._daemon_instance_records import (
    ProcessIdentity, admit_for_process, bind_for_process, finish_for_process, reserve_for_process,
)
from .daemon_instances import (
    INSTANCE_ENV, REGISTRY_ENV, TEST_CONTEXT_ENV, DaemonInstanceReceipt,
    DaemonInstanceSpec, DaemonLeasePolicy,
)

_MAX_FRAME = 524288
_ENVIRONMENT = {INSTANCE_ENV, REGISTRY_ENV, TEST_CONTEXT_ENV, "COPILOT_EXTENSIONS_OWNED_JOB_SCOPES"}

if TYPE_CHECKING:
    from .daemon_broker import WindowsDaemonProcess
    from .daemon_instances import Purpose


class ShellOwner(Protocol):
    identity: ProcessIdentity
    scopes: str | None

    def require_live(self) -> None: ...
    def contain(self, environment: dict[str, str]) -> str: ...
    def child(
        self, identity: ProcessIdentity, source_handle: int,
    ) -> ContextManager[WindowsDaemonProcess]: ...
    def retire(self) -> None: ...


def _receipt(value: dict[str, Any]) -> DaemonInstanceReceipt:
    return DaemonInstanceReceipt(value["instance_id"], Path(value["registry_root"]))


def _metadata(receipt: DaemonInstanceReceipt, **extra: object) -> dict[str, object]:
    return {
        "instance_id": receipt.instance_id, "registry_root": str(receipt.registry_root),
        "record_path": str(receipt.record_path), **extra,
    }


def _spec(
    parameters: dict[str, Any], environment: dict[str, str], *, admission: bool,
) -> DaemonInstanceSpec:
    purpose = parameters.get("purpose")
    if not purpose:
        if admission and not environment.get(TEST_CONTEXT_ENV):
            raise ValueError("direct daemon startup requires an explicit purpose or lifecycle reservation")
        purpose = "unattended-test" if admission else "production"
    ttl, maximum = parameters.get("ttl", 0), parameters.get("maximum", 0)
    if type(ttl) not in (int, float) or type(maximum) not in (int, float):
        raise ValueError("daemon lease limits must be numeric")
    if purpose not in ("production", "unattended-test", "interactive-test"):
        raise ValueError("daemon purpose must be explicit")
    root = parameters.get("registry_root")
    owner = None
    context = store._test_context(environment)
    if context is not None:
        if purpose == "interactive-test" and context["purpose"] != "interactive-test":
            raise ValueError("interactive daemon requires a pause-tolerant lifecycle owner")
        purpose, owner, root = context["purpose"], context["owner"], context["registry_root"]
        ttl, maximum = float(context["ttl"]), float(context["max_lifetime"])
    lease = DaemonLeasePolicy(ttl, maximum) if ttl or maximum else None
    return DaemonInstanceSpec(
        parameters["service"], Path(parameters["runtime_root"]), Path(parameters["source"]),
        purpose=cast("Purpose", purpose), owner=owner,
        registry_root=Path(root) if root else None, lease=lease,
    )


class ShellInstanceSession:
    """Only the native pipe-owner adapter supplies ``owner`` in production."""

    def __init__(self, owner: ShellOwner) -> None:
        self.owner = owner
        self._active: tuple[
            DaemonInstanceReceipt, WallLeaseObservation | BootstrapObservation | None,
        ] | None = None
        self._tokens: set[str] = set()
        self._guard_lock = threading.RLock()
        self._failed = False
        self._owned_cleanup: BaseException | None = None

    def dispatch(self, request: dict[str, Any]) -> object:
        if self._failed:
            if self._owned_cleanup is not None:
                raise OSError("finite process cleanup is unsettled; replay is refused")
            raise RuntimeError("original shell lifetime admission failed; replay is refused")
        self.owner.require_live()
        command = request["command"]
        environment = request.get("environment", {})
        if not isinstance(environment, dict) or any(
            name not in _ENVIRONMENT or not isinstance(value, str) or len(value) > 8192
            for name, value in environment.items()
        ):
            raise ValueError("invalid instance shell environment")
        parameters = request.get("parameters", {})
        if command in ("run-owned", "run-query"):
            from ._native_owned import NativeOwnedFailure, run

            try:
                if command == "run-query":
                    from ._native_query import run as run_query

                    return run_query(parameters)
                return {"returncode": run(parameters)}
            except NativeOwnedFailure as error:
                if not error.cleanup_confirmed or error.output is not None:
                    self._owned_cleanup = error
                    self._failed = True
                raise
        if command == "reserve":
            receipt = reserve_for_process(
                _spec(parameters, environment, admission=False), self.owner.identity,
                environment=environment,
            )
            with store._locked(receipt, wait_seconds=1) as path:
                source = store._read(path)["source"]
            return _metadata(receipt, source=source)
        if command == "native-bootstrap-contract":
            from ._daemon_instance_bootstrap import CLOCK, CONTRACT_VERSION

            return {
                "version": CONTRACT_VERSION, "same_process": True,
                "absolute_clock": True, "clock": CLOCK,
            }
        if command in ("enter", "native-bootstrap-enter"):
            with self._guard_lock:
                return self._enter(
                    parameters, environment, native_bootstrap=command == "native-bootstrap-enter",
                )
        if command == "exit":
            with self._guard_lock:
                self._exit(request)
            return None
        if command == "bind":
            return self._bind(request)
        if command == "finish-child":
            receipt = _receipt(request["receipt"])
            identity, handle = self._child_request(request)
            with self.owner.child(identity, handle) as process:
                if process.poll() is None:
                    raise ValueError("child daemon completion requires observed exit")
                finish_for_process(receipt, identity, launcher=self.owner.identity)
            return None
        if command == "failed-launch-contract":
            return {"version": 1, "owner_bound": True, "pinned_exit": True}
        if command == "failed-launch":
            from ._daemon_instance_records import cancel_for_process, finish_failed_for_process

            receipt = _receipt(request["receipt"])
            refused = request.get("creation_refused")
            admission = request.get("admission_possible")
            if type(refused) is not bool or type(admission) is not bool:
                raise ValueError("failed-launch evidence must be boolean")
            if refused:
                if request.get("process") is not None or admission:
                    raise ValueError("refused creation cannot carry child admission")
                cancel_for_process(receipt, self.owner.identity, creation_refused=True)
                return {"settled": True}
            identity, handle = self._child_request(request)
            with self.owner.child(identity, handle) as process:
                if process.poll() is None:
                    raise ValueError("failed launch requires observed child exit")
                settled = finish_failed_for_process(
                    receipt, identity, self.owner.identity, admission_possible=admission,
                )
            return {"settled": settled}
        if command == "read":
            path = Path(parameters["path"])
            receipt = DaemonInstanceReceipt(path.stem, path.parent)
            if path != receipt.record_path:
                raise ValueError("noncanonical daemon instance record path")
            with store._locked(receipt, wait_seconds=1) as record_path:
                return store._read(record_path)
        if command == "root":
            return str(store.registry_root())
        if command == "reconcile-contract":
            return {"version": 1, "termination_policy": True, "runtime_scope": True}
        if command == "reconcile":
            root = parameters.get("registry_root")
            scope = parameters.get("runtime_root")
            terminate = parameters.get("terminate", False)
            if type(terminate) is not bool:
                raise ValueError("daemon reconciliation termination policy must be boolean")
            return [asdict(result) for result in store.reconcile(
                Path(root) if root else None, parameters.get("limit", 128),
                parameters.get("max_seconds", 5), _caller_pid=self.owner.identity.pid,
                terminate=terminate, runtime_root=Path(scope) if scope else None,
            )]
        raise ValueError("unknown instance shell operation")

    @staticmethod
    def _child_request(request: dict[str, Any]) -> tuple[ProcessIdentity, int]:
        value = request["process"]
        return ProcessIdentity(value["pid"], value["birth"]), value["handle"]

    def _bind(self, request: dict[str, Any]) -> dict[str, str]:
        receipt = _receipt(request["receipt"])
        identity, handle = self._child_request(request)
        with self.owner.child(identity, handle):
            if request.get("admitted"):
                with store._locked(receipt, wait_seconds=1) as path:
                    record = store._read(path)
                    if record["purpose"] != "production":
                        raise ValueError("disposable children must admit their own lifetime guard")
            bind_for_process(receipt, identity, self.owner.identity)
            if request.get("admitted"):
                return admit_for_process(receipt, identity)
            with store._locked(receipt, wait_seconds=1) as path:
                return store._read(path)

    def _enter(
        self, parameters: dict[str, Any], environment: dict[str, str],
        *, native_bootstrap: bool = False,
    ) -> dict[str, object]:
        if len(self._tokens) >= 4096:
            raise ValueError("daemon guard reference bound exceeded")
        scopes = self.owner.scopes
        if native_bootstrap and (
            self._active is not None or not environment.get(INSTANCE_ENV)
        ):
            raise ValueError("native bootstrap handoff requires its original instance")
        if self._active is None:
            inherited = environment.get(INSTANCE_ENV)
            if inherited:
                receipt = DaemonInstanceReceipt(inherited, Path(environment[REGISTRY_ENV]))
            else:
                receipt = reserve_for_process(
                    _spec(parameters, environment, admission=True), self.owner.identity,
                    environment=environment,
                )
            observation: WallLeaseObservation | BootstrapObservation | None = None
            contained = False

            def contain(record: dict[str, str]) -> None:
                nonlocal observation, scopes, contained
                if native_bootstrap:
                    from ._daemon_instance_bootstrap import validate_handoff

                    validate_handoff(record, parameters)
                    observation = BootstrapObservation(record)
                elif record["purpose"] != "production":
                    observation = WallLeaseObservation(
                        record, wall=store._wall_clock(), monotonic=store._monotonic_clock(),
                    )
                if observation is not None:
                    scopes = self.owner.contain(environment)
                    contained = True

            try:
                admit_for_process(
                    receipt, self.owner.identity, before_admit=contain,
                    native_bootstrap=native_bootstrap,
                )
            except BaseException:
                if contained:
                    self._failed = True
                    self._active = (receipt, observation)
                    self.owner.retire()
                raise
            self._active = (receipt, observation)
        receipt, _ = self._active
        token = uuid.uuid4().hex
        self._tokens.add(token)
        return _metadata(receipt, guard_token=token, job_scopes=scopes)

    def _exit(self, request: dict[str, Any]) -> None:
        token = request["guard_token"]
        if self._active is None or token not in self._tokens:
            raise ValueError("daemon admission guard custody changed")
        receipt, _ = self._active
        if _receipt(request["receipt"]) != receipt:
            raise ValueError("daemon admission receipt changed")
        if len(self._tokens) == 1:
            finish_for_process(receipt, self.owner.identity)
            self._active = None
        self._tokens.remove(token)
        return None

    def observe(self) -> None:
        active = self._active
        if active is None:
            return
        receipt, observation = active
        if observation is None:
            return
        if isinstance(observation, BootstrapObservation):
            from ._daemon_instance_bootstrap import monotonic as observe_clock
        else:
            observe_clock = store._monotonic_clock

        def past_observed() -> bool:
            if isinstance(observation, BootstrapObservation):
                return observation.past_observed(
                    wall=store._wall_clock(), monotonic=observe_clock(),
                )
            return observation.past_hard(observe_clock())

        if not self._guard_lock.acquire(blocking=False):
            if self._active == active and past_observed():
                self.owner.retire()
            return
        try:
            if self._active != active:
                return
            if observation.past_hard(observe_clock()):
                self.owner.retire()
                return
            try:
                with store._locked(receipt, nonblocking=True) as path:
                    record = store._read(path)
                    if not self.owner.identity.matches(record) or record["state"] != "running":
                        raise ValueError("daemon monitor instance identity changed")
                    expired = observation.expired(
                        record, wall=store._wall_clock(), monotonic=observe_clock(),
                    )
            except OSError as error:
                if error.errno in (errno.EACCES, errno.EAGAIN):
                    if past_observed():
                        self.owner.retire()
                    return
                raise
            if expired:
                self.owner.retire()
        finally:
            self._guard_lock.release()


def _write_response(response: dict[str, Any]) -> None:
    encoded = json.dumps(response, ensure_ascii=True)
    if len(encoded) + 1 <= _MAX_FRAME:
        sys.stdout.write(encoded + "\n")
        sys.stdout.flush()
        return
    # Keep every outcome even when a supported reconciliation batch is large.
    size = _MAX_FRAME // 2
    for part, offset in enumerate(range(0, len(encoded), size)):
        chunk = encoded[offset:offset + size].encode("ascii")
        frame = {
            "nonce": response["nonce"], "sequence": response["sequence"],
            "part": part, "last": offset + size >= len(encoded),
            "fragment": base64.b64encode(chunk).decode("ascii"),
        }
        wire = json.dumps(frame, ensure_ascii=True)
        if len(wire) + 1 > _MAX_FRAME:
            raise ValueError("instance shell fragment exceeds its frame bound")
        sys.stdout.write(wire + "\n")
        sys.stdout.flush()


def _serve_requests(session: ShellInstanceSession, nonce: str) -> int:
    sequence = 0
    while True:
        raw = cast(BinaryIO, cast(BufferedReader, sys.stdin.buffer).raw).readline(_MAX_FRAME + 1)
        if not raw:
            return 0
        if len(raw) > _MAX_FRAME or not raw.endswith(b"\n"):
            raise ValueError("instance shell request exceeds its frame bound")
        request = json.loads(base64.b64decode(raw[:-1], validate=True))
        sequence += 1
        if (
            not isinstance(request, dict)
            or type(request.get("sequence")) is not int or request["sequence"] != sequence
            or request.get("nonce") != nonce
        ):
            raise ValueError("uncorrelated instance shell request")
        try:
            result = session.dispatch(request)
        except (OSError, ValueError, KeyError, TypeError) as error:
            response = {"ok": False, "error": str(error)}
            if request.get("command") in ("run-owned", "run-query"):
                response["cleanup_confirmed"] = getattr(error, "cleanup_confirmed", False)
        else:
            response = {"ok": True, "result": result}
        response.update(sequence=sequence, nonce=nonce)
        _write_response(response)


def main(request: dict[str, Any]) -> int:
    import msvcrt

    from ._daemon_instance_shell_windows import ShellProcessOwner
    from ._shell_caller_owned import serve

    lifetime = request["lifetime"]
    get_osfhandle: Callable[[int], int] = getattr(msvcrt, "get_osfhandle")
    owner = ShellProcessOwner(
        ProcessIdentity(lifetime["owner_pid"], lifetime["owner_birth"]),
        get_osfhandle(sys.stdin.fileno()),
    )
    for name in (INSTANCE_ENV, REGISTRY_ENV, TEST_CONTEXT_ENV):
        os.environ.pop(name, None)
    stopped = threading.Event()

    def run() -> int:
        session = ShellInstanceSession(owner)

        def watch() -> None:
            while not stopped.wait(.1):
                try:
                    session.observe()
                except BaseException:
                    traceback.print_exc()
                    sys.stderr.flush()
                    # Process exit closes the exact retained kill-on-close Job.
                    os._exit(1)

        monitor = threading.Thread(target=watch, name="shell-instance-lifetime", daemon=True)
        monitor.start()
        try:
            return _serve_requests(session, lifetime["nonce"])
        finally:
            stopped.set()
            monitor.join(timeout=1)
            if monitor.is_alive():
                raise RuntimeError("shell instance monitor retirement is unconfirmed")

    try:
        return serve(run, **lifetime)
    finally:
        owner.close()
