"""Consume CI-published attested release wheels on promoted Main updates."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any, Callable

import agent_procutil

from .engine_environment import _engine_environment

if TYPE_CHECKING:
    from .runtime_source import ResolvedSource


def _release_access(repo: str) -> tuple[str, list[str]] | None:
    """Resolve GitHub owner/repo and repo-scoped ``repos gh`` command when available."""
    from . import engine_client
    from .runtime_source_release import _repository, _scoped_client

    repository = _repository(repo)
    client = engine_client.engine_base_command() if repository is not None else None
    if repository is not None and client is not None:
        client = _scoped_client(client, repository)
    if repository is None or client is None:
        return None
    return repository, client


def try_prepare_released_applications(
    tool: Path, resolved: ResolvedSource, names: tuple[str, ...], output: Path, *,
    installer: Any, selected_uv: str, deadline: float,
    environment: dict[str, str] | None = None,
    extras: dict[str, tuple[str, ...]] | None = None,
) -> dict[str, Path] | None:
    """Consume CI-published attested release wheels for promoted Main suite updates.

    Returns ``None`` only when repository-scoped release access is unavailable or the
    selected release reports typed absence (exit 3). Verification/tamper errors fail closed.
    """
    from .runtime_source_prepare import (
        _discard_failed_output, _ensure_private_parent, _format_preparer_failure,
        _preparation_heartbeat, _require_fresh_output, _windows_safe_cwd,
    )

    if resolved.selection.branch != "main" or resolved.main_head is None:
        return None
    provider = tool.parent / "bootstrap_manager_release.py"
    if not provider.is_file():
        return None
    access = _release_access(resolved.selection.repo)
    if access is None:
        return None
    repository, client = access
    native: Callable[[Path], str] = installer.engine._native_retained_path
    command = [
        native(Path(sys.executable)), "-I", "-B", "-X", "utf8", native(provider),
        "--checkout", str(resolved.checkout), "--commit", resolved.commit,
        "--main-head", resolved.main_head, "--repository", repository,
        "--output", native(output), "--snapshots", "--uv", selected_uv,
        "--deadline", str(deadline), "--github-command", json.dumps(client),
    ]
    for name in names:
        command.extend(["--component", name])
    if extras:
        non_empty = {name: list(values) for name, values in extras.items() if values}
        if non_empty:
            command.extend(["--application-extras", json.dumps(non_empty, sort_keys=True)])
    _require_fresh_output(output, native=native)
    _ensure_private_parent(output.parent, native=native)
    child_env = _engine_environment(environment)
    try:
        try:
            with _preparation_heartbeat("prepare-released-applications"):
                result = installer.engine.run_owned(
                    command, cwd=_windows_safe_cwd(provider), env=child_env,
                    timeout=deadline - time.monotonic(), deadline=deadline,
                    procutil=agent_procutil, construction_fd=None,
                )
        except subprocess.CalledProcessError as error:
            if error.returncode == 3:
                _discard_failed_output(output, native=native)
                print(
                    "Released wheel inputs unavailable; falling back to source build.",
                    file=sys.stderr,
                )
                return None
            raise ValueError(
                _format_preparer_failure(
                    "Released-wheel application preparation", error, environment=child_env,
                )
            ) from error
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            raise ValueError(f"Released-wheel application preparation failed: {error}") from error
        if (
            not isinstance(result.stdout, str) or len(result.stdout.encode("utf-8")) > 4 << 20
            or time.monotonic() >= deadline
        ):
            raise ValueError("Released-wheel application preparation returned an over-budget receipt")
        record = json.loads(result.stdout)
        if not isinstance(record, dict) or set(record) != set(names):
            raise ValueError("Released-wheel application preparer returned a different portfolio")
        snapshots: dict[str, Path] = {}
        for name, value in record.items():
            if not isinstance(value, str) or not Path(value).is_absolute() or ".." in Path(value).parts:
                raise ValueError(f"Released-wheel preparer returned an invalid snapshot for {name}")
            snapshot = Path(native(Path(value)))
            expected = Path(native(output / "profiles" / name / "snapshot"))
            if snapshot != expected:
                raise ValueError(f"Released-wheel preparer returned a different snapshot for {name}")
            snapshots[name] = snapshot
        return snapshots
    except BaseException:
        _discard_failed_output(output, native=native)
        raise


def try_prepare_released_footprint(
    tool: Path, resolved: ResolvedSource, output: Path, *,
    engine: Any, deadline: float,
    environment: dict[str, str] | None = None,
    applications: tuple[str, ...] = (),
    extras: dict[str, tuple[str, ...]] | None = None,
) -> Path | None:
    """Consume CI-published attested Manager release wheel on promoted Main footprint updates."""
    from .runtime_source_prepare import (
        _discard_failed_output, _ensure_private_parent, _format_preparer_failure,
        _preparation_heartbeat, _require_fresh_output, _windows_safe_cwd,
    )

    if resolved.selection.branch != "main" or resolved.main_head is None:
        return None
    if applications and applications != ("worktree-manager",):
        return None
    provider = tool.parent / "bootstrap_manager_release.py"
    if not provider.is_file():
        return None
    access = _release_access(resolved.selection.repo)
    if access is None:
        return None
    selected_uv = shutil.which("uv")
    if selected_uv is None:
        return None
    selected_uv = engine._select_uv_executable(selected_uv)
    repository, client = access
    native: Callable[[Path], str] = engine._native_retained_path
    command = [
        native(Path(sys.executable)), "-I", "-B", "-X", "utf8", native(provider),
        "--checkout", str(resolved.checkout), "--commit", resolved.commit,
        "--main-head", resolved.main_head, "--repository", repository,
        "--output", native(output), "--component", "worktree-manager",
        "--uv", selected_uv, "--deadline", str(deadline),
        "--github-command", json.dumps(client),
    ]
    if extras:
        non_empty = {name: list(values) for name, values in extras.items() if values}
        if non_empty:
            command.extend(["--application-extras", json.dumps(non_empty, sort_keys=True)])
    _require_fresh_output(output, native=native)
    _ensure_private_parent(output.parent, native=native)
    child_env = _engine_environment(environment)
    try:
        try:
            with _preparation_heartbeat("prepare-released-footprint"):
                result = engine.run_owned(
                    command, cwd=_windows_safe_cwd(provider), env=child_env,
                    timeout=deadline - time.monotonic(), deadline=deadline,
                    procutil=agent_procutil, construction_fd=None,
                )
        except subprocess.CalledProcessError as error:
            if error.returncode == 3:
                _discard_failed_output(output, native=native)
                print(
                    "Released wheel inputs unavailable; falling back to source build.",
                    file=sys.stderr,
                )
                return None
            raise RuntimeError(
                _format_preparer_failure(
                    "Released-wheel footprint preparation", error, environment=child_env,
                )
            ) from error
        if (
            not isinstance(result.stdout, str) or len(result.stdout.encode("utf-8")) > 65536
            or time.monotonic() >= deadline
        ):
            raise ValueError("Released-wheel footprint preparation returned an over-budget receipt")
        reported = result.stdout.strip()
        if not reported or Path(native(Path(reported))) != Path(native(output / "footprint")):
            raise ValueError("Released-wheel footprint preparer returned a different output")
        return output / "footprint"
    except BaseException:
        _discard_failed_output(output, native=native)
        raise
