"""Core install driver (Phase 2 — drive the harness's OWN install flow).

The Worktree Manager does **not** reimplement the agent-worktrees install — it
locates and *calls* the plugin's own ``scripts/install.{ps1,sh} install``, which
builds the shared runtime (``~/.agent-worktrees/``), the venv, and the
``~/.local/bin`` binstubs. This keeps the dependency-free boundary: the installer
knows *how to invoke* the core, not how the core works.

Detection uses Manager's shared read-only installed-runtime resolver. Directory
and global-binstub presence remain diagnostic facts, not proof of a selected
complete runtime. A partial install is repaired by re-running the real installer.
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from agent_procutil import no_window_kwargs

from .catalog import find_repo_root
from .prereqs import bootstrap_python
from . import agent_plugin_runtime


def _home() -> Path:
    return Path(os.environ.get("AGENT_HOME") or os.environ.get("USERPROFILE") or os.path.expanduser("~"))


def runtime_dir(home: Path | None = None) -> Path:
    return (home or _home()) / ".agent-worktrees"


def _binstub_names() -> tuple[str, ...]:
    return ("agent-worktrees", "agent-worktrees.cmd", "agent-worktrees.ps1")


def global_binstub(home: Path | None = None) -> Path | None:
    """The installed global agent-worktrees binstub in ~/.local/bin, if present."""
    local_bin = (home or _home()) / ".local" / "bin"
    for name in _binstub_names():
        p = local_bin / name
        if p.exists():
            return p
    return None


@dataclass(frozen=True)
class CoreStatus:
    """Whether the agent-worktrees core is installed on this machine."""

    #: "installed" | "partial" | "absent"
    state: str
    runtime_present: bool
    venv_present: bool
    binstub: str | None
    runtime_dir: str

    @property
    def installed(self) -> bool:
        return self.state == "installed"


def _diagnostic_runtime_dir(home: Path | None = None) -> Path:
    """Return the selected runtime directory for diagnostics when no complete slot resolved."""
    resolved_home = home or _home()
    legacy = runtime_dir(resolved_home)
    if os.environ.get("COPILOT_EXTENSIONS_CONTEXT", "").strip():
        return legacy
    from .application_footprints import install_footprint
    from .footprint_follow import selected_root

    try:
        followed = selected_root(legacy, home=resolved_home)
        if followed is not None:
            return followed
        if (
            install_footprint(resolved_home) == "new"
            and not os.path.lexists(resolved_home / ".copilot-extensions" / "marketplaces")
        ):
            return resolved_home / ".copilot-extensions" / "apps" / "agent-worktrees"
    except (OSError, ValueError):
        pass
    return legacy


def core_status(home: Path | None = None) -> CoreStatus:
    # A read-only discovery may use the selected shared application: a clean
    # new-footprint install has no footprint-migration receipt to follow.
    slot = agent_plugin_runtime.resolve_installed_plugin_slot(
        "agent-worktrees", allow_shared_application=True,
        **({"environment": {**os.environ, "AGENT_HOME": str(home)}} if home is not None else {}),
    )
    rt = slot.parent.parent if slot is not None else _diagnostic_runtime_dir(home)
    venv = slot is not None or (rt / ".venv").exists() or (rt / "versions").exists()
    runtime_present = rt.is_dir()
    stub = global_binstub(home)
    have_stub = stub is not None
    if slot is not None:
        state = "installed"
    elif runtime_present or have_stub:
        state = "partial"
    else:
        state = "absent"
    return CoreStatus(
        state=state,
        runtime_present=runtime_present,
        venv_present=venv,
        binstub=str(stub) if stub else None,
        runtime_dir=str(rt),
    )


def _is_checkout(d: Path) -> bool:
    """True if ``d`` looks like a copilot-extensions checkout root."""
    return (d / ".github" / "plugin" / "marketplace.json").is_file() and (
        (d / "plugins").is_dir() or (d / "apps").is_dir()
    )


def resolve_checkout() -> Path | None:
    """Find a copilot-extensions checkout to drive the core install from.

    Order: the **current directory** (walk up, git-style) → the **bootstrap's own
    clone** at ``<root>/staging`` (always a full ce checkout after the one-line
    bootstrap). Unlike ``catalog.find_repo_root()`` alone — whose default start is
    *this package's installed slot*, so it sees neither cwd nor staging — this lets
    ``setup`` drive the real installer right after a bootstrap with no extra step
    (cd into, or separately clone, a checkout).
    """
    cwd_root = find_repo_root(Path.cwd())
    if cwd_root is not None:
        return cwd_root
    from .self_install import default_root

    staging = default_root() / "staging"
    return staging if _is_checkout(staging) else None


def install_script(
    repo_root: Path | None = None,
    *,
    platform_name: str | None = None,
) -> Path | None:
    """Locate agent-worktrees' own installer for this OS under dual layout.

    Delegates to ``dual_layout.resolve_install_entrypoint`` so ``apps/worktrees/``
    is preferred when present and legacy ``plugins/agent-worktrees/`` remains a
    fallback. Requires a checkout (resolved from cwd or bootstrap staging when
    not given).
    """
    from . import dual_layout

    root = repo_root or resolve_checkout()
    if root is None:
        return None
    plat: dual_layout.PlatformKind | None = None
    if platform_name == "win32":
        plat = "win32"
    elif platform_name == "linux":
        plat = "linux"
    elif platform_name is not None:
        raise ValueError(f"Unsupported platform_name: {platform_name!r}")
    return dual_layout.resolve_install_entrypoint(root, "agent-worktrees", platform_name=plat)


def install_command(
    repo_root: Path | None = None,
    *,
    platform_name: str | None = None,
) -> list[str] | None:
    """The concrete command that drives the core install, or None if the real
    installer can't be located (no checkout)."""
    script = (
        install_script(repo_root)
        if platform_name is None
        else install_script(repo_root, platform_name=platform_name)
    )
    if script is None:
        return None
    if script.suffix == ".ps1":
        return [
            "pwsh", "-NoProfile", "-File", str(script), "install",
            "-BootstrapPython", bootstrap_python(),
        ]
    return ["bash", str(script), "install"]


@dataclass(frozen=True)
class CoreInstallResult:
    planned_command: list[str] | None
    ran: bool
    returncode: int | None = None
    reason: str | None = None


def install_core(
    *,
    repo_root: Path | None = None,
    dry_run: bool = True,
    home: Path | None = None,
) -> CoreInstallResult:
    """Drive the harness's own core install.

    Idempotent: if the core is already fully installed this is a no-op (unless a
    re-run is forced by a ``partial`` state, which the caller decides). Dry-run by
    default — nothing executes unless ``dry_run=False``.
    """
    status = core_status(home)
    cmd = install_command(repo_root)
    if status.installed:
        return CoreInstallResult(planned_command=cmd, ran=False, reason="already-installed")
    if cmd is None:
        return CoreInstallResult(
            planned_command=None, ran=False,
            reason="no-installer (need a copilot-extensions checkout to run the real install)",
        )
    if dry_run:
        return CoreInstallResult(planned_command=cmd, ran=False, reason="dry-run")
    try:
        r = subprocess.run(
            cmd,
            stdout=sys.stdout, stderr=sys.stderr,
            env={**os.environ, "COPILOT_EXTENSIONS_BOOTSTRAP_PYTHON": bootstrap_python()},
            **no_window_kwargs(),
        )  # noqa: S603 (installer-owned, no shell)
        return CoreInstallResult(planned_command=cmd, ran=True, returncode=r.returncode)
    except OSError as exc:  # pragma: no cover - environment dependent
        return CoreInstallResult(planned_command=cmd, ran=False, reason=str(exc))
