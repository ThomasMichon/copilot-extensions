"""Constants, errors and value types of the ``versioned-python-tool`` manager.

Private to ``managed_python_tool``, which re-exports the public names unchanged.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any



MANAGER = "versioned-python-tool"
PLATFORMS = frozenset({"windows", "linux", "wsl"})
#: Exported by the ``agent-machines`` launcher: the payload (plugin) directory it runs from.
PAYLOAD_ROOT_ENV = "AGENT_MACHINES_PAYLOAD_ROOT"
OWNER_FILE = ".agent-machines-tool.json"
STAGING_DIR = "staging"
#: Content-addressed stdlib launcher directories; ``launcher`` is the single directory of earlier builds.
LAUNCHERS_DIR = "launchers"
LEGACY_LAUNCHER_DIR = "launcher"
_LAUNCHER_REF = re.compile(r"[\\/](launchers[\\/][0-9a-f]{16}|launcher)[\\/]launcher\.py")
#: What the vendored kernel leases leave behind in an otherwise empty root (never deleted).
_LEASE_DIR = re.compile(r"\.[a-z]+-leases")

#: Declaration fields this manager accepts (besides the common resource fields).
_COMMON_FIELDS = frozenset({
    "type", "id", "manager", "platforms", "gate", "owner", "maintenance_safe", "authority", "state",
})
_OPTION_FIELDS = ("install_root", "bin_dir", "python")
_FIELDS = _COMMON_FIELDS | {"source", "entry_points", *_OPTION_FIELDS}
#: Pin/compat fields of other managers: the version comes from the project itself.
_REJECTED = ("version", "minimum_version", "blocked_versions", "pin", "unpin", "process_guard")

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_SLOT_VERSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
#: An interpreter request (a version, specifier list or uv request key) that the launchers can
#: embed literally in cmd and sh: no quoting, expansion or command characters.
_REQUEST = re.compile(r"[A-Za-z0-9.,<>=!~*+_][A-Za-z0-9.,<>=!~*+_ -]*")

#: The prepared-only lookup each launch runs (``agent_procutil.managed_python.resolve_runtime_python``
#: and ``runtime_application_binstubs.slot_binstubs`` flags): never a download, a project, a config
#: file, the network or a virtual environment.
FIND_ARGS = (
    "python", "find", "--system", "--no-project", "--managed-python", "--no-python-downloads",
    "--offline", "--no-config",
)
#: Launch exit codes (pin failures exit 75): no prepared managed Python for the request, no active
#: version, the selected slot's prepared environment is broken, uv is not on PATH.
EXIT_UNAVAILABLE = 69
EXIT_NO_VERSION = 70
EXIT_BROKEN_SLOT = 78
EXIT_NO_UV = 127
#: The construction protocol, part of every slot's identity: a slot built by an earlier protocol
#: (one that could rest on a system Python) never matches, so it is rebuilt, not reused.
CONSTRUCTION = "managed-python/1"
UV_QUERY_TIMEOUT_S = 10.0
#: The PATH-only uv a launcher resolved, handed to its stdlib launcher so admission asks that
#: same uv (the launcher removes it before the tool starts).
TOOL_UV_ENV = "AGENT_MACHINES_TOOL_UV"
#: An ``X.Y`` request: on Windows it is pinned to the engine's exact managed patch (RedirectionGuard).
_MINOR_REQUEST = re.compile(r"\d+\.\d+")
ENGINE_QUERY_TIMEOUT_S = 120.0

LOCK_NAME = "install"
LOCK_KIND = "reconcile"
LOCK_TIMEOUT_S = 300.0
CONSTRUCTION_TIMEOUT_S = 60.0
CHILD_TIMEOUT_S = 600.0
OWNER_PREFIX = "agent-machines versioned-python-tool"

#: The runtime helper family copied next to the launcher (one module imports the rest).
RUNTIME_FILES = (
    "versioned_runtime.py", "versioned_runtime_leases.py", "versioned_runtime_source.py",
    "versioned_runtime_identity.py", "versioned_runtime_fingerprint.py",
    "versioned_runtime_construction.py", "versioned_runtime_publication.py",
    "versioned_runtime_cache.py",
)
#: Everything this manager loads or copies from a ``scripts`` directory.
_REQUIRED_HELPERS = (*RUNTIME_FILES, "installer_engine_process.py", "installer-engine.ps1")
#: The installer engine's Windows venv construction (signed managed base, RedirectionGuard retry).
ENGINE_SCRIPT = "installer-engine.ps1"

_SKIP_DIRS = frozenset({
    "__pycache__", ".git", ".venv", "venv", "build", "dist", ".pytest_cache", ".mypy_cache",
    ".ruff_cache", ".tox",
})

class ToolError(Exception):
    """A reconcile failure; the previously selected generation is untouched."""


class Blocked(ToolError):
    """Refused before any change (foreign launcher, contention, no uv)."""


class ChildFailed(ToolError):
    """A child exited non-zero, timed out or could not start; its tree is confirmed stopped."""


class Unconfirmed(ToolError):
    """A child's process tree could not be confirmed stopped: nothing is switched or deleted."""


class _NotReusable(ToolError):
    """An existing generation matches by fingerprint but does not verify; build a new one instead."""


@dataclass
class Published:
    """The launchers one run wrote, so a failed run can put the shared directory back."""

    created: dict[Path, str] = field(default_factory=dict)  # path -> entry
    replaced: dict[Path, tuple[str, bytes]] = field(default_factory=dict)  # path -> (entry, old bytes)


@dataclass(frozen=True)
class Outcome:
    """What a reconcile did, independent of the resource-result type."""

    action: str  # none | install | update | repair | blocked | error | skip
    changed: bool = False
    detail: str = ""
    reason: str | None = None

    def as_result(self, dry_run: bool) -> tuple[bool, bool, str, dict[str, Any]]:
        """The ``ResourceResult`` fields: ``(changed, dry_run, action, extra keyword fields)``."""
        if self.action == "skip":
            return False, dry_run, "skip", {"skipped_reason": self.reason}
        if self.action == "blocked":
            return False, dry_run, "blocked", {"detail": self.detail, "blocked_reason": self.reason}
        if self.action == "error":
            return True, False, "error", {"detail": self.detail}
        return self.changed, dry_run, self.action, {"detail": self.detail}


@dataclass(frozen=True)
class ToolSpec:
    name: str
    source: Path
    entry_points: tuple[str, ...]
    root: Path
    bin_dir: Path
    python: str | None
    scripts: Path | None = None  # the helper directory in use (``_scripts_dir``)


@dataclass(frozen=True)
class Custody:
    """The construction custody ``run_owned`` needs to keep a candidate slot owned."""

    runtime: ModuleType
    root: Path
    generation: str
    descriptor: int


@dataclass(frozen=True)
class Plan:
    action: str
    current: str | None
