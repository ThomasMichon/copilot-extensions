"""Worktree Manager resolution + bare-invocation dispatch, extracted from
``front_door_cli`` to stay under its own zero-headroom 1000-line cap (same
move already made once before for ``control_plane_providers.py`` -- see that
module's own docstring). ``front_door_cli`` re-exports every public name
here at module level, so every existing ``front_door_cli.<name>`` caller
(``__main__``'s flat re-export block, ``managed_mux_registry.py``, tests)
keeps working unchanged; this is a pure file-boundary move, not an API
change.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shutil
import signal
import subprocess as subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any, Literal, ParamSpec, TypeVar, cast

from . import config as cfg, output
from . import control_plane_providers as _cpp
from . import terminal_launch as _terminal_launch
from .update_events import bounded

_WORKTREE_MANAGER_BIN = "worktree-manager"
_WORKTREE_MANAGER_MIN_PICKER_VERSION = (0, 1, 0, 21)
_WORKTREE_MANAGER_ENGINE_ARGV_ENV = "WORKTREE_MANAGER_ENGINE_ARGV"
_WORKTREE_MANAGER_ROOT_ENV = "WORKTREE_MANAGER_ROOT"
_CONTROL_PLANE_PROVIDER_ENV = "AGENT_WORKTREES_CONTROL_PLANE_PROVIDER"
_WORKTREE_MANAGER_REPO_URL = "https://github.com/ThomasMichon/copilot-extensions"
_WORKTREE_MANAGER_INSTALL_SH = (
    "curl -fsSL https://raw.githubusercontent.com/ThomasMichon/"
    "copilot-extensions/main/worktree-manager/bootstrap.sh | bash"
)
_WORKTREE_MANAGER_INSTALL_PS1 = (
    "iex (irm https://raw.githubusercontent.com/ThomasMichon/"
    "copilot-extensions/main/worktree-manager/bootstrap.ps1)"
)

# See control_plane_providers.py: manifest parsing/discovery and the
# leaked-pytest-tmp_path guard (copilot-extensions#5122).
_ControlPlaneProviderManifest = _cpp._ControlPlaneProviderManifest
_CONTROL_PLANE_PROVIDERS_DIR_ENV = _cpp._CONTROL_PLANE_PROVIDERS_DIR_ENV
_parse_comparable_version = _cpp._parse_comparable_version
_control_plane_providers_dir = _cpp._control_plane_providers_dir
_LeakedTestTmpPathManifestError = _cpp._LeakedTestTmpPathManifestError
_parse_control_plane_provider_manifest = _cpp._parse_control_plane_provider_manifest
_discover_control_plane_provider_manifests = _cpp._discover_control_plane_provider_manifests


_P = ParamSpec("_P")
_T = TypeVar("_T")


def _core() -> ModuleType:
    # Local import: avoids a module-load-time cycle with front_door_cli
    # (which imports this module to re-export its names) -- same seam
    # control_plane_providers.py's own lazy imports already preserve.
    from . import __main__ as core

    return core


def _core_helper(name: str, local: Callable[_P, _T]) -> Callable[_P, _T]:
    candidate = vars(_core()).get(name)
    if callable(candidate) and candidate is not local:
        return cast(Callable[_P, _T], candidate)
    return local


def _select_control_plane_provider_manifest() -> _ControlPlaneProviderManifest | None:
    manifest, _ = _control_plane_provider_selection()
    return manifest


def _control_plane_provider_selection(
    *, directory: Path | None = None, allow_unavailable_application: bool = False,
) -> tuple[_ControlPlaneProviderManifest | None, str]:
    # Preserve the upstream selection result; recovery also binds the standalone
    # machine registry explicitly, as the Terminal-profile consumer already does.
    discover = _core_helper(
        "_discover_control_plane_provider_manifests",
        _discover_control_plane_provider_manifests,
    )
    manifests = discover(directory=directory) if directory is not None else discover()

    def unavailable(manifest: _ControlPlaneProviderManifest) -> bool:
        return bool(getattr(manifest, "binding_unavailable", False)) and not (
            allow_unavailable_application and manifest.layout_bound and _cpp._application_layout_selected()
        )

    selected = os.environ.get(_CONTROL_PLANE_PROVIDER_ENV, "").strip()
    if selected:
        manifest = manifests.get(selected)
        if (
            manifest is None and allow_unavailable_application and selected == _WORKTREE_MANAGER_BIN
            and _cpp._application_layout_selected()
        ):
            return None, ""
        diagnostic = "" if manifest is not None else (
            f"Selected control-plane provider {bounded(selected, 120)!r} is not registered."
        )
        if manifest is not None and unavailable(manifest):
            return None, "Selected Worktree Manager application binstub is unavailable."
        return manifest, diagnostic
    if len(manifests) == 1:
        manifest = next(iter(manifests.values()))
        if unavailable(manifest):
            return None, "Selected Worktree Manager application binstub is unavailable."
        return manifest, ""
    if manifests:
        return None, (
            "Multiple control-plane providers are registered; set "
            f"{_CONTROL_PLANE_PROVIDER_ENV} to select one."
        )
    return None, ""


def _provider_command_display_name(
    manifest: _ControlPlaneProviderManifest,
) -> tuple[str, str]:
    if manifest.provider == _WORKTREE_MANAGER_BIN:
        return f"'{_WORKTREE_MANAGER_BIN}'", f"via {manifest.source_path}"
    return f"registered control-plane provider '{manifest.provider}'", f"via {manifest.source_path}"


def _worktree_manager_path() -> str | None:
    """Compatibility wrapper: the selected provider command's argv[0], if any."""
    manifest = _core_helper(
        "_select_control_plane_provider_manifest", _select_control_plane_provider_manifest
    )()
    return manifest.command[0] if manifest is not None else None


def _windows_powershell_host() -> str:
    """PowerShell host the launch-session.cmd shim picks: pwsh on PATH, else Windows PowerShell."""
    return shutil.which("pwsh") or os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"),
        "System32", "WindowsPowerShell", "v1.0", "powershell.exe",
    )


def _launch_probe_env() -> dict[str, str]:
    """Subprocess env for Manager/launch probes."""
    env = {**os.environ, "PYTHONUTF8": "1"}
    env.pop("PYTHONHOME", None)
    env.pop("UV_INTERNAL__PYTHONHOME", None)
    return env


def _bind_application_command_environment(command: list[str], env: dict[str, str]) -> None:
    if (
        command and Path(command[0]) == _cpp._application_binstub_path()
        and _cpp._application_layout_selected()
    ):
        env[_WORKTREE_MANAGER_ROOT_ENV] = str(_cpp._registered_manager_root())


def _safe_probe_diagnostic(
    text: str | bytes, limit: int = 2048, *, tail: bool = True,
) -> str:
    from ._lifecycle_human.redact import redact

    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")
    text = re.sub(
        r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))", "", text,
    )
    text = re.sub(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/@]*@", r"\1***@", text)
    text = re.sub(
        r"(?i)\b([a-z][a-z0-9+.-]*://)[^/@]*:[^/@]*\Z", r"\1[redacted]", text,
    )
    text = "".join(
        char if char.isprintable() or char in "\n\t" else " " for char in text
    )
    text = redact(text).strip()
    # Partial writes may stop inside userinfo, before the redactor's closing @.
    text = re.sub(
        r"(?i)(\b[a-z][a-z0-9+.-]*://)[^/\s?#@]*:[^/\s?#@]*",
        r"\1[redacted]", text,
    )
    text = re.sub(r"(?i)(\bhttps?://[^\s?#]+)[?#][^\s]*", r"\1?[redacted]", text)
    lines = text.splitlines()
    detail = "\n".join(lines[-10:] if tail else lines[:10])
    truncated = len(lines) > 10 or len(detail) > limit
    excerpt = detail[-limit:] if tail else detail[:limit]
    return ("[diagnostic truncated]\n" if truncated else "") + excerpt


def _report_manager_probe_failure(summary: str, detail: str | bytes = "") -> None:
    with output.stdout_to_stderr():
        output.err(_safe_probe_diagnostic(summary))
        if diagnostic := _safe_probe_diagnostic(detail):
            output.err(f"Startup detail:\n{diagnostic}")


def _probe_worktree_manager_version(
    command: list[str],
    *,
    attempts: int = 2,
    timeout: float | None = 20.0,
) -> tuple[tuple[int, int, int, int] | None, subprocess.CompletedProcess[str] | None]:
    """Keep recovery probes finite; foreground entry explicitly opts out."""
    from agent_procutil.owned_process import OwnedCleanupError

    if timeout is None:
        from agent_procutil.owned_process import require_caller_owned_support

        try:
            require_caller_owned_support()
        except (OSError, RuntimeError) as error:
            _report_manager_probe_failure(
                "Control-plane --version probe requires unavailable caller-owned process support.",
                str(error),
            )
            return None, None
    probe_attempts = 1 if timeout is None else max(1, attempts)
    timeout_detail: str | bytes = ""
    for _attempt in range(probe_attempts):
        try:
            environment = _launch_probe_env()
            probe_command = list(command)
            _bind_application_command_environment(probe_command, environment)
            if os.name == "nt" and probe_command[0].lower().endswith((".cmd", ".bat")):
                probe_command = _terminal_launch._batch_probe_command(probe_command, environment)
            if timeout is None:
                from agent_procutil.owned_process import run_caller_owned

                proc = run_caller_owned(
                    probe_command, env=environment, timeout=None,
                    max_stdout_bytes=4096, max_stderr_bytes=4096,
                )
            else:
                proc = subprocess.run(
                    probe_command, capture_output=True, text=True, timeout=timeout,
                    env=environment,
                )
        except OwnedCleanupError:
            raise
        except UnicodeError as error:
            detail = error.object if isinstance(error, UnicodeDecodeError) else str(error)
            _report_manager_probe_failure(
                "Control-plane --version probe output could not be decoded.", detail,
            )
            return None, None
        except subprocess.TimeoutExpired as error:
            timeout_detail = (
                _safe_probe_diagnostic(error.stderr or "")
                or _safe_probe_diagnostic(error.stdout or "")
                or timeout_detail
            )
            if timeout is None:
                _report_manager_probe_failure(
                    "Control-plane --version command reported a timeout.", timeout_detail,
                )
                return None, None
            continue
        except (OSError, subprocess.SubprocessError, _terminal_launch._UnsafeBatchArguments) as error:
            _report_manager_probe_failure(
                "Control-plane --version probe could not start or complete.", str(error),
            )
            return None, None
        if proc.returncode != 0:
            return None, proc
        return _parse_comparable_version(proc.stdout or ""), proc
    assert timeout is not None
    _report_manager_probe_failure(
        f"Control-plane --version probe timed out after {probe_attempts} attempts "
        f"({timeout:g}s each).",
        timeout_detail,
    )
    return None, None


@dataclass(frozen=True)
class _ManagerHealth:
    state: Literal["absent", "failed", "ready"]
    command: tuple[str, ...] | None = None
    diagnostic: str = ""


def _worktree_manager_health(*, foreground: bool = False) -> _ManagerHealth:
    """Distinguish first-run absence from a selected provider's failed probe."""
    manifest, selection_error = _control_plane_provider_selection()
    if selection_error:
        return _ManagerHealth("failed", diagnostic=selection_error)
    if manifest is None:
        return _ManagerHealth("absent")
    probe = _core_helper(
        "_probe_worktree_manager_version", _probe_worktree_manager_version
    )
    command = [*manifest.command, "--version"]
    version, proc = probe(command, timeout=None) if foreground else probe(command)
    if proc is None:
        reason = "its --version health check could not complete"
    elif proc.returncode != 0:
        reason = f"its --version health check failed (exit {proc.returncode})"
    elif version is None:
        reason = "its --version output did not include a supported version"
    elif version < manifest.minimum_version:
        reason = (
            "production Picker handoff requires "
            f"{bounded(manifest.minimum_version_text, 80)} or newer"
        )
    else:
        return _ManagerHealth("ready", command=manifest.command)
    display_name, display_source = _provider_command_display_name(manifest)
    source = _safe_probe_diagnostic(
        f"{display_name} {display_source} ({manifest.command[0]})", 240, tail=False,
    )
    detail = f"Cannot use {source}: {reason}."
    if proc is not None:
        stderr = _safe_probe_diagnostic(proc.stderr or "")
        evidence = stderr or _safe_probe_diagnostic(proc.stdout or "")
        if evidence:
            stream = "stderr" if stderr else "stdout"
            detail += f" {stream}: {evidence}"
    return _ManagerHealth("failed", diagnostic=detail)


def _usable_worktree_manager() -> tuple[str, ...] | None:
    """Compatibility command-or-None view of the selected provider's health."""
    override = _core_helper("_usable_worktree_manager", _usable_worktree_manager)
    if override is not _usable_worktree_manager:
        return override()
    health = _core_helper("_worktree_manager_health", _worktree_manager_health)()
    if health.diagnostic:
        with output.stdout_to_stderr():
            output.err(health.diagnostic)
    return health.command


def _worktree_manager_root() -> Path:
    return _cpp._registered_manager_root()


def _current_version_slot(root: Path) -> Path | None:
    try:
        version = (root / "current-version").read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not version or version in (".", "..") or any(char in version for char in ("/", "\\", "\0")):
        return None
    versions_dir = (root / "versions").resolve()
    slot = (versions_dir / version).resolve()
    if slot.parent != versions_dir:
        return None
    return slot


def _usable_worktree_manager_launcher_dir() -> Path | None:
    """Return the relocated Worktree Manager launcher directory when usable."""
    override = _core_helper(
        "_usable_worktree_manager_launcher_dir", _usable_worktree_manager_launcher_dir
    )
    if override is not _usable_worktree_manager_launcher_dir:
        return override()
    slot = _core_helper("_current_version_slot", _current_version_slot)(
        _core_helper("_worktree_manager_root", _worktree_manager_root)()
    )
    if slot is None:
        return None
    application = (slot / "application.json").is_file()
    bootstrap = slot / ".runtime-bootstrap" / "runtime_launcher.py"
    if application and not bootstrap.is_file():
        output.warn(f"Ignoring an incomplete Worktree Manager application at {slot}")
        return None
    if bootstrap.is_file():
        environments = (slot / ".venv",) if application else (slot, slot / ".venv")
        python = next(
            (path for environment in environments for path in (
                environment / "bin" / "python", environment / "Scripts" / "python.exe",
            ) if path.is_file()),
            None,
        )
        if python is None:
            output.warn(f"Ignoring an incomplete Worktree Manager runtime at {slot}")
            return None
        command = [
            str(python), "-I", "-S", "-B", "-X", "utf8", str(bootstrap),
            *([str(Path(__file__).with_name("manager_application_probe.py"))] if application else [
                "-m", "worktree_manager", "--version",
            ]),
        ]
        launcher_dir = slot / "payload" / "bin"
    else:
        command = ["uv", "run", "--quiet", "--project", str(slot), "python", "-m", "worktree_manager", "--version"]
        launcher_dir = slot / "bin"
    version, proc = _core_helper(
        "_probe_worktree_manager_version", _probe_worktree_manager_version
    )(command)
    if proc is None:
        output.warn(
            "Ignoring an unusable Worktree Manager install at "
            f"{slot}: its versioned runtime could not be started."
        )
        return None
    if version is None and proc.returncode != 0:
        output.warn(
            "Ignoring a broken Worktree Manager install at "
            f"{slot}: its versioned runtime failed a --version health check "
            f"(exit {proc.returncode})."
        )
        return None
    if version is None:
        output.warn(
            "Ignoring an incompatible Worktree Manager install at "
            f"{slot}: its --version output did not include a supported version."
        )
        return None
    if application:
        try:
            declaration = json.loads(proc.stdout.splitlines()[-1])
            relative = Path(declaration["launcher_directory"])
            if relative.anchor or not relative.parts or ".." in relative.parts:
                raise ValueError("Manager launcher path is not a slot-relative resource")
            launcher_dir = (slot / relative).resolve()
            launcher_dir.relative_to(slot)
            script = launcher_dir / ("launch-session.ps1" if os.name == "nt" else "launch-session.sh")
            if not script.is_file():
                raise ValueError("Manager application launcher is missing")
        except (ValueError, KeyError, TypeError, IndexError, OSError):
            output.warn(f"Ignoring an invalid Worktree Manager application launcher at {slot}")
            return None
    return launcher_dir


def _agent_worktrees_launch_command(project: str | None) -> list[str]:
    import agent_procutil
    python_cache_args = getattr(agent_procutil, "python_cache_policy_args", lambda *a, **k: ["-B"])

    argv = [
        sys.executable, *python_cache_args(os.path.abspath(cfg.install_dir())),
        "-m", "agent_worktrees",
    ]
    if project:
        argv += ["--project", project]
    return argv


def _resolve_direct_launch_plan(
    project: str | None, passthrough: list[str]
) -> tuple[dict[str, Any], str | None]:
    """Resolve the same launch plan the mux launchers consume, but in Python."""
    resolve_args = _agent_worktrees_launch_command(project)
    resolve_args += ["resolve", "--no-mux", *passthrough]
    proc = subprocess.run(
        resolve_args,
        stdout=subprocess.PIPE,
        stderr=None,
        text=True,
        env=_launch_probe_env(),
    )
    if proc.returncode != 0:
        return {"action": "none", "exit_code": proc.returncode}, project
    if not proc.stdout.strip():
        output.err("resolve produced no output on stdout")
        return {"action": "none", "exit_code": 1}, project
    plan = json.loads(proc.stdout)
    if isinstance(plan, dict) and isinstance(plan.get("launch"), dict):
        plan = plan["launch"]
    if not isinstance(plan, dict):
        raise RuntimeError("resolve did not return a launch plan object")
    plan_project = plan.get("project")
    if isinstance(plan_project, str) and plan_project:
        project = plan_project
    return plan, project


def cmd_launch(argv: list[str]) -> int:
    """Default action: exec into launch-session.sh with passthrough args.

    Consumes ``--no-update``, ``--no-mux``, and ``--verbose`` and propagates
    them as environment variables so launch-session.sh can read them.
    """
    _terminal_launch.validate_or_exit()
    core = _core()
    env_set: Callable[[str, str], None] = core._env_set
    watchdog_callback: Callable[[], None] = core._fire_launch_resolution_watchdog
    resolution_timeout: float = core._LAUNCH_RESOLUTION_TIMEOUT_SECS
    passthrough: list[str] = []
    for arg in argv:
        if arg == "--no-update":
            env_set("WORKTREE_NO_UPDATE", "1")
        elif arg == "--no-mux":
            env_set("WORKTREE_NO_MUX", "1")
        elif arg == "--verbose":
            env_set("WORKTREE_VERBOSE", "1")
        else:
            passthrough.append(arg)

    # Bounds the resolution below (never the handoff itself, which cancels
    # this before blocking on the child/session -- see the docstring above).
    # The `finally` is the safety net: cancel unconditionally on EVERY exit
    # path (normal return, sys.exit, or an unexpected exception raised
    # anywhere below) -- an explicit .cancel() at a specific handoff point is
    # a documentation aid, never the only thing standing between a failure
    # here and a real, unmocked timer left armed in the background.
    _watchdog = threading.Timer(
        resolution_timeout, watchdog_callback
    )
    _watchdog.daemon = True
    _watchdog.start()
    try:
        launch_project = cfg.active_project()
        launcher_args = (
            ["--project", launch_project, *passthrough] if launch_project else passthrough
        )

        # Resolve launch support from the same validated runtime root that
        # entered this Python process. An explicit cell must never fall back
        # to legacy.
        from . import registry_paths

        context = registry_paths.installation_context()
        inst_dir = (
            Path(context["pluginRoot"])
            if context is not None
            else cfg.install_dir()
        )
        if context is not None:
            env_set("AGENT_WORKTREES_LAUNCH_RUNTIME_ROOT", str(inst_dir))
            try:
                env_set(
                    "AGENT_WORKTREES_LAUNCH_RECOVERY_ANCHOR",
                    cfg.load_config(project=launch_project).default_repo.anchor,
                )
            except (OSError, RuntimeError, ValueError):
                os.environ.pop("AGENT_WORKTREES_LAUNCH_RECOVERY_ANCHOR", None)
        detect_platform: Callable[[], str] = getattr(cfg, "detect_platform")
        plat = detect_platform()
        legacy_name = "launch-session.cmd" if plat == "windows" else "launch-session.sh"
        # Phase 3b Sub-slice 2a Step 2 cutover complete (efforts/active/
        # worktree-manager-control-plane/phase-3b-mux-relocation.md): the
        # relocated Worktree Manager path has been live on real hardware for
        # months (multiple self-updated versions observed), so the in-plugin
        # launch-session/pane-wrapper rollback tier is retired along with the
        # files themselves. agent-worktrees never re-derives a mux launcher of
        # its own; the ONLY tiers are the relocated Worktree Manager launcher
        # (a "bring your own mux" controller today, generalized later per the
        # session-hosting vision) and the direct, non-mux fallback below.
        candidate = _core_helper(
            "_usable_worktree_manager_launcher_dir", _usable_worktree_manager_launcher_dir,
        )()
        launch_bin = candidate if candidate is not None and (candidate / legacy_name).exists() else None
        if launch_bin is None:
            output.warn(
                "No launch-session script found (neither the relocated "
                "Worktree Manager launcher nor the in-plugin fallback); "
                "launching Copilot directly without mux."
            )
            return _core_helper(
                "_run_direct_launch_fallback", _run_direct_launch_fallback,
            )(
                launch_project, passthrough, on_handoff=_watchdog.cancel,
            )

        if plat == "windows":
            launch_script = launch_bin / "launch-session.cmd"
        else:
            launch_script = launch_bin / "launch-session.sh"

        if plat == "windows":
            # Launch shapes on Windows (copilot-extensions #102 -- launcher
            # depth):
            #   * ACP / --stdio: start `launch-session.ps1` directly with the same
            #     host and flags the .cmd uses (pwsh, else Windows PowerShell;
            #     -NoProfile -NoLogo -ExecutionPolicy Bypass -File) and the same
            #     PYTHONHOME clearing. The .cmd only forwarded `%*` to that command;
            #     it never touched stdin, and Popen inherits the same std handles,
            #     so the JSON-RPC channel is unchanged. Going through cmd.exe
            #     capped argv at its 8191-char command-line limit ("The command line
            #     is too long." with ~118 --plugin-dir args); CreateProcess allows
            #     32767.
            #   * Interactive: hand off straight to `pwsh -File launch-session.ps1`,
            #     dropping the cmd.exe shim entirely -- one fewer resident process
            #     per worktree session. The .cmd's only extra job (native recovery
            #     when the venv is broken) is unreachable here anyway: reaching
            #     cmd_launch means Python already ran, so the venv is healthy.
            #   * No sibling .ps1 deployed: fall back to the cmd.exe -> .cmd shim.
            is_stdio = "--stdio" in passthrough or "--acp" in passthrough
            ps1 = launch_script.with_name("launch-session.ps1")
            launch_env: dict[str, str] | None = None
            if not ps1.exists():
                argv = ["cmd.exe", "/c", str(launch_script), *launcher_args]
            elif is_stdio:
                argv = [
                    _windows_powershell_host(),
                    "-NoProfile", "-NoLogo", "-ExecutionPolicy", "Bypass",
                    "-File", str(ps1), *launcher_args,
                ]
                launch_env = {k: v for k, v in os.environ.items() if k.upper() != "PYTHONHOME"}
            else:
                argv = ["pwsh.exe", "-NoProfile", "-NoLogo", "-File", str(ps1), *launcher_args]
            # Popen + wait (never os.exec on Windows, which has no true exec and
            # would detach the child from the console): hold the console and catch
            # KeyboardInterrupt (Ctrl+C) so the child (launch-session.ps1) can finish
            # its try/finally handoff check + post-exit finalization instead of being
            # killed mid-cleanup.
            proc = subprocess.Popen(argv, env=launch_env)
            _watchdog.cancel()  # resolution is done -- the wait below is expected
            try:
                rc = proc.wait()
            except KeyboardInterrupt:
                # Ctrl+C was sent to the entire console process group.
                # The child (pwsh -> copilot, or cmd.exe -> pwsh -> copilot in
                # stdio mode) received it too. Wait for the child to finish its
                # cleanup (handoff check, post-exit finalization) rather than
                # killing it.
                try:
                    rc = proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    rc = 130  # 128 + SIGINT(2)
            sys.exit(rc)
        else:
            os.execvp("bash", ["bash", str(launch_script), *launcher_args])
        return 1  # unreachable -- os.execvp replaces process
    finally:
        _watchdog.cancel()



def _wait_for_launch_child(
    proc: subprocess.Popen[bytes], *, on_handoff: Callable[[], None] | None = None,
) -> int:
    if on_handoff is not None:
        on_handoff()
    try:
        return proc.wait()
    except KeyboardInterrupt:
        try:
            return proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            return 130


def _run_post_exit_for_direct_launch(project: str | None, worktree_id: str) -> None:
    post_args = _agent_worktrees_launch_command(project)
    post_args += ["post-exit", worktree_id]
    result = subprocess.run(post_args, env=_launch_probe_env())
    if result.returncode != 0:
        output.warn(
            f"Post-exit finalization failed (exit code {result.returncode}). "
            "Run 'agent-worktrees finalize' to retry."
        )


def _run_direct_launch_fallback(
    project: str | None, passthrough: list[str], *,
    on_handoff: Callable[[], None] | None = None,
) -> int:
    """Launch Copilot directly from the resolved plan when mux support is absent."""
    while True:
        plan, project = _resolve_direct_launch_plan(project, passthrough)
        action = str(plan.get("action", "none"))
        if action == "none":
            return int(plan.get("exit_code", 0) or 0)
        if action == "refresh":
            if _core()._env_get("WORKTREE_NO_UPDATE") != "1":
                update_args = _agent_worktrees_launch_command(project)
                update_args.append("update")
                result = subprocess.run(update_args, env=_launch_probe_env())
                if result.returncode != 0:
                    output.warn("Full update returned non-zero -- continuing to relaunch")
            continue
        if action == "remote":
            ssh_alias = plan.get("ssh_alias")
            remote_cmd = plan.get("remote_command")
            if not isinstance(ssh_alias, str) or not isinstance(remote_cmd, str):
                output.err("Remote launch plan is missing ssh handoff details.")
                return 1
            argv = ["ssh", "-t", ssh_alias, remote_cmd]
            if os.name != "nt":
                if on_handoff is not None:
                    on_handoff()
                previous = {}
                try:
                    for name in ("SIGPIPE", "SIGXFZ", "SIGXFSZ"):
                        signum = getattr(signal, name, None)
                        if signum is not None:
                            previous[signum] = signal.signal(signum, signal.SIG_DFL)
                    os.execvp(argv[0], argv)
                finally:
                    for signum, handler in previous.items():
                        signal.signal(signum, handler)
            proc = subprocess.Popen(argv)  # headless-guard: allow interactive SSH in caller's console
            return _wait_for_launch_child(proc, on_handoff=on_handoff)
        if action != "exec":
            output.err(f"Unknown launch action: {action}")
            return 1
        work_dir = plan.get("work_dir")
        cmd = plan.get("cmd")
        if not isinstance(work_dir, str) or not work_dir:
            output.err("Resolved launch plan is missing work_dir.")
            return 1
        if not isinstance(cmd, list) or not all(isinstance(item, str) for item in cmd):
            output.err("Resolved launch plan is missing an executable command.")
            return 1
        child_env = _launch_probe_env()
        plan_env = plan.get("env")
        if isinstance(plan_env, dict):
            for key, value in plan_env.items():
                if isinstance(key, str):
                    child_env[key] = str(value)
        child_env.pop("WORKTREE_ID", None)
        child_env.pop("WORKTREE_PROJECT", None)
        proc = subprocess.Popen(cmd, cwd=work_dir, env=child_env)
        rc = _wait_for_launch_child(proc, on_handoff=on_handoff)
        worktree_id = plan.get("worktree_id")
        if isinstance(worktree_id, str) and worktree_id and plan.get("post_exit"):
            _run_post_exit_for_direct_launch(project, worktree_id)
        return rc


def _exec_worktree_manager(
    mgr: str | tuple[str, ...] | list[str],
    project: str | None,
    *,
    subcommand: list[str] | None = None,
    force_tty: bool = False,
) -> int:
    """Hand an invocation off to the Worktree Manager (the seam).

    On Windows there is no process-image-replacing ``exec`` (unlike the POSIX
    branch below, which really does become the child via ``os.execvpe`` --
    so the whole tree lives and dies as a single process tied to its own
    console/job). The Windows branch must instead ``Popen`` + ``wait()``, and
    the Worktree Manager's own launch chain is several processes deep (a
    ``.cmd`` shim -> ``uv run`` -> a venv interpreter -> the real
    ``worktree_manager`` module, sometimes further re-exec'd through another
    ``uv``-managed interpreter). If *this* process is torn down abruptly --
    its console window closed, the owning Copilot session/worktree killed,
    anything that skips Python's normal exception unwinding -- a plain
    ``subprocess.Popen`` leaves that entire descendant chain parentless and
    running forever: nothing was ever watching it, and nothing ever sends it
    a termination signal. This is exactly the shape of the zombie
    ``worktree_manager --project <X>`` process trees found piled up (some
    days old) in the picker-performance-and-responsiveness effort's
    diagnosis session.

    Contained in a Windows Job Object with
    ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` instead (the same primitive
    ``agent_machines.fleet_update`` already uses for this identical failure
    class): the OS itself closes the job handle -- and kills every process
    still assigned to it -- the moment this process exits, by ANY means,
    clean or not. A legitimately long-lived descendant this launch spawns
    (the mux-daemon) is unaffected: it is spawned elsewhere with its own
    Job-breakaway containment specifically so it outlives any single
    Picker invocation; only processes that never opted out of this job stay
    tied to it.
    """
    prefix = [mgr] if isinstance(mgr, str) else list(mgr)
    if project and subcommand in (["update"], ["update", "--no-project-controller"]):
        from .manager_recovery import prepare_project_manager_release

        try:
            prepare_project_manager_release(tuple(prefix), project)
        except (OSError, RuntimeError, ValueError) as error:
            output.err(str(error))
            return 1
    argv = list(prefix)
    if subcommand:
        argv += list(subcommand)
    if project:
        argv += ["--project", project]
    env = {
        **os.environ,
        _WORKTREE_MANAGER_ENGINE_ARGV_ENV: json.dumps(_agent_worktrees_launch_command(None)),
    }
    _bind_application_command_environment(prefix, env)
    if subcommand and subcommand[0] == "update":
        from update_driver import participant_environment

        env.update(participant_environment())
    if platform.system() == "Windows":
        from .terminal_launch import select_receiver
        from agent_procutil import spawn_sync_in_kill_on_close_job

        selected, env = select_receiver(prefix, env, timeout=10 if subcommand else None)
        argv = [*selected, *argv[len(prefix):]]
        if force_tty and not subcommand:
            from . import cli_relearn

            if cli_relearn.manager_supports_force_tty(
                selected, fallback_prefix=prefix, environ=env
            ):
                argv.append("--force-tty")
        proc, job_handle = spawn_sync_in_kill_on_close_job(argv, env=env)
        try:
            try:
                rc = proc.wait()
            except KeyboardInterrupt:
                try:
                    rc = proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    rc = 130
        finally:
            # Whether the child exited cleanly, was interrupted, or timed
            # out above: close the job now so any descendant this launch's
            # own tree still owns (one that never broke away) is reaped
            # immediately, rather than left to a GC-timed __del__.
            if job_handle is not None:
                job_handle.close()
            else:
                try:
                    proc.kill()
                except (ProcessLookupError, OSError):
                    pass
        sys.exit(rc)
    if force_tty and not subcommand:
        from . import cli_relearn

        if cli_relearn.manager_supports_force_tty(prefix, environ=env):
            argv.append("--force-tty")
    os.execvpe(argv[0], argv, env)
    return 1


def _bundled_picker_available() -> bool:
    """Return True while the interactive Picker still ships inside the plugin."""
    try:
        return (Path(__file__).resolve().parent / "picker_tui" / "__init__.py").exists()
    except Exception:
        return False


def cmd_manager_install_trigger(project: str | None) -> int:
    """The install trigger: guide the user to install the Worktree Manager."""
    out = sys.stderr
    name = project or "agent-worktrees"
    is_windows = platform.system() == "Windows"
    install_cmd = _WORKTREE_MANAGER_INSTALL_PS1 if is_windows else _WORKTREE_MANAGER_INSTALL_SH

    with output.stdout_to_stderr():
        output.header(f"{name} -- interactive mode needs Worktree Manager")
    print(
        "No usable Worktree Manager is available right now. On a first run "
        "that's expected; if this machine already had one, update or repair "
        "it with the bootstrap below.",
        file=out,
    )
    print(
        "The Picker / session launcher now ships as the standalone Worktree "
        "Manager, installed and updated out-of-band from the plugin. "
        "Bootstrap it from this repo to get the interactive front door.",
        file=out,
    )
    print(file=out)
    print(f"  Source (verify this is ours): {_WORKTREE_MANAGER_REPO_URL}", file=out)
    print(file=out)
    print("  Bootstrap / update Worktree Manager:", file=out)
    print(f"    {install_cmd}", file=out)
    print(file=out)
    print(
        f"Once installed, run this binstub again -- bare `{name}` will open the "
        f"Manager. Headless agent commands are unaffected: `{name} <verb>` "
        f"(e.g. list, create, "
        "finalize) works headless without the Manager.",
        file=out,
    )
    return 0


def _is_headless_project() -> bool:
    """Return True if the active project is configured headless (CLI-only)."""
    try:
        return cfg.load_config(include_control_plane_related_pr=False).headless
    except Exception:
        return False


def _is_noninteractive_invocation() -> bool:
    """True when stdin is not a real, attached terminal."""
    try:
        return not sys.stdin.isatty()
    except Exception:
        return False


def cmd_noninteractive_bare() -> int:
    """Bare invocation of a binstub with no attached interactive terminal."""
    try:
        project = cfg.project_name()
    except Exception:
        project = "<project>"
    print(
        f"'{project}' was invoked without an attached interactive terminal -- "
        f"refusing to open the Manager/Picker (nothing would be able to drive "
        f"or close it).",
        file=sys.stderr,
    )
    print(file=sys.stderr)
    dispatch: Callable[[list[str]], int] = _core().cmd_worktree_dispatch
    rc = dispatch(["list"])
    print(file=sys.stderr)
    print(
        f"Manage it with: {project} worktree <create|status|push|finalize|cleanup>",
        file=sys.stderr,
    )
    return rc


def cmd_headless_bare() -> int:
    """Bare invocation of a headless project's binstub."""
    try:
        project = cfg.project_name()
    except Exception:
        project = "<project>"
    print(
        f"'{project}' is a headless (CLI-only) project -- it is driven via "
        f"worktree commands, not an interactive session.",
        file=sys.stderr,
    )
    print(file=sys.stderr)
    dispatch: Callable[[list[str]], int] = _core().cmd_worktree_dispatch
    rc = dispatch(["list"])
    print(file=sys.stderr)
    print(
        f"Manage it with: {project} worktree <create|status|push|finalize|cleanup>",
        file=sys.stderr,
    )
    return rc


def dispatch_bare_invocation(
    has_project: bool,
    *,
    force_tty: bool = False,
    guard_agent_session: bool = False,
) -> int:
    """Handle the bare no-args front door."""
    # Local import: cmd_help_unrouted stays in front_door_cli (part A); this
    # module is part B. See this module's own docstring for the split.
    from . import cli_relearn
    from . import front_door_cli as _fdc

    is_noninteractive = _core_helper("_is_noninteractive_invocation", _is_noninteractive_invocation)
    noninteractive_bare = _core_helper("cmd_noninteractive_bare", cmd_noninteractive_bare)
    help_unrouted = _core_helper("cmd_help_unrouted", _fdc.cmd_help_unrouted)
    is_headless = _core_helper("_is_headless_project", _is_headless_project)
    headless_bare = _core_helper("cmd_headless_bare", cmd_headless_bare)
    manager_health = _core_helper("_worktree_manager_health", _worktree_manager_health)
    exec_worktree_manager = _core_helper("_exec_worktree_manager", _exec_worktree_manager)
    bundled_picker_available = _core_helper("_bundled_picker_available", _bundled_picker_available)
    manager_install_trigger = _core_helper(
        "cmd_manager_install_trigger", cmd_manager_install_trigger
    )
    if is_noninteractive():
        if has_project:
            return noninteractive_bare()
        return help_unrouted()
    if has_project:
        if is_headless():
            return headless_bare()
    if guard_agent_session:
        guarded = cli_relearn.guard_agent_interactive_launch(force_tty=force_tty)
        if guarded is not None:
            return guarded
    health = (
        manager_health(foreground=True)
        if manager_health is _worktree_manager_health else manager_health()
    )
    project = cfg.active_project() if has_project else None
    if health.command:
        if force_tty and cli_relearn.accepts_kwarg(exec_worktree_manager, "force_tty"):
            return cast(Callable[..., int], exec_worktree_manager)(
                health.command, project, force_tty=True
            )
        return exec_worktree_manager(health.command, project)
    if health.diagnostic:
        with output.stdout_to_stderr():
            output.err(health.diagnostic)
    if bundled_picker_available():
        if has_project:
            output.warn("Launching the bundled picker.")
            launch: Callable[[list[str]], int] = _core().cmd_launch
            return launch([])
        rc = help_unrouted()
    else:
        rc = manager_install_trigger(project)
    return (rc or 1) if health.state == "failed" else rc
