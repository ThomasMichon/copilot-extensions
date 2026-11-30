"""Physical running-slot evidence for the governed watch-owner entry point.

No discovery response or environment override can attest the running process.
This module neither selects a runtime nor provisions, starts or activates one.
"""

from __future__ import annotations

import os
import sys
import sysconfig
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from uuid import uuid4

from .watch_installation import context_api as api
from .watch_application import StandaloneInstallation, StandaloneWatchTarget
from .watch_installation import PLUGIN_ID, WatchInstallation
from .watch_runtime import WatchInstance, WatchRuntime, native_start_time

_peer_launchers: dict[Path, ModuleType] = {}
_peer_launcher_lock = threading.Lock()


def _reset_peer_launcher_lock() -> None:
    global _peer_launcher_lock
    _peer_launcher_lock = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_peer_launcher_lock)


def _snapshot_peer_launcher(path: Path) -> ModuleType:
    if not path.is_file():
        raise PermissionError("watch same-cell peer launcher is unavailable in its immutable snapshot")
    key = path.absolute() if path.drive.casefold() == "\\\\?\\globalroot" else path.resolve()
    with _peer_launcher_lock:
        module = _peer_launchers.get(key)
        if module is None:
            module = ModuleType("watch_peer_launch")
            module.__file__ = str(key)
            # Import machinery would write bytecode into the immutable snapshot.
            exec(compile(key.read_bytes(), str(key), "exec"), module.__dict__)  # noqa: S102
            _peer_launchers[key] = module
        return module


def _beneath(path: Path, root: Path) -> bool:
    return path.is_absolute() and api.path_is_within(path, root)


def _running_slot(installation: WatchInstallation) -> Path:
    slot = Path(sys.prefix)
    versions = Path(installation.evidence()["versionsRoot"])
    if (
        not slot.is_absolute() or not api.paths_equal(slot.parent, versions)
        or api._is_link_or_junction(slot)
        or not (slot / "pyvenv.cfg").is_file()
        or api.paths_equal(sys.base_prefix, slot)
    ):
        raise PermissionError("watch interpreter is not in this installation's runtime slot")
    python = Path(sys.executable)
    scripts = slot / ("Scripts" if os.name == "nt" else "bin")
    # POSIX venv interpreter leaves may be symlinks to the base interpreter.
    if (
        not python.is_absolute() or not python.is_file()
        or not api.paths_equal(python.parent, scripts)
        or python.name not in {"python", "python3", "python.exe", "pythonw.exe"}
    ):
        raise PermissionError("watch executable does not belong to its running venv")
    return slot


def _require_modules(slot: Path) -> None:
    from importlib import import_module

    for package in ("agent_procutil", "single_instance_lease", "work_coalescing_singleton", "zdd"):
        import_module(package)
    for name in ("__main__", "watch_daemon", "watch_journal", "watch_writer"):
        import_module(f"{__package__}.{name}")
    _require_loaded_modules(slot)


def _require_loaded_modules(slot: Path) -> None:
    roots = {
        Path(sysconfig.get_path(key)) for key in ("purelib", "platlib")
    }
    if any(not _beneath(root, slot) for root in roots):
        raise PermissionError("watch installation library roots escape the running slot")
    packages = (
        __package__, "agent_procutil", "single_instance_lease", "work_coalescing_singleton", "zdd",
    )
    required = (*packages, *(f"{__package__}.{name}" for name in (
        "__main__", "watch_daemon", "watch_journal", "watch_writer",
    )))
    if any(name not in sys.modules for name in required):
        raise PermissionError("watch runtime module is unavailable")
    modules = (
        module for name, module in tuple(sys.modules.items())
        if any(name == package or name.startswith(package + ".") for package in packages)
    )
    for module in modules:
        source = getattr(module, "__file__", None)
        if not isinstance(source, str) or not any(_beneath(Path(source), root) for root in roots):
            raise PermissionError("watch runtime modules escape the completed slot")
        if not Path(source).is_file():
            raise PermissionError("watch runtime module is unavailable")


def capture_running(
    installation: WatchInstallation, *, environment: Mapping[str, str] | None = None,
    require_selected: bool = False,
) -> WatchRuntime:
    """Attest the *actual* interpreter and loaded owner modules, then pin its build.

    Receipt hints are validated by the canonical completion API before they
    become evidence. Historical incumbents use their immutable snapshot payload,
    not the current management payload's version.
    """
    from . import __version__

    installation.require_current(environment=environment)
    slot = _running_slot(installation)
    _require_modules(slot)
    ownership = api.read_json(slot / api.RUNTIME_SLOT_OWNERSHIP_FILE)
    if not isinstance(ownership, dict) or not isinstance(ownership.get("snapshot"), dict):
        raise ValueError("watch running slot lacks snapshot identity")
    snapshot_id = ownership["snapshot"].get("id")
    if not isinstance(snapshot_id, str) or not snapshot_id:
        raise ValueError("watch running slot lacks snapshot identity")
    validated_slot = api.validate_runtime_slot_ownership(
        context=installation.receipt, expected_marketplace_id=installation.marketplace_id,
        expected_plugin_id=PLUGIN_ID, snapshot_id=snapshot_id, runtime_version=slot.name,
        durable_home=installation.durable_home, environment={},
    )
    provenance = api.read_json(validated_slot["snapshotProvenance"])
    payload = provenance.get("payload") if isinstance(provenance, dict) else None
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("root"), str)
        or not isinstance(payload.get("version"), str)
    ):
        raise ValueError("watch running snapshot lacks payload identity")
    runtime = WatchRuntime.capture(
        installation=installation, snapshot_id=snapshot_id,
        runtime_version=slot.name, runtime_root=slot,
        payload_root=Path(payload["root"]), payload_version=payload["version"],
        environment=environment,
        require_selected=require_selected,
    )
    if __version__ != runtime.runtime_version:
        raise PermissionError("watch loaded package version differs from the completed slot")
    if _running_slot(installation) != slot:
        raise PermissionError("watch running interpreter changed during validation")
    _require_loaded_modules(slot)
    return runtime


@dataclass(frozen=True)
class WatchInvocation:
    installation: WatchInstallation
    runtime: WatchRuntime
    raw_context: str

    @classmethod
    def capture(cls, *, require_selected: bool = False) -> WatchInvocation | None:
        raw_context = os.environ.get("COPILOT_EXTENSIONS_CONTEXT", "")
        if not raw_context:
            return None
        root = Path(os.environ.get("AGENT_RT_ROOT", ""))
        payload = Path(os.environ.get("COPILOT_PLUGIN_ROOT", ""))
        if (
            not root.is_absolute() or root.name != PLUGIN_ID
            or root.parent.name != "plugins"
            or root.parent.parent.parent.name != "marketplaces"
            or not payload.is_absolute()
        ):
            raise PermissionError("watch explicit context requires canonical invocation roots")
        durable = root.parent.parent.parent.parent
        # Use the same OS-account-home policy as canonical installation governance,
        # never an inherited HOME pointing at another installation cell.
        _, profile = api._current_environment(
            environment=os.environ, os_profile=None, platform=None, wsl_distro=None,
        )
        validated = api.validate_context_receipt(
            raw_context, durable, expected_plugin_id=PLUGIN_ID,
            expected_payload_root=payload, expected_cell_root=root.parent.parent,
        )
        installation = WatchInstallation.capture(
            receipt=Path(validated["installReceipt"]), plugin_root=root,
            payload_root=payload, durable_home=durable, os_profile=profile,
        )
        return cls(
            installation, capture_running(installation, require_selected=require_selected),
            raw_context,
        )

    def require_current(self) -> None:
        installation = self.fresh_installation()
        if capture_running(installation, environment={}) != self.runtime:
            raise PermissionError("watch invocation running build changed")

    def fresh_installation(self) -> WatchInstallation:
        """Rebind current governance in this known cell, not the old launch payload."""
        installation = self.fresh_identity()
        installation.require_current(environment={})
        return installation

    def fresh_identity(self) -> WatchInstallation:
        """Read the current known-cell receipt without authorizing effects."""
        validated = api.validate_context_receipt(
            self.installation.receipt, self.installation.durable_home,
            expected_plugin_id=PLUGIN_ID,
            expected_marketplace_id=self.installation.marketplace_id,
            expected_cell_root=self.installation.plugin_root.parent.parent, environment={},
        )
        if (
            not api.paths_equal(validated["stateRoot"], self.installation.state_root)
            or not api.paths_equal(validated["runRoot"], self.installation.run_root)
        ):
            raise PermissionError("watch invocation state or run root changed")
        installation = WatchInstallation.capture(
            receipt=self.installation.receipt, plugin_root=self.installation.plugin_root,
            payload_root=Path(validated["payloadRoot"]),
            durable_home=self.installation.durable_home,
            os_profile=self.installation.os_profile, environment={},
        )
        return installation

    def instance(self, *, instance_id: str | None = None) -> WatchInstance:
        self.require_current()
        pid = os.getpid()
        birth = native_start_time(pid)
        if birth is None:
            raise ProcessLookupError("watch running process lacks native birth evidence")
        return WatchInstance(
            self.runtime, pid, birth, str(uuid4()) if instance_id is None else instance_id,
        )

    def peer_prefix(self, peer_launch: ModuleType) -> list[str]:
        """Compose same-cell authentication without writing into its snapshot."""
        self.require_current()
        prefix = peer_launch.launch_prefix(
            PLUGIN_ID, self.installation.plugin_root,
            str(self.installation.receipt), "agent-worktrees",
        )
        return prefix if "-B" in prefix[1:3] else [prefix[0], "-B", *prefix[1:]]

    def snapshot_peer_prefix(self) -> list[str]:
        """Retain immutable launcher code, never its current-governance verdict."""
        self.require_current()
        path = (
            Path(self.installation.evidence()["snapshotsRoot"])
            / self.runtime.snapshot_id / "src" / "agent_pull_requests" / "_peer_launch.py"
        )
        return self.peer_prefix(_snapshot_peer_launcher(path))


@dataclass(frozen=True)
class StandaloneInvocation:
    installation: StandaloneInstallation
    runtime: StandaloneWatchTarget

    @classmethod
    def capture(cls) -> StandaloneInvocation:
        target = StandaloneWatchTarget.capture(deadline=time.monotonic() + 120)
        _require_modules(target.runtime_root)
        return cls(StandaloneInstallation(target.root), target)

    def fresh_identity(self) -> StandaloneInstallation:
        self.installation.read_identity()
        return self.installation

    fresh_installation = fresh_identity

    def require_current(self) -> None:
        self.runtime.require_identity(self.installation)

    def instance(self, *, instance_id: str | None = None) -> WatchInstance:
        self.require_current()
        pid = os.getpid()
        birth = native_start_time(pid)
        if birth is None:
            raise ProcessLookupError("watch running process lacks native birth evidence")
        return WatchInstance(self.runtime, pid, birth, str(uuid4()) if instance_id is None else instance_id)

    def snapshot_peer_prefix(self) -> list[str]:
        raise PermissionError("standalone watch has no installed authentication provider binding")


def capture_command(command: str, *, passive: bool) -> WatchInvocation | StandaloneInvocation | None:
    from .watch_application import standalone_root

    if command in {"__source-start", "serve", "watch", "restart", "stop"} and standalone_root() is not None:
        return StandaloneInvocation.capture()
    if command == "__source-start":
        raise PermissionError("watch installation callback requires the selected standalone application")
    return WatchInvocation.capture(require_selected=not passive)
