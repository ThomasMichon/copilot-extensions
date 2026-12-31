"""Bounded callback copy inventories and actual-outcome helper settlement."""
from __future__ import annotations

import os
from pathlib import Path
import sys
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from versioned_runtime_publication import CopyBinding

import versioned_runtime as runtime

HOOKS = (
    "versioned_runtime.py", "versioned_runtime_leases.py", "versioned_runtime_construction.py",
    "versioned_runtime_source.py", "versioned_runtime_readiness.py", "versioned_runtime_publication.py",
    "killswitch_mutation.py",
    "session-conduct.ps1", "session-conduct.sh", "session-machine.ps1", "session-machine.sh",
    "bootstrap-killswitch-json-query.awk", "bootstrap-killswitch-uv.sh",
    "bootstrap-killswitch-python-version.txt",
    "bootstrap-killswitch-guard.ps1", "bootstrap-killswitch-guard.sh",
    "bootstrap-check.ps1", "bootstrap-check.sh", "project-hooks.ps1", "project-hooks.sh",
    "register-nudge.ps1", "register-nudge.sh", "register-session.ps1", "register-session.sh",
    "deregister-session.ps1", "deregister-session.sh", "footprint-paths.ps1", "anchor-hygiene-check.ps1",
    "anchor-hygiene-check.sh", "provision-check.ps1", "provision-check.sh", "statelessness_guard.py",
    "guarded_anchor_map.py", "cross_repo_guard.py", "posix_heredoc_parser.py", "anchor_shell_parser.py", "anchor_registry.py", "anchor_write_guard.py", "pr_supersede_guard.py",
    "registry_root.py", "nudge_status.py", "bind_nudge.py", "hook_runtime.py", "hook_process_identity.py", "hook_pre_relevance.py", "hook_pre_policy.py", "hook_policy_process.py",
    "hook_lifecycle_runtime.py", "hook_native_tool.py", "hook_telemetry.py", "native_source_context.py",
    "pretool_killswitch.py", "hook_client.py",
    "path_first_guidance.py", "session_catalog_consolidator.py", "session_dynamic_guidance.py",
    "managed_session.py", "tool_call_forms.py", "managed-session.ps1", "managed-session.sh", "execution_platform.py",
    "hook_resident_selection.py", "resident-handover.ps1", "resident-handover.sh",
    "managed_project_identity.py", "remote_identity.py",
    "hook-read-policy.json", "versioned_runtime_native.ps1", "pre-tool-hook.ps1", "post-tool-hook.ps1", "hook-facts.ps1", "terminal_probe.py", "bind-nudge.sh", "bind-nudge.ps1",
)
SETUP = (
    "default-setup.ps1", "default-setup.sh", "launch-command.ps1", "launch-command.sh",
    "native-seed-boundary.ps1",
    "native-seed-process.ps1", "native-seed-process.cs",
    "native-seed-reply.sh",
    "native-seed-boundary.sh",
    "native-seed-setup.sh",
    "reconcile-machine-settings.ps1", "reconcile-machine-settings.sh",
)
TOOLS = (
    "agent-worktrees-update-entry.sh",
    "agent-worktrees-update-entry.ps1",
    "agent-worktrees-update-json.awk",
    "agent-worktrees",
    "agent-worktrees.cmd",
    "agent-worktrees.ps1",
)


def declared_copies(
    content: Path, root: Path, scope: str, shell: str, contextual: bool,
) -> list[dict[str, Any]]:
    """The owner's allowlist, not authority inferred from callback output."""
    publication = runtime._runtime_component("versioned_runtime_publication")
    result = []

    def add(
        source: Path, target: Path, executable: bool, noop: bool = False, *, required: bool = False,
    ) -> None:
        state = publication.state_path(source, owned=False)
        if state is None:
            if required:
                raise ValueError(f"Required callback source is missing: {source}")
            return
        result.append({"source": str(source), "target": str(target), "digest": state.digest,
                       "executable": executable, "normalized_noop": noop})

    for name in ("resolve-runtime.ps1", "resolve-runtime.sh"):
        add(content / "scripts" / name, root / "bin" / name, shell == "sh", required=True)
    if (content / "bin" / "terminal-launch.ps1").is_file():
        add(content / "bin" / "terminal-launch.ps1", root / "bin" / "terminal-launch.ps1", False)
        add(content / "scripts" / "daemon_instances.ps1", root / "scripts" / "daemon_instances.ps1", False)
        add(content / "scripts" / "daemon_instance_runtime.pyz", root / "scripts" / "daemon_instance_runtime.pyz", False)
    if scope == "wrappers":
        for name in HOOKS:
            source = (content / "src/agent_worktrees" if name == "native_source_context.py"
                      else content / "scripts") / name
            add(source, root / "bin" / name, shell == "sh")
        for source in sorted((content / "scripts/conduct").glob("*.md")):
            add(source, root / "bin/conduct" / source.name, False)
        for name in SETUP:
            add(content / "scripts" / name, root / "scripts" / name, shell == "sh")
    if not contextual:
        for name in (
            "update_controller_probe.py",
            "installation-context/shell-caller-owned.ps1",
            "installation-context/daemon_instance_runtime.pyz",
        ):
            add(content / "scripts" / name, root / "bin" / name, shell == "sh", required=True)
        home = Path(os.environ.get("USERPROFILE") or Path.home()) if os.name == "nt" else Path.home()
        for name in TOOLS:
            source = (
                content / "scripts/installation-context/json-query.awk"
                if name == "agent-worktrees-update-json.awk" else content / "bin" / name
            )
            add(source, home / ".local/bin" / name, shell == "sh",
                shell == "ps1", required=True)
    return result


def parse_copies(plan: dict[str, Any]) -> list[CopyBinding]:
    publication = runtime._runtime_component("versioned_runtime_publication")
    raw = Path(plan["copies"]).read_bytes()
    fields = raw.decode("utf-8").split("\0")
    if not raw.endswith(b"\0") or (len(fields) - 1) % 4:
        raise ValueError("Callback copy inventory is incomplete")
    observed = {}
    for index in range(0, len(fields) - 1, 4):
        source, target, executable, noop = fields[index:index + 4]
        if executable not in ("0", "1") or noop not in ("0", "1"):
            raise ValueError("Callback copy policy is invalid")
        source_path, target_path = Path(source), Path(target)
        if not source_path.is_absolute() or not target_path.is_absolute():
            raise ValueError("Callback copy paths are not absolute")
        if source_path != publication.absolute(source_path) or target_path != publication.absolute(target_path):
            raise ValueError("Callback copy paths are aliased")
        key = os.path.normcase(str(target_path))
        if key in observed:
            raise ValueError("Callback copy target is duplicated")
        observed[key] = (str(source_path), executable == "1", noop == "1")
    expected = {
        os.path.normcase(item["target"]):
        (item["source"], item["executable"], item["normalized_noop"]) for item in plan["bindings"]
    }
    if observed != expected:
        raise ValueError("Callback copy inventory differs from its declared scope")
    return [
        publication.CopyBinding(Path(item["source"]), Path(item["target"]), item["digest"],
                                item["executable"], item["normalized_noop"])
        for item in plan["bindings"]
    ]


class HelperPublication:
    def __init__(self, transaction: Any, directory: Path, metadata: dict[Path, tuple[int, int]]) -> None:
        self.transaction, self.directory, self.metadata = transaction, directory, metadata

    def verify(self) -> None:
        self.transaction.verify()

    def rollback(self) -> None:
        try:
            self.transaction.rollback()
        finally:
            print(f"Helper recovery evidence retained: {self.directory}", file=sys.stderr)

    def keep(self) -> None:
        """Never turn live settlement into a mutable-source cleanup failure."""
        publication = runtime._runtime_component("versioned_runtime_publication")
        try:
            for path, identity in self.metadata.items():
                state = publication.state_path(path, private=True)
                if state is None or (state.device, state.inode) != identity:
                    raise ValueError(f"Helper metadata changed before cleanup: {path}")
            self.transaction.verify()
            for path, before in self.transaction.backups.items():
                if publication.state_path(path) != before:
                    raise ValueError(f"Helper backup changed before cleanup: {path}")
            self.transaction.keep()
            if self.transaction.context.exists() or any(path.exists() for path in self.transaction.receipts):
                return
            for path, identity in self.metadata.items():
                state = publication.state_path(path, private=True)
                if state is None or (state.device, state.inode) != identity:
                    raise ValueError(f"Helper metadata changed during cleanup: {path}")
                path.unlink()
            self.directory.rmdir()
        except (OSError, ValueError) as error:
            self.transaction._release()
            print(f"Helper evidence retained after live settlement: {self.directory}: {error}", file=sys.stderr)


def publish(
    plan: dict[str, Any], directory: Path, metadata: dict[Path, tuple[int, int]],
    validate_inputs: Callable[[], None],
) -> HelperPublication:
    publication = runtime._runtime_component("versioned_runtime_publication")
    copies = Path(plan["copies"])
    before = publication.state_path(copies, private=True)
    bindings = parse_copies(plan)

    def recheck() -> None:
        validate_inputs()
        if publication.state_path(copies, private=True) != before:
            raise ValueError("Callback copy inventory changed before settlement")

    transaction = publication.CopyPublication(
        Path(plan["root"]), directory, bindings, validate_inputs=recheck,
    ).publish()
    return HelperPublication(transaction, directory, metadata)
