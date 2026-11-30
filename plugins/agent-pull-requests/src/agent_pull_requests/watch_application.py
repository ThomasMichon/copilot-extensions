"""Read a standalone PR application target, without claiming watch writer custody."""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
import importlib.util
import os
from pathlib import Path
import re
import stat
import sys
import time
import threading
from types import ModuleType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .watch_installation import WatchInstallation

from zdd.cutover_lock import CutoverLock


_NAME = "agent-pull-requests"
_ENTRY = "agent_pull_requests.__main__:main"
_reader_lock = threading.RLock()


def standalone_root() -> Path | None:
    """Locate this installed application's namespace, not its selected writer."""
    prefix = Path(sys.prefix)
    slot = prefix.parent
    root = slot.parent.parent
    if prefix.name != ".venv" or slot.parent.name != "versions" or root.parent.name != "apps":
        return None
    if (
        not prefix.is_absolute() or root.name != _NAME
        or not Path(__file__).resolve().is_relative_to(prefix.resolve())
        or os.environ.get("COPILOT_EXTENSIONS_CONTEXT")
    ):
        raise PermissionError("standalone watch installation identity is unresolved")
    for directory in (root, slot.parent, slot, prefix):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise PermissionError("watch target requires an ordinary application slot")
    configured = os.environ.get("AGENT_PULL_REQUESTS_HOME")
    if configured is not None and (not Path(configured).is_absolute() or not root.samefile(configured)):
        raise PermissionError("watch application root differs from its executing slot")
    if os.name == "nt" and str(root).startswith("\\\\?\\"):
        ordinary = str(root)[4:]
        if ordinary.startswith("UNC\\"):
            ordinary = "\\\\" + ordinary[4:]
        candidate = Path(ordinary)
        if not candidate.is_absolute() or not candidate.samefile(root):
            raise PermissionError("standalone watch root has no matching ordinary path")
        return candidate
    return root


@dataclass(frozen=True)
class StandaloneWatchTarget:
    root: Path
    slot: Path
    python: Path
    source_commit: str
    profile_lock_id: str

    @property
    def runtime_version(self) -> str:
        return self.slot.name

    @property
    def runtime_root(self) -> Path:
        return self.slot / ".venv"

    def require_identity(self, installation: StandaloneInstallation | WatchInstallation, *,
                         environment: Mapping[str, str] | None = None,
                         require_selected: bool = False) -> None:
        if not isinstance(installation, StandaloneInstallation):
            raise PermissionError("standalone watch runtime requires an application installation")
        installation.read_identity(environment=environment)
        if installation.root != self.root:
            raise PermissionError("watch runtime belongs to another installation")
        deadline = time.monotonic() + 120
        fresh = (self.capture(deadline=deadline) if require_selected else
                 self.retained(self.evidence(), deadline=deadline))
        if fresh != self:
            raise PermissionError("watch runtime completion evidence changed")

    require_current = require_identity

    @contextmanager
    def transaction(self, *, deadline: float) -> Iterator[CutoverLock]:
        from .watch_installation import watch_transaction
        from .watch_storage import state_dir

        def revalidate() -> None:
            if self != self.capture(deadline=deadline):
                raise PermissionError("standalone watch target changed during admission")

        state = state_dir()
        if state != self.root / "state":
            raise PermissionError("watch transaction belongs to a different namespace")
        with watch_transaction(
            state, timeout=deadline - time.monotonic(), validate=revalidate,
        ) as guard:
            yield guard

    @classmethod
    def capture(cls, *, deadline: float) -> StandaloneWatchTarget:
        with cls._reader() as reader:
            source = reader.qualify_installed_application(
                Path(sys.prefix).parent, component=_NAME, command=_NAME, entry_point=_ENTRY,
                deadline=deadline,
            )
            root = standalone_root()
            if root is None or not root.samefile(source.root):
                raise PermissionError("selected watch root differs from the executing application")
            return cls(root, source.slot, source.python, source.identity.source_commit,
                       source.profile_lock_id)

    def evidence(self) -> dict[str, str]:
        return {
            "kind": "standalone-application", "component": _NAME,
            "applicationRoot": str(self.root), "generation": self.slot.name,
            "sourceCommit": self.source_commit, "profileLockId": self.profile_lock_id,
        }

    @classmethod
    def journal_identity(cls, evidence: object) -> StandaloneWatchTarget:
        """Decode a historical build name. This is not qualification for a live operation."""
        root = standalone_root()
        if (
            root is None or not isinstance(evidence, dict)
            or set(evidence) != {"kind", "component", "applicationRoot", "generation", "sourceCommit", "profileLockId"}
            or not all(isinstance(value, str) for value in evidence.values())
            or evidence["kind"] != "standalone-application" or evidence["component"] != _NAME
            or Path(evidence["applicationRoot"]) != root
            or not re.fullmatch(r"[0-9][A-Za-z0-9._+-]*", evidence["generation"])
            or not re.fullmatch(r"[0-9a-f]{40}", evidence["sourceCommit"])
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", evidence["profileLockId"])
        ):
            raise PermissionError("watch journal does not name this standalone installation")
        slot = root / "versions" / evidence["generation"]
        python = slot / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        return cls(root, slot, python, evidence["sourceCommit"], evidence["profileLockId"])

    @classmethod
    def retained(cls, evidence: object, *, deadline: float) -> StandaloneWatchTarget:
        expected = cls.journal_identity(evidence)
        with cls._reader() as reader:
            source = reader.qualify_retained_application(
                expected.slot.name, component=_NAME, command=_NAME, entry_point=_ENTRY,
                source_commit=expected.source_commit, profile_lock_id=expected.profile_lock_id,
                deadline=deadline,
            )
            if not expected.root.samefile(source.root):
                raise PermissionError("retained watch root differs from the executing application")
            target = cls(expected.root, source.slot, source.python, source.identity.source_commit,
                         source.profile_lock_id)
        if target.evidence() != evidence:
            raise PermissionError("retained watch target differs from its journal")
        return target

    @staticmethod
    @contextmanager
    def _reader() -> Iterator[ModuleType]:
        prefix = Path(sys.prefix)
        slot = prefix.parent
        root = standalone_root()
        if root is None or not sys.flags.isolated or not sys.dont_write_bytecode:
            raise PermissionError("watch target requires its installed standalone application")
        path = slot / "install.py"
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
            raise PermissionError("watch application installer must be an ordinary file")
        spec = importlib.util.spec_from_file_location("_pr_watch_application_reader", path)
        if spec is None or spec.loader is None:
            raise ImportError("standalone application reader is unavailable")
        reader = importlib.util.module_from_spec(spec)
        # The installed reader delegates through sys.modules[__name__].
        with _reader_lock:
            prior = sys.modules.get(spec.name)
            sys.modules[spec.name] = reader
            try:
                spec.loader.exec_module(reader)
                yield reader
            finally:
                if prior is None:
                    sys.modules.pop(spec.name, None)
                else:
                    sys.modules[spec.name] = prior


@dataclass(frozen=True)
class StandaloneInstallation:
    root: Path

    @property
    def state_root(self) -> Path:
        return self.root / "state"

    @property
    def run_root(self) -> Path:
        return self.state_root

    def evidence(self) -> dict[str, str]:
        return {"kind": "standalone-application", "component": _NAME,
                "applicationRoot": str(self.root)}

    def read_identity(self, *, environment: Mapping[str, str] | None = None) -> dict[str, str]:
        from .watch_storage import state_dir

        if standalone_root() != self.root or state_dir() != self.state_root:
            raise PermissionError("watch installation namespace changed")
        return self.evidence()

    require_current = read_identity
    require_cleanup = read_identity

    @contextmanager
    def transaction(self, *, timeout: float, environment: Mapping[str, str] | None = None
                    ) -> Iterator[CutoverLock]:
        target = StandaloneWatchTarget.capture(deadline=(deadline := time.monotonic() + timeout))
        self.read_identity()
        with target.transaction(deadline=deadline) as guard:
            yield guard
