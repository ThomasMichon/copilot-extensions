"""Inert selected installations and strict read-only protocol replies."""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_machines import manager_selection

LEGACY_HELP = (
    "usage: worktree-manager [--version] [--help] <command>\n\ncommands:\n"
    "  --project NAME         launch a registered project\n"
    "  doctor                 read prerequisites\n"
    "  setup                  explicit setup\n"
    "  self-install           explicit installation\n"
    "  update                 update the Manager and harness\n"
    "  projects               list registered projects\n"
    "  repos                  list registered repositories\n"
    "  worktrees              inspect worktrees\n"
    "A bare invocation reads current installation state without changing it.\n"
)
GUARDED_HELP = LEGACY_HELP.replace(
    "  update ", "  automatic-updates      consent and ownership\n  update ", 1,
)
CURRENT_HELP = GUARDED_HELP.replace(
    "  update                 update the Manager and harness\n",
    "  update [--wait|--detach|--supervised-debug]  submit and observe a durable suite update\n"
    "  update --request-status ID [--json]        read a durable request without installing\n"
    "  update --recovery-status|--recover-after-restart [--json]  inspect/settle interrupted work\n",
)


def default_policy() -> dict[str, Any]:
    return {
        "schema": "copilot-extensions.automatic-updates",
        "version": 1,
        "owner": "disabled",
        "provenance": "default",
        "user_disabled": False,
        "interval_seconds": 3600,
        "project": None,
        "external_controller": None,
    }


def ownership_reply(root: Path) -> dict[str, Any]:
    return {
        "schema": "copilot-extensions.automatic-update-observation",
        "version": 1,
        "capabilities": ["ownership-v1", "automatic-trigger-receiver-v1", "unattended-receiver-v1"],
        "automatic_triggers": ["manager", "external", "legacy-agent-machines"],
        "root": str(root),
        "policy": default_policy(),
    }


def install(home: Path, *, retained: bool) -> Path:
    root = home / ".worktree-manager"
    slot = root / "versions/1.2.3"
    payload = slot / "payload" if retained else slot
    package = payload / "src/worktree_manager"
    package.mkdir(parents=True)
    (root / "current-version").write_text("1.2.3\n", encoding="utf-8")
    (payload / "pyproject.toml").write_text('[project]\nversion = "1.2.3"\n', encoding="utf-8")
    (package / "__init__.py").write_text(
        '__version__ = "1.2.3"\nraise RuntimeError("must not import")\n', encoding="utf-8",
    )
    (package / "__main__.py").write_text('raise RuntimeError("must not run")\n', encoding="utf-8")
    if retained:
        (slot / ".install-complete.json").write_text(json.dumps({
            "version": "1.2.3", "completed_at": "2026-01-01T00:00:00Z",
            "pid": 1, "payload_hash": "a" * 64,
        }), encoding="utf-8")
        for name in (
            "runtime_launcher.py", "versioned_runtime.py", "versioned_runtime_leases.py",
            "versioned_runtime_source.py", "versioned_runtime_identity.py",
            "versioned_runtime_construction.py", "versioned_runtime_publication.py",
        ):
            path = slot / ".runtime-bootstrap" / name
            path.parent.mkdir(exist_ok=True)
            path.write_text('raise RuntimeError("must not run")\n', encoding="utf-8")
        python = slot / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        python.parent.mkdir()
        python.write_bytes(b"not an executable runtime\n")
        python.chmod(0o755)
        stub = (
            manager_selection.RETAINED_WINDOWS_SELECTION_STUB if os.name == "nt"
            else manager_selection.RETAINED_POSIX_SELECTION_STUB
        )
    else:
        (slot / ".install-complete").write_bytes(b"")
        stub = (
            manager_selection.WINDOWS_SELECTION_STUB if os.name == "nt"
            else manager_selection.POSIX_SELECTION_STUB
        )
    command = home / ".local/bin" / (
        "worktree-manager.cmd" if os.name == "nt" else "worktree-manager"
    )
    command.parent.mkdir(parents=True)
    command.write_bytes(stub.encode("utf-8"))
    command.chmod(0o755)
    return slot


@dataclass(frozen=True)
class Reply:
    returncode: int = 0
    stdout: str = ""
    stderr: str = ""


@dataclass
class ProtocolRunner:
    selection: manager_selection.ManagerSelection
    help_text: str
    calls: list[list[str]] = field(default_factory=list)
    replies: dict[tuple[str, ...], Reply] = field(default_factory=dict)
    before: Callable[[list[str]], None] | None = None

    def __call__(self, argv: list[str], *, timeout: int) -> Reply:
        assert timeout == 60
        invocation = list(self.selection.invocation)
        assert argv[:len(invocation)] == invocation
        args = argv[len(invocation):]
        assert args in (
            ["--version"], ["--help"], ["automatic-updates", "ownership", "--json"],
        ), "only read-only probes may be dispatched"
        self.calls.append(args)
        if self.before:
            self.before(args)
        if tuple(args) in self.replies:
            return self.replies[tuple(args)]
        if args == ["--version"]:
            return Reply(stdout=f"worktree-manager {self.selection.version}\n")
        if args == ["--help"]:
            return Reply(stdout=self.help_text)
        return Reply(stdout=json.dumps(ownership_reply(self.selection.root)))
