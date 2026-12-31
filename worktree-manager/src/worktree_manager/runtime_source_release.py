"""Use published wheel inputs without changing Manager's installed footprint."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
from typing import TYPE_CHECKING, Any, Callable, Iterator
from urllib.parse import urlsplit
import uuid

import agent_procutil

from worktree_manager.engine_environment import _engine_environment
from worktree_manager import engine_client
from worktree_manager.runtime_build_toolkit import MANAGER_WHEEL_BUILDERS, release_preparer
from worktree_manager.runtime_source import acquire
from worktree_manager.runtime_source_config import RuntimeSource
from worktree_manager.self_install_runtime import load_runtime_installer
from worktree_manager.runtime_identity import runtime_scripts, running_payload_dir

if TYPE_CHECKING:
    from worktree_manager.runtime_source import ResolvedSource


def _scoped_client(client: list[str], repository: str) -> list[str] | None:
    from worktree_manager.repository_authentication import _runtime_command

    selected = engine_client.installed_engine_command()
    if (
        selected is None or _runtime_command(selected) is None
        or _runtime_command(client) != _runtime_command(selected)
    ):
        return None
    slot = Path(selected[0]).parent.parent
    pattern = (
        "Lib/site-packages/agent_worktrees/repos-gh-v1.json" if os.name == "nt"
        else "lib/python*/site-packages/agent_worktrees/repos-gh-v1.json"
    )
    try:
        paths = list(slot.glob(pattern))
        if len(paths) != 1:
            return None
        descriptor, = paths
        if not descriptor.resolve().is_relative_to(slot.resolve()) or descriptor.stat().st_size > 65536:
            return None
        value = json.loads(descriptor.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        not isinstance(value, dict) or value.get("contract") != "agent-worktrees.repos-gh"
        or type(value.get("version")) is not int or value["version"] != 1
        or not isinstance(value.get("capabilities"), list)
        or "require-account" not in value["capabilities"]
    ):
        return None
    return [*selected, "repos", "gh", "--require-account", repository, "--"]


def _repository(locator: str) -> str | None:
    match = re.fullmatch(r"git@github\.com:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?", locator)
    if match is not None:
        return match[1]
    parsed = urlsplit(locator) if "://" in locator else None
    if parsed is None or (
        parsed.scheme not in {"https", "ssh"} or parsed.hostname != "github.com"
        or parsed.password is not None or parsed.query or parsed.fragment
        or parsed.port is not None or parsed.scheme == "https" and parsed.username is not None
    ):
        return None
    repository = parsed.path.strip("/").removesuffix(".git")
    if re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository) is None:
        return None
    return repository


def _provider(scripts: Path) -> Path:
    packaged = scripts / "runtime-input-provider/tools/bootstrap_manager_release.py"
    if packaged.is_file():
        return packaged
    payload = running_payload_dir()
    canonical = payload.parent / "tools/bootstrap_manager_release.py"
    if (payload.parent / ".git").exists() and canonical.is_file():
        return canonical
    raise ValueError("Manager released-wheel preparation assets are unavailable; repair the Manager payload")


@contextmanager
def _preparation_python(
    engine: Any, uv: str, environment: dict[str, str], deadline: float,
    *, cache_dir: Path | None = None,
) -> Iterator[Path]:
    # Bootstrap Python has no Manager dependencies. Keep preparation tools out
    # of that interpreter and the runtime that this operation will install.
    with engine._temporary_inputs(None) as temporary:
        root = Path(engine._native_retained_path(engine._private_retained_root(Path(temporary))))
        tools = root / "tools"
        engine.run_owned(
            [uv, "venv", "--no-project", "--no-python-downloads",
             "--python", sys.executable, str(tools)],
            cwd=root, env=environment, timeout=deadline - time.monotonic(),
            deadline=deadline, procutil=agent_procutil, construction_fd=None,
        )
        python = tools / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        install_env = {
            key: value for key, value in environment.items()
            if key.upper() not in ("UV_NO_CACHE", "UV_LINK_MODE")
        }
        install_env["UV_NO_CACHE"] = "0"
        clamp = getattr(engine, "clamp_same_volume_uv_cache", None)
        if callable(clamp):
            uv_wd = next(
                (val for key, val in install_env.items() if key.upper() == "UV_WORKING_DIR"), "",
            ).strip()
            effective_cwd = str(root / uv_wd) if uv_wd else str(root)
            if cache_dir is not None:
                install_env = clamp(
                    install_env, python, fallback_cache=cache_dir, cwd=effective_cwd,
                )
            if not any(key.upper() == "UV_CACHE_DIR" for key in install_env):
                install_env = clamp(
                    install_env, python, fallback_cache=root / "uv-cache", cwd=effective_cwd,
                )
        with engine.retain_uv_install(
            uv, ["--python", str(python), "--link-mode", "hardlink", "packaging>=25"],
            env=install_env, cwd=root, deadline=deadline,
        ) as transaction:
            engine.run_owned(
                list(transaction.argv), cwd=transaction.cwd, env=transaction.environment,
                timeout=deadline - time.monotonic(), deadline=deadline,
                procutil=agent_procutil, construction_fd=None,
            )
            yield python


def _release_access(repo: str) -> tuple[str, list[str]] | None:
    """Resolve GitHub owner/repo and repo-scoped ``repos gh`` command when available."""
    repository = _repository(repo)
    client = engine_client.engine_base_command() if repository is not None else None
    if repository is not None and client is not None:
        client = _scoped_client(client, repository)
    if repository is None or client is None or shutil.which("gh") is None:
        return None
    return repository, client


def _supports_released_batch(provider: Path) -> bool:
    """True when the selected bootstrap provider supports ``--main-head`` batched release mode."""
    try:
        info = provider.lstat()
        if provider.is_symlink() or not provider.is_file() or info.st_size > 2 << 20:
            return False
        text = provider.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return False
    return "--main-head" in text and "prepare_released_snapshots" in text


@contextmanager
def prepared(
    repo: str, root: Path, *, environment: dict[str, str] | None = None,
    uv: Path | None = None, _installed_provider: Path | None = None,
) -> Iterator[tuple[Path, dict[str, Any]] | None]:
    """Keep the prepared source and admitted wheels held through native update."""
    repository = _repository(repo)
    client = engine_client.engine_base_command() if repository is not None else None
    if repository is not None and client is not None:
        client = _scoped_client(client, repository)
    if repository is None or client is None:
        print(
            "Repository-scoped release access is unavailable for this source; using source installation.",
            file=sys.stderr,
        )
        yield None
        return
    deadline = time.monotonic() + 600
    scripts = runtime_scripts(Path(__file__).resolve().parent, running_payload_dir)
    installer = load_runtime_installer(scripts)
    provider = _installed_provider if _installed_provider is not None else _provider(scripts)
    selected_uv = installer.engine._select_uv_executable(str(uv) if uv is not None else shutil.which("uv") or "")
    base = root / "manager-source"
    output = base / "runtime-sources" / "released" / uuid.uuid4().hex
    expected: Path | None = None
    with acquire(
        RuntimeSource("main", repo=repo), root=base,
        environment=environment, deadline=deadline, compact=os.name == "nt",
    ) as resolved, release_preparer(
        provider, resolved, output.parent, deadline=deadline, owners=MANAGER_WHEEL_BUILDERS,
    ) as selected_provider, _preparation_python(
        installer.engine, selected_uv, _engine_environment(environment), deadline,
        cache_dir=base / "uv-cache",
    ) as python:
        command = [
            str(python), "-I", "-B", "-X", "utf8", str(selected_provider),
            "--checkout", str(resolved.checkout), "--commit", resolved.commit,
            "--repository", repository, "--output", str(output),
            "--component", "worktree-manager", "--snapshot",
            "--uv", selected_uv, "--deadline", str(deadline),
            "--github-command", json.dumps(client),
        ]
        try:
            result = installer.engine.run_owned(
                command,
                cwd=Path(selected_provider.anchor) if os.name == "nt" else selected_provider.parent,
                env=_engine_environment(environment),
                timeout=deadline - time.monotonic(), deadline=deadline,
                procutil=agent_procutil, construction_fd=None,
            )
        except subprocess.CalledProcessError as error:
            if error.returncode != 3:
                raise
            result = error
        if time.monotonic() >= deadline:
            raise ValueError("Manager released-wheel preparation deadline expired")
        if result.returncode != 3:
            if not isinstance(result.stdout, str) or len(result.stdout.encode("utf-8")) > 65536:
                raise ValueError("Manager released-wheel preparation returned an over-budget receipt")
            record = json.loads(result.stdout)
            expected = Path(installer.engine._native_retained_path(output / "profile/snapshot"))
            if (
                not isinstance(record, dict) or set(record) != {"snapshot"}
                or not isinstance(record["snapshot"], str)
                or Path(installer.engine._native_retained_path(Path(record["snapshot"]))) != expected
            ):
                raise ValueError("Manager released-wheel preparation returned a different snapshot")
    if expected is None:
        print(
            "Selected source has no published wheel artifact; using source installation.",
            file=sys.stderr,
        )
        yield None
        return
    with installer.prepared_manager_inputs(expected) as (selected, options):
        if (
            selected.identity.source_commit != resolved.commit
            or selected.identity.source_tree != resolved.tree
            or "wheel_inputs" not in options or "local_packages" not in options
        ):
            raise ValueError("Manager released wheels differ from the selected source")
        print("Installing Manager from its published wheel inputs.", file=sys.stderr)
        yield selected.payload, {
            "_wheel_inputs": options["wheel_inputs"],
            "_local_packages": options["local_packages"],
        }


def _with_registry_wheel_cache(child_env: dict[str, str], *, environment: dict[str, str] | None) -> dict[str, str]:
    from worktree_manager.source_config import default_root

    eff = os.environ if environment is None else environment
    if eff.get("COPILOT_EXTENSIONS_CONTEXT", "").strip() or os.environ.get("COPILOT_EXTENSIONS_CONTEXT", "").strip():
        child_env.pop("COPILOT_EXTENSIONS_REGISTRY_WHEEL_CACHE", None)
        return child_env
    if child_env.get("COPILOT_EXTENSIONS_REGISTRY_WHEEL_CACHE"):
        return child_env
    try:
        apps = default_root().resolve() / "runtime-sources" / "applications"
        if apps.is_dir() and not apps.is_symlink():
            child_env["COPILOT_EXTENSIONS_REGISTRY_WHEEL_CACHE"] = str(apps / ".registry-wheel-cache")
    except OSError:
        pass
    return child_env


def try_prepare_released_applications(
    tool: Path, resolved: ResolvedSource, names: tuple[str, ...], output: Path, *,
    installer: Any, selected_uv: str, deadline: float,
    environment: dict[str, str] | None = None,
    extras: dict[str, tuple[str, ...]] | None = None,
    tool_dependencies: Path | None = None,
) -> dict[str, Path] | None:
    """Consume CI-published attested release wheels for promoted Main suite updates.

    Returns ``None`` only when repository-scoped release access is unavailable, the
    selected provider predates ``--main-head`` release support, or the selected release
    reports typed absence/access unavailability (exit 3). Verification/tamper errors fail closed.
    """
    from .runtime_source_prepare import (
        _application_provider_command, _discard_failed_output, _ensure_private_parent, _format_preparer_failure,
        _preparation_heartbeat, _require_fresh_output, _windows_safe_cwd,
    )

    if resolved.selection.branch != "main" or resolved.main_head is None:
        return None
    provider = tool.parent / "bootstrap_manager_release.py"
    if not _supports_released_batch(provider):
        return None
    access = _release_access(resolved.selection.repo)
    if access is None:
        return None
    repository, client = access
    native: Callable[[Path], str] = installer.engine._native_retained_path
    command = [
        *_application_provider_command(native, provider, tool_dependencies),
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
    child_env = _with_registry_wheel_cache(_engine_environment(environment), environment=environment)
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
    if not _supports_released_batch(provider):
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
    child_env = _with_registry_wheel_cache(_engine_environment(environment), environment=environment)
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
