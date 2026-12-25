"""Service-independent daemon instance custody.

The registry is local filesystem state, not a service or an election protocol.
Production instances have no expiry. Disposable test lifetime is explicit.
"""

from __future__ import annotations

import math
import os
import functools
import inspect
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast

if TYPE_CHECKING:
    from ._daemon_instance_prune import InstancePruneResult

Purpose = Literal["production", "unattended-test", "interactive-test"]
_EntryPoint = TypeVar("_EntryPoint", bound=Callable[..., Any])
INSTANCE_SCHEMA = 1
INSTANCE_ENV = "COPILOT_EXTENSIONS_DAEMON_INSTANCE"
REGISTRY_ENV = "COPILOT_EXTENSIONS_DAEMON_REGISTRY"
TEST_CONTEXT_ENV = "COPILOT_EXTENSIONS_DAEMON_TEST_CONTEXT"


@dataclass(frozen=True)
class DaemonLeasePolicy:
    """Renewal is issued by the test lifecycle owner, never by the daemon."""

    ttl_seconds: float = 600
    max_lifetime_seconds: float = 14400

    def __post_init__(self) -> None:
        for value in (self.ttl_seconds, self.max_lifetime_seconds):
            if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
                raise ValueError("daemon lease limits must be finite and positive")
        if self.ttl_seconds > self.max_lifetime_seconds:
            raise ValueError("daemon lease ttl exceeds its hard maximum")


@dataclass(frozen=True)
class DaemonInstanceSpec:
    service: str
    runtime_root: Path
    source: Path
    purpose: Purpose = "production"
    owner: str | None = None
    registry_root: Path | None = None
    lease: DaemonLeasePolicy | None = None
    lifecycle: Literal["resident", "finite-worker"] = "resident"

    def __post_init__(self) -> None:
        if not self.service or len(self.service) > 200 or any(
            ord(c) < 32 for c in self.service
        ):
            raise ValueError("daemon service must be a bounded printable name")
        if self.owner is not None and (
            not self.owner or len(self.owner) > 200 or any(ord(c) < 32 for c in self.owner)
        ):
            raise ValueError("daemon owner must be a bounded printable name")
        if self.purpose not in ("production", "unattended-test", "interactive-test"):
            raise ValueError("daemon purpose must be explicit")
        if self.lifecycle not in ("resident", "finite-worker"):
            raise ValueError("unknown instance lifecycle")
        if self.purpose == "production" and self.lease is not None:
            raise ValueError("production instances do not have an expiry policy")
        if self.purpose == "interactive-test" and self.lease is None:
            raise ValueError("interactive tests require an explicit pause-tolerant lease")
        if self.purpose == "unattended-test" and self.lease is None:
            object.__setattr__(self, "lease", DaemonLeasePolicy())
        for name in ("runtime_root", "source", "registry_root"):
            value = getattr(self, name)
            if value is not None:
                path = Path(value)
                if not path.is_absolute():
                    raise ValueError(f"daemon {name} must be absolute")
                object.__setattr__(self, name, path)


@dataclass(frozen=True)
class DaemonInstanceReceipt:
    instance_id: str
    registry_root: Path

    def __post_init__(self) -> None:
        if len(self.instance_id) != 32 or any(c not in "0123456789abcdef" for c in self.instance_id):
            raise ValueError("invalid daemon instance id")
        root = Path(self.registry_root)
        if not root.is_absolute():
            raise ValueError("daemon instance registry must be absolute")
        object.__setattr__(self, "registry_root", root)

    @property
    def record_path(self) -> Path:
        return self.registry_root / (self.instance_id + ".instance")


@dataclass(frozen=True)
class InstanceCleanupResult:
    instance_id: str
    status: Literal["settled", "held", "live", "missing"]
    reason: str
    removed: tuple[str, ...] = field(default_factory=tuple)


def default_registry_root() -> Path:
    """Resolve the actual OS user profile, independent of isolated HOME roots."""
    from ._daemon_instance_store import registry_root

    return registry_root()


def admitted_registry_root() -> Path | None:
    """Return this process's admitted daemon registry root, if currently admitted."""
    from . import _daemon_instance_store as store

    with store._local_lock:
        admitted = store._admitted
        if admitted is not None and admitted[0] == os.getpid():
            return admitted[1].registry_root
    return None


def reserve_instance(
    spec: DaemonInstanceSpec, *, environment: Mapping[str, str] | None = None,
) -> DaemonInstanceReceipt:
    from ._daemon_instance_store import reserve

    return reserve(spec, environment=environment)


def instance_environment(receipt: DaemonInstanceReceipt) -> dict[str, str]:
    environment = {
        INSTANCE_ENV: receipt.instance_id,
        REGISTRY_ENV: str(receipt.registry_root),
    }
    return environment


def bind_instance(receipt: DaemonInstanceReceipt, pid: int) -> None:
    """Bind an observed actual child, before returning or admitting its work."""
    from ._daemon_instance_store import bind_process

    bind_process(receipt, pid)


def cancel_instance_reservation(
    receipt: DaemonInstanceReceipt, *, creation_refused: bool,
) -> None:
    """Settle a positively refused creation, never a lost/unknown spawn result."""
    from ._daemon_instance_store import cancel_reservation

    cancel_reservation(receipt, creation_refused)


def spawn_instance(
    argv: Sequence[str | os.PathLike[str]], *, instance: DaemonInstanceSpec,
    popen: Callable[..., Any] | None = None, **kwargs: Any,
) -> Any:
    """Track a spawn without changing its existing stdio or containment policy."""
    import subprocess
    from ._daemon_instance_store import _test_context

    command = [os.fspath(part) for part in argv]
    environment = kwargs.pop("env", None)
    environment = dict(os.environ if environment is None else environment)
    if not environment.get(TEST_CONTEXT_ENV) and os.environ.get(TEST_CONTEXT_ENV):
        environment[TEST_CONTEXT_ENV] = os.environ[TEST_CONTEXT_ENV]
    python_environment: dict[str, str] = {}
    if (
        instance.lease is not None or instance.lifecycle == "finite-worker"
        or _test_context(environment) is not None
    ):
        from ._daemon_instance_child import leased_python_command
        command, python_environment = leased_python_command(command)
    else:
        from ._daemon_instance_child import normalize_python_command
        command, python_environment = normalize_python_command(command)
    receipt = reserve_instance(instance, environment=environment)
    environment.update(python_environment)
    environment.update(instance_environment(receipt))
    try:
        process = (popen or subprocess.Popen)(command, env=environment, **kwargs)
    except (OSError, ValueError):
        cancel_instance_reservation(receipt, creation_refused=True)
        raise
    from ._daemon_instance_identity import created_process_identity
    identity = created_process_identity(process)
    try:
        if identity is None:
            bind_instance(receipt, process.pid)
        else:
            from ._daemon_instance_store import bind_process
            bind_process(receipt, process.pid, observed_birth=identity[1])
    except BaseException as error:
        # The process object owns the actual child; do not reconstruct a PID.
        exited = False
        try:
            process.kill()
            process.wait(timeout=5)
            exited = True
        except (OSError, subprocess.SubprocessError):
            pass
        from ._daemon_instance_store import finish_failed_launch
        try:
            finish_failed_launch(
                receipt, identity, exit_confirmed=exited, admission_possible=True,
            )
        except (OSError, ValueError, KeyError):
            pass
        from . import DaemonSpawnError
        failure = DaemonSpawnError(
            "instance commit failed", cleanup_confirmed=exited,
            process_created=True, process_identity=identity,
        )
        setattr(failure, "instance_receipt", receipt)
        raise failure from error
    setattr(process, "instance_receipt", receipt)
    return process


def spawn_finite_worker(
    argv: Sequence[str | os.PathLike[str]], *, instance: DaemonInstanceSpec, **kwargs: Any,
) -> Any:
    """Finite Python work with normal daemon escape/stdio policy, not a TTL."""
    from dataclasses import replace
    from . import spawn_daemon

    return spawn_daemon(argv, instance=replace(instance, lifecycle="finite-worker"), **kwargs)


def admit_daemon_instance(
    service: str,
    *,
    runtime_root: str | os.PathLike[str] | None = None,
    source: str | os.PathLike[str] | None = None,
    purpose: Purpose | None = None,
    owner: str | None = None,
    registry_root: str | os.PathLike[str] | None = None,
    lease: DaemonLeasePolicy | None = None,
) -> DaemonInstanceGuard:
    """Admit once, before endpoints or application work; retain the guard."""
    from ._daemon_instance_store import admit

    return admit(
        service, runtime_root=runtime_root, source=source, purpose=purpose,
        owner=owner, registry_root=registry_root, lease=lease,
    )


def renew_instance(receipt: DaemonInstanceReceipt) -> None:
    """Renew from the exact launching process; expiry and hard cap cannot revive."""
    from ._daemon_instance_store import renew

    renew(receipt)


def inspect_instances(registry_root: Path | None = None) -> list[dict[str, str]]:
    from ._daemon_instance_store import inspect

    return inspect(registry_root)


_DEFAULT_INSPECT_INSTANCES = inspect_instances


def inspect_instance(
    instance_id: str, registry_root: Path | None = None,
) -> dict[str, str] | None:
    """Inspect one daemon instance record in O(1) without scanning the registry."""
    import errno
    from . import _daemon_instance_store as store

    if inspect_instances is not _DEFAULT_INSPECT_INSTANCES:
        return next(
            (row for row in inspect_instances(registry_root) if row.get("instance_id") == instance_id),
            None,
        )
    if not isinstance(instance_id, str) or store._ID.fullmatch(instance_id) is None:
        return None
    root = Path(registry_root) if registry_root is not None else store.registry_root()
    if not store._inventory_exists(root):
        return None
    store._root(root)
    if not os.access(root, os.R_OK | os.X_OK):
        raise PermissionError(errno.EACCES, "daemon instance inventory unreadable", str(root))
    path = root / f"{instance_id}.instance"
    try:
        record = store._read(path)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, UnicodeError):
        return {"instance_id": instance_id, "state": "held", "reason": "invalid-record"}
    if record.get("instance_id") != instance_id:
        return {"instance_id": instance_id, "state": "held", "reason": "invalid-record"}
    return record


def cleanup_instance(
    receipt: DaemonInstanceReceipt, *, terminate: bool = True,
    deadline: float | None = None, runtime_root: str | os.PathLike[str] | None = None,
) -> InstanceCleanupResult:
    """Stop only expired disposable instances, then settle exact owned artifacts."""
    from ._daemon_instance_store import cleanup

    return cleanup(receipt, terminate=terminate, deadline=deadline, runtime_root=runtime_root)


def reconcile_instances(
    *, registry_root: Path | None = None, limit: int = 128, max_seconds: float = 5,
    terminate: bool = False, runtime_root: Path | None = None,
) -> list[InstanceCleanupResult]:
    """Bounded backstop; live instances stay held unless termination is explicitly requested."""
    from ._daemon_instance_store import reconcile

    return reconcile(registry_root, limit, max_seconds, terminate=terminate, runtime_root=runtime_root)


def prune_finished_instances(
    *,
    registry_root: Path | None = None,
    max_retained_finished: int = 128,
    finished_ttl_seconds: float = 3600.0,
    orphan_lock_grace_seconds: float = 300.0,
    batch_limit: int = 256,
    max_seconds: float = 2.0,
    runtime_root: Path | None = None,
    dry_run: bool = False,
) -> InstancePruneResult:
    """Bounded, fail-safe GC for finished instance records and aged orphan locks."""
    from . import _daemon_instance_store as store
    from ._daemon_instance_prune import prune_finished_instances as _prune

    return _prune(
        store,
        registry_root,
        max_retained_finished=max_retained_finished,
        finished_ttl_seconds=finished_ttl_seconds,
        orphan_lock_grace_seconds=orphan_lock_grace_seconds,
        batch_limit=batch_limit,
        max_seconds=max_seconds,
        runtime_root=runtime_root,
        dry_run=dry_run,
    )


def daemon_entrypoint(
    service: str, *, source: str | os.PathLike[str] | None,
    runtime_root: str | os.PathLike[str] | Callable[..., str | os.PathLike[str] | None] | None = None,
    purpose: Purpose | None = None,
) -> Callable[[_EntryPoint], _EntryPoint]:
    """Retain admission across a synchronous or asynchronous service callable.

    ``runtime_root`` may be a literal path or a resolver with the decorated
    callable's arguments. Source defaults never classify a test as disposable.
    """
    def decorate(function: _EntryPoint) -> _EntryPoint:
        def admission(args: tuple[Any, ...], kwargs: dict[str, Any]) -> DaemonInstanceGuard:
            from ._daemon_instance_store import require_declaration
            require_declaration(purpose)
            root = runtime_root(*args, **kwargs) if callable(runtime_root) else runtime_root
            return admit_daemon_instance(
                service, source=source, runtime_root=root, purpose=purpose,
            )

        if inspect.iscoroutinefunction(function):
            @functools.wraps(function)
            async def asynchronous(*args: Any, **kwargs: Any) -> Any:
                with admission(args, kwargs):
                    return await function(*args, **kwargs)
            return cast(_EntryPoint, asynchronous)

        @functools.wraps(function)
        def synchronous(*args: Any, **kwargs: Any) -> Any:
            with admission(args, kwargs):
                return function(*args, **kwargs)
        return cast(_EntryPoint, synchronous)
    return decorate


def daemon_test_lifecycle(
    *, owner: str, registry_root: Path, purpose: Purpose = "unattended-test",
    lease: DaemonLeasePolicy | None = None,
    deadline: float | None = None, cleanup_results: list[InstanceCleanupResult] | None = None,
) -> AbstractContextManager[dict[str, str]]:
    """Context yielding an explicit test environment, renewed by this owner.

    The caller layers the yielded mapping into the actual test process's
    environment. No ambient environment is changed by entering this context.
    An optional absolute monotonic deadline bounds lock, cleanup and monitor
    settlement without a new grace period. ``cleanup_results`` receives the
    actual per-record outcomes, including held cleanup; it does not retry them.
    """
    from ._daemon_instance_store import test_lifecycle

    if deadline is not None or cleanup_results is not None:
        return test_lifecycle(
            owner, Path(registry_root), purpose, lease,
            deadline=deadline, cleanup_results=cleanup_results,
        )
    return test_lifecycle(owner, Path(registry_root), purpose, lease)


class DaemonInstanceGuard:
    """Current-process admission and local expiry observation."""

    def __init__(self, receipt: DaemonInstanceReceipt) -> None:
        self.receipt = receipt
        self._closed = False

    def add_artifact(self, path: str | os.PathLike[str]) -> None:
        """Declare one already-created lifecycle file, never a recursive root."""
        from ._daemon_instance_store import add_artifact

        add_artifact(self.receipt, Path(path))

    def close(self) -> None:
        from ._daemon_instance_store import close_guard

        if not self._closed:
            close_guard(self.receipt)
            self._closed = True

    def __enter__(self) -> DaemonInstanceGuard:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


if __name__ == "__main__":
    import argparse
    import dataclasses
    import json

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("reconcile", "inspect", "prune"))
    parser.add_argument("--registry-root", type=Path)
    parser.add_argument("--limit", type=int, default=128)
    parser.add_argument("--max-seconds", type=float, default=5)
    parser.add_argument("--runtime-root", type=Path)
    parser.add_argument("--terminate", action="store_true")
    parser.add_argument("--max-retained-finished", type=int, default=128)
    parser.add_argument("--finished-ttl-seconds", type=float, default=3600.0)
    parser.add_argument("-n", "--dry-run", action="store_true")
    args = parser.parse_args()
    if args.dry_run and args.command != "prune":
        parser.error("--dry-run/-n is only supported with the 'prune' command")
    if args.command == "inspect":
        print(json.dumps(inspect_instances(args.registry_root)))
    elif args.command == "prune":
        print(json.dumps(dataclasses.asdict(prune_finished_instances(
            registry_root=args.registry_root,
            max_retained_finished=args.max_retained_finished,
            finished_ttl_seconds=args.finished_ttl_seconds,
            batch_limit=args.limit,
            max_seconds=args.max_seconds,
            runtime_root=args.runtime_root,
            dry_run=args.dry_run,
        ))))
    else:
        print(json.dumps([
            dataclasses.asdict(result) for result in reconcile_instances(
                registry_root=args.registry_root, limit=args.limit,
                max_seconds=args.max_seconds, terminate=args.terminate, runtime_root=args.runtime_root,
            )
        ]))
