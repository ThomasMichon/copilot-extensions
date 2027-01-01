"""Prepare and verify source payloads with the running Manager's trusted tools."""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
import importlib.util
import json
import math
import os
from pathlib import Path, PurePath
import re
import shutil
import subprocess
import sys
import threading
import time

from typing import TYPE_CHECKING, Any, Callable

import agent_procutil

from . import promoted_footprint
from .runtime_application_inputs import prepare_application_inputs as prepare_application_inputs


def _check_ordinary_directory(candidate: Path) -> None:
    import stat as _stat

    info = candidate.lstat()
    if (
        not _stat.S_ISDIR(info.st_mode)
        or _stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & 0x400
    ):
        raise PermissionError(f"Preparation directory ancestor is not ordinary: {candidate}")


def _ensure_private_parent(
    directory: Path, *, native: Callable[[Path], str] | None = None,
) -> None:
    """Refuse symlinks/traversal on existing ancestors and create missing parent directories cleanly."""
    if ".." in directory.parts:
        raise ValueError("Preparation output parent must not contain parent traversal")
    target = Path(native(directory)) if native is not None else directory
    missing: list[Path] = []
    current = target
    while not current.exists() and not current.is_symlink():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    from agent_procutil import _daemon_instance_owner as owner

    for candidate in (current, *current.parents):
        _check_ordinary_directory(candidate)
    for path in reversed(missing):
        owner.mkdir_private(path, exist_ok=True)
        _check_ordinary_directory(path)


_MAX_PREPARER_DETAIL = 4000
_CREDENTIAL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"(?i)\b((?:proxy-)?authorization\s*:\s*(?:bearer|basic|token)\s+|(?:bearer|basic)\s+)([^\s\"';,]+)"
        ),
        r"\1[redacted]",
    ),
    (
        re.compile(r"(?<![a-zA-Z0-9+.-])([a-zA-Z][a-zA-Z0-9+.-]{0,31}://)([^\s/@\"']+?)@"),
        r"\1[redacted]@",
    ),
    (
        re.compile(
            r"(?i)(?<![a-zA-Z0-9_.-])"
            r"([a-z0-9_.-]{0,64}(?:token|secret|password|passwd|api[_-]?key|credential|auth)"
            r"[\"']?\s*[:=]\s*)"
            r"(?:\"(?:\\.|[^\"\\\n])*\"?|'(?:\\.|[^'\\\n])*'?|[^\s\"'&,;\]})]+)"
        ),
        r"\1[redacted]",
    ),
    (
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)\b"),
        "[redacted]",
    ),
)
_SENSITIVE_ENV_PARTS = ("TOKEN", "SECRET", "PASSWORD", "PASSWD", "CREDENTIAL", "AUTH", "API_KEY", "APIKEY")


def _decode_stream(raw: object) -> str:
    if isinstance(raw, bytes):
        return raw.decode("utf-8", errors="replace")
    return raw if isinstance(raw, str) else ""


def _redact_preparer_text(text: str, environment: Mapping[str, str] | None = None) -> str:
    """Redact credentials, authenticated URLs, and sensitive child env values."""
    redacted = text
    if environment:
        for key, value in environment.items():
            if len(value) >= 4 and any(part in key.upper() for part in _SENSITIVE_ENV_PARTS):
                redacted = redacted.replace(value, "[redacted]")
    for pattern, replacement in _CREDENTIAL_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def _format_preparer_failure(
    label: str, error: subprocess.CalledProcessError, *,
    environment: Mapping[str, str] | None = None,
) -> str:
    """Format a redacted, bounded, sanitized stderr (or stdout) tail for a failed preparer child."""
    raw = _decode_stream(error.stderr)
    if not raw.strip():
        raw = _decode_stream(error.stdout)
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = "".join(
        ch if (ch in ("\n", "\t") or (ord(ch) >= 32 and ord(ch) != 127)) else " "
        for ch in normalized
    ).strip()
    if not cleaned:
        return f"{label} failed (exit {error.returncode})"
    redacted = _redact_preparer_text(cleaned, environment)
    if len(redacted) > _MAX_PREPARER_DETAIL:
        redacted = "... " + redacted[-_MAX_PREPARER_DETAIL:].lstrip()
    return f"{label} failed (exit {error.returncode}): {redacted}"


def _windows_safe_cwd(
    path: PurePath, *, posix_cwd: Path | None = None, platform_name: str | None = None,
) -> Path:
    """Return a short, non-``\\?\\`` Windows drive/UNC anchor for ``CreateProcess`` cwd."""
    if (os.name if platform_name is None else platform_name) != "nt":
        return Path(path.parent) if posix_cwd is None else posix_cwd
    anchor = path.anchor
    if anchor.startswith("\\\\?\\"):
        if anchor[:8].casefold() == "\\\\?\\unc\\":
            anchor = "\\\\" + anchor[8:]
        elif len(anchor) >= 6 and anchor[5] == ":":
            anchor = anchor[4:]
        else:
            anchor = ""
    if anchor:
        return Path(anchor)
    return Path(os.environ.get("SystemDrive", "C:") + "\\")

if TYPE_CHECKING:
    from .runtime_source import ResolvedSource


def _runtime_installer() -> Any:
    from .self_install import _runtime_installer as selected
    factory: Callable[[], Any] = selected
    return factory()


def _runtime_scripts() -> Path:
    from .self_install import _runtime_scripts as selected
    return selected()


def running_payload_dir() -> Path:
    from .self_install import running_payload_dir as selected
    return selected()


def preparer() -> Path:
    scripts = _runtime_scripts()
    for directory in ("runtime-source-tools/tools", "runtime-input-provider/tools", "runtime-source-tools"):
        packaged = scripts / directory / "prepare_runtime_source.py"
        if packaged.is_file():
            return packaged
    # Source development uses this checkout's canonical tools, never fetched code.
    payload = running_payload_dir()
    if (payload.parent / ".git").exists():
        canonical = payload.parent / "tools/prepare_runtime_source.py"
        if canonical.is_file():
            return canonical
    raise ValueError("Manager source preparation assets are unavailable; repair the Manager payload")


def _validate_application_extras(
    names: tuple[str, ...], extras: Mapping[str, tuple[str, ...]] | None,
) -> dict[str, tuple[str, ...]]:
    if extras is None:
        return {}
    if (
        not isinstance(extras, Mapping) or set(extras) - set(names)
        or any(
            not isinstance(values, tuple) or len(values) > 64
            or any(
                not isinstance(value, str)
                or re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", value) is None
                for value in values
            )
            or len(set(values)) != len(values)
            for values in extras.values()
        )
    ):
        raise ValueError("Application extras require bounded unique names for selected components")
    return {name: values for name, values in extras.items() if values}


def _require_fresh_output(output: Path, *, native: Callable[[Path], str]) -> None:
    if os.path.lexists(Path(native(output))):
        raise ValueError(f"Preparation output path already exists: {output}")


def _discard_failed_output(output: Path, *, native: Callable[[Path], str]) -> None:
    """Best-effort, symlink-safe removal of a failed/partial exclusively allocated output dir."""
    import stat
    from agent_procutil.scratch import remove_scratch

    target = Path(native(output))
    try:
        info = target.lstat()
    except OSError:
        return
    if (
        stat.S_ISLNK(info.st_mode)
        or not stat.S_ISDIR(info.st_mode)
        or bool(getattr(info, "st_file_attributes", 0) & 0x400)
    ):
        return
    try:
        remove_scratch(target, expected_directory_identity=(info.st_dev, info.st_ino))
    except OSError:
        return


_HEARTBEAT_INTERVAL_S = 15.0


@contextmanager
def _preparation_heartbeat(
    label: str, *, interval_s: float = _HEARTBEAT_INTERVAL_S,
) -> Iterator[None]:
    """Emit periodic human-operation progress lines during long preparation children."""
    try:
        from update_telemetry.human import current_operation
    except ImportError:
        yield
        return
    operation = current_operation()
    if operation is None or interval_s <= 0:
        yield
        return
    operation.progress(f"{label} starting", state="running")
    stop = threading.Event()

    def _beat() -> None:
        while not stop.wait(interval_s):
            operation.progress(f"{label} still working", state="running")

    thread = threading.Thread(
        target=_beat, name=f"update-heartbeat-{label}", daemon=True,
    )
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=1.0)


def prepare_footprint(
    tool: Path, resolved: ResolvedSource, output: Path, *,
    deadline: float, environment: dict[str, str] | None = None,
    applications: tuple[str, ...] = (),
    extras: Mapping[str, tuple[str, ...]] | None = None,
    reuse_root: Path | None = None,
) -> Path:
    """Export a complete footprint with its compatible or fresh release producer."""
    from .runtime_build_toolkit import application_builders, release_preparer

    if not output.is_absolute():
        raise ValueError("Application footprint preparation requires an absolute output")
    with release_preparer(
        tool, resolved, output.parent, deadline=deadline, owners=application_builders(applications),
    ) as selected_tool:
        return _prepare_footprint(
            selected_tool, resolved, output, deadline=deadline, environment=environment,
            applications=applications, extras=extras, reuse_root=reuse_root,
        )


def _prepare_footprint(
    tool: Path, resolved: ResolvedSource, output: Path, *,
    deadline: float, environment: dict[str, str] | None = None,
    applications: tuple[str, ...] = (),
    extras: Mapping[str, tuple[str, ...]] | None = None,
    reuse_root: Path | None = None,
) -> Path:
    """Export a complete footprint with the selected producer.

    ``applications`` names the applications to prepare with their first-party
    closure; none prepares the Manager alone.
    """
    remaining = deadline - time.monotonic()
    if not math.isfinite(remaining) or not 0 < remaining <= 7200:
        raise ValueError("Application footprint preparation requires a live finite deadline")
    validated_extras = _validate_application_extras(
        applications or ("worktree-manager",), extras,
    )
    provider = tool.parent / "application_footprint.py"
    if not provider.is_file() or resolved.main_head is None or not output.is_absolute():
        raise ValueError("Manager application footprint preparation assets or Main seed are unavailable")
    engine = _runtime_installer().engine
    if resolved.selection.branch == "main" and (tool.parent / "bootstrap_manager_release.py").is_file():
        from .runtime_source_release import try_prepare_released_footprint

        released_footprint = try_prepare_released_footprint(
            tool, resolved, output, engine=engine, deadline=deadline,
            environment=environment, applications=applications, extras=validated_extras,
        )
        if released_footprint is not None:
            return released_footprint
    native: Callable[[Path], str] = engine._native_retained_path
    command = [
        native(Path(sys.executable)), "-I", "-B", "-X", "utf8", native(provider),
        "--source-checkout", str(resolved.checkout), "--source-commit", resolved.commit,
        "--main-head", resolved.main_head, "--branch", resolved.selection.branch,
        "--output", native(output), "--timeout", str(remaining),
    ]
    for name in applications:
        command.extend(["--application", name])
    if validated_extras:
        command.extend([
            "--application-extras",
            json.dumps({name: list(values) for name, values in validated_extras.items()}, sort_keys=True),
        ])
    if Path(resolved.selection.repo).is_absolute():
        command.extend(["--source-descriptor", json.dumps({
            "source": "directory", "path": resolved.selection.repo,
        }, sort_keys=True)])
    from .application_footprints import install_footprint

    if install_footprint() == "new":
        command.append("--published-applications")
    if reuse_root is not None and reuse_root.is_absolute() and reuse_root.is_dir():
        command.extend(["--reuse-root", native(reuse_root)])
    return _run_footprint_json(
        engine, provider, command, output,
        label="Application footprint preparation", heartbeat="prepare-footprint",
        remaining=remaining, deadline=deadline, environment=environment,
    )


def _run_footprint_json(
    engine: Any, provider: Path, command: list[str], output: Path, *,
    label: str, heartbeat: str, remaining: float, deadline: float,
    environment: dict[str, str] | None,
) -> Path:
    from .engine_environment import _engine_environment

    native: Callable[[Path], str] = engine._native_retained_path
    _require_fresh_output(output, native=native)
    _ensure_private_parent(output.parent, native=native)
    child_env = _engine_environment(environment)
    try:
        try:
            with _preparation_heartbeat(heartbeat):
                result = engine.run_owned(
                    command, cwd=_windows_safe_cwd(provider), env=child_env,
                    timeout=remaining, deadline=deadline, procutil=agent_procutil, construction_fd=None,
                )
        except subprocess.CalledProcessError as error:
            raise RuntimeError(_format_preparer_failure(label, error, environment=child_env)) from error
        if (
            not isinstance(result.stdout, str) or len(result.stdout.encode("utf-8")) > 65536
            or time.monotonic() >= deadline
        ):
            raise ValueError(f"{label} returned an over-budget receipt")
        record = json.loads(result.stdout)
        expected = output / "footprint"
        if (
            not isinstance(record, dict) or set(record) != {"footprint"}
            or not isinstance(record["footprint"], str)
            or Path(native(Path(record["footprint"]))) != Path(native(expected))
        ):
            raise ValueError(f"{label} returned a different output")
        return expected
    except BaseException:
        _discard_failed_output(output, native=native)
        raise


def export_prepared_manager_footprint(
    tool: Path, snapshot: Path, output: Path, *,
    deadline: float, environment: dict[str, str] | None = None,
) -> Path:
    """Export an already-prepared ``worktree-manager`` snapshot into a footprint directory."""
    remaining = deadline - time.monotonic()
    if not math.isfinite(remaining) or not 0 < remaining <= 7200:
        raise ValueError("Manager footprint export requires a live finite deadline")
    provider = tool.parent / "application_footprint.py"
    if not provider.is_file() or not output.is_absolute() or not snapshot.is_absolute():
        raise ValueError("Manager footprint export requires available tooling and absolute paths")
    engine = _runtime_installer().engine
    native: Callable[[Path], str] = engine._native_retained_path
    command = [
        native(Path(sys.executable)), "-I", "-B", "-X", "utf8", native(provider),
        "--export-snapshots", json.dumps({"worktree-manager": native(snapshot)}, sort_keys=True),
        "--output", native(output / "footprint"), "--timeout", str(remaining),
    ]
    return _run_footprint_json(
        engine, provider, command, output,
        label="Manager footprint export", heartbeat="export-manager-footprint",
        remaining=remaining, deadline=deadline, environment=environment,
    )


def _load_local_promoted_fs(tool: Path) -> Any | None:
    fs_helper = tool.parent / "_local_promoted_footprint_fs.py"
    if not fs_helper.is_file():
        return None
    spec = importlib.util.spec_from_file_location("_manager_local_promoted_fs", fs_helper)
    if spec is None or spec.loader is None:
        raise ValueError(f"Local promotion lease helper is unavailable: {fs_helper}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@contextmanager
def resolve_leased_promoted_override(
    tool: Path | None,
    *,
    root: Path | None = None,
    env: Mapping[str, str] | None = None,
    deadline: float,
    require_lease: bool = False,
) -> Iterator[tuple[Path, dict[str, Any], Path] | None]:
    """Acquire the shared footprint lease BEFORE validating the selected promoted override."""
    from contextlib import ExitStack

    module = _load_local_promoted_fs(tool) if tool is not None else None
    if require_lease and (
        module is None
        or not hasattr(module, "hold_footprint_lease")
        or not hasattr(module, "hold_generation_lease")
    ):
        raise promoted_footprint.PromotedFootprintError(
            "Local promoted-footprint lease helper is unavailable; refusing unleased consumption"
        )
    with ExitStack() as stack:
        folder: Path | None = None
        for _attempt in range(3):
            candidate = promoted_footprint.resolve_promoted_footprint_override_path(root=root, env=env)
            if candidate is None:
                yield None
                return
            attempt_stack = ExitStack()
            try:
                if module is not None and hasattr(module, "hold_footprint_lease"):
                    attempt_stack.enter_context(
                        module.hold_footprint_lease(candidate, exclusive=False, deadline=deadline)
                    )
                rechecked = promoted_footprint.resolve_promoted_footprint_override_path(root=root, env=env)
                if rechecked is None:
                    attempt_stack.close()
                    yield None
                    return
                if rechecked.resolve(strict=False) == candidate.resolve(strict=False):
                    stack.enter_context(attempt_stack)
                    folder = candidate
                    break
                attempt_stack.close()
            except Exception:
                attempt_stack.close()
                raise
        if folder is None:
            raise promoted_footprint.PromotedFootprintError(
                "Promoted-footprint override target kept changing during lease acquisition"
            )
        metadata = promoted_footprint.validate_promoted_directory(folder, deadline=deadline)
        target = promoted_footprint.promoted_generation_root(folder, metadata)
        manifest = metadata.get("manifest")
        generation_dir = manifest.get("generation_dir") if isinstance(manifest, dict) else None
        if (
            metadata.get("kind") == "local-promotion"
            and isinstance(generation_dir, str)
            and generation_dir
            and module is not None
        ):
            target = stack.enter_context(
                module.hold_generation_lease(folder, generation_dir, deadline=deadline)
            )
            gen_meta = promoted_footprint.validate_promoted_directory(target, deadline=deadline)
            if (
                gen_meta.get("kind") != "local-promotion"
                or gen_meta["manifest"]["source_commit"] != metadata["manifest"]["source_commit"]
            ):
                raise ValueError("Leased local promoted generation differs from root selector")
        yield folder, metadata, target


@contextmanager
def lease_local_footprint(
    tool: Path, local_folder: Path, metadata: dict[str, Any], *, deadline: float,
) -> Iterator[Path]:
    """Pin and lease the selected local-promotion footprint or generation through preparation."""
    target = promoted_footprint.promoted_generation_root(local_folder, metadata)
    manifest = metadata.get("manifest")
    generation_dir = manifest.get("generation_dir") if isinstance(manifest, dict) else None
    module = _load_local_promoted_fs(tool)
    if module is not None:
        if isinstance(generation_dir, str) and generation_dir:
            with module.hold_generation_lease(local_folder, generation_dir, deadline=deadline) as gen_root:
                yield gen_root
                return
        if hasattr(module, "hold_footprint_lease"):
            with module.hold_footprint_lease(target, exclusive=False, deadline=deadline) as leased_root:
                yield leased_root
                return
    yield target


def prepare_local_footprint(
    tool: Path, local_folder: Path, output: Path, *,
    commit: str, deadline: float, environment: dict[str, str] | None = None,
    applications: tuple[str, ...] = (),
    extras: Mapping[str, tuple[str, ...]] | None = None,
) -> Path:
    """Export a complete footprint from a validated local-promotion folder without GitHub calls."""
    from .application_footprints import install_footprint
    from .engine_environment import _engine_environment

    remaining = deadline - time.monotonic()
    if not math.isfinite(remaining) or not 0 < remaining <= 7200:
        raise ValueError("Local application footprint preparation requires a live finite deadline")
    validated_extras = _validate_application_extras(
        applications or ("worktree-manager",), extras,
    )
    provider = tool.parent / "bootstrap_manager_release.py"
    if not provider.is_file() or not output.is_absolute():
        raise ValueError("Manager local footprint preparation assets are unavailable")
    engine = _runtime_installer().engine
    native: Callable[[Path], str] = engine._native_retained_path
    command = [
        native(Path(sys.executable)), "-I", "-B", "-X", "utf8", native(provider),
        "--local-promoted-footprint", str(local_folder),
        "--commit", commit,
        "--output", native(output),
        "--deadline", str(deadline),
    ]
    for name in applications:
        command.extend(["--component", name])
    for name, values in sorted(validated_extras.items()):
        if name == "agent-index" and set(values) == {"server", "store"}:
            command.append("--index-host")
        elif name == "chat-service" and set(values) == {"service"}:
            command.append("--chat-host")
        else:
            raise ValueError(f"Local footprint preparation does not support extras for {name}: {values}")
    if applications and install_footprint() == "new":
        command.append("--published-applications")
    _require_fresh_output(output, native=native)
    _ensure_private_parent(output.parent, native=native)
    child_env = _engine_environment(environment)
    try:
        try:
            with _preparation_heartbeat("prepare-local-footprint"):
                result = engine.run_owned(
                    command, cwd=_windows_safe_cwd(provider),
                    env=child_env,
                    timeout=remaining, deadline=deadline, procutil=agent_procutil, construction_fd=None,
                )
        except subprocess.CalledProcessError as error:
            raise RuntimeError(
                _format_preparer_failure(
                    "Local application footprint preparation", error, environment=child_env,
                )
            ) from error
        if (
            not isinstance(result.stdout, str) or len(result.stdout.encode("utf-8")) > 65536
            or time.monotonic() >= deadline
        ):
            raise ValueError("Local application footprint preparation returned an over-budget receipt")
        reported = result.stdout.strip()
        if not reported or Path(native(Path(reported))) != Path(native(output / "footprint")):
            raise ValueError("Local application footprint preparer returned a different output")
        return output / "footprint"
    except BaseException:
        _discard_failed_output(output, native=native)
        raise


def prepare_local_applications(
    tool: Path, local_folder: Path, names: tuple[str, ...], output: Path, *,
    commit: str, deadline: float, environment: dict[str, str] | None = None,
    extras: Mapping[str, tuple[str, ...]] | None = None,
) -> dict[str, Path]:
    """Prepare a portfolio of per-application snapshots from one leased local-promotion child."""
    from .engine_environment import _engine_environment

    remaining = deadline - time.monotonic()
    if (
        isinstance(deadline, bool) or not isinstance(deadline, (int, float))
        or not math.isfinite(remaining) or not 0 < remaining <= 7200
    ):
        raise ValueError("Local application preparation requires a live finite deadline")
    if (
        not names or len(names) > 64
        or any(not isinstance(name, str) or re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) is None
               for name in names)
        or len(set(names)) != len(names)
        or not output.is_absolute()
    ):
        raise ValueError("Local application preparation requires a bounded portfolio and absolute output")
    validated_extras = _validate_application_extras(names, extras)
    provider = tool.parent / "bootstrap_manager_release.py"
    if not provider.is_file():
        raise ValueError("Manager local footprint preparation assets are unavailable")
    engine = _runtime_installer().engine
    native: Callable[[Path], str] = engine._native_retained_path
    command = [
        native(Path(sys.executable)), "-I", "-B", "-X", "utf8", native(provider),
        "--local-promoted-footprint", str(local_folder),
        "--commit", commit,
        "--output", native(output),
        "--snapshots",
        "--deadline", str(deadline),
    ]
    for name in names:
        command.extend(["--component", name])
    if validated_extras:
        command.extend([
            "--application-extras",
            json.dumps({name: list(values) for name, values in validated_extras.items()}, sort_keys=True),
        ])
    _require_fresh_output(output, native=native)
    _ensure_private_parent(output.parent, native=native)
    child_env = _engine_environment(environment)
    try:
        try:
            with _preparation_heartbeat("prepare-local-applications"):
                result = engine.run_owned(
                    command, cwd=_windows_safe_cwd(provider),
                    env=child_env,
                    timeout=remaining, deadline=deadline, procutil=agent_procutil, construction_fd=None,
                )
        except subprocess.CalledProcessError as error:
            raise ValueError(
                _format_preparer_failure(
                    "Local application preparation", error, environment=child_env,
                )
            ) from error
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            raise ValueError(f"Local application preparation failed: {error}") from error
        if (
            not isinstance(result.stdout, str) or len(result.stdout.encode("utf-8")) > 4 << 20
            or time.monotonic() >= deadline
        ):
            raise ValueError("Local application preparation returned an over-budget receipt")
        record = json.loads(result.stdout)
        if not isinstance(record, dict) or set(record) != set(names):
            raise ValueError("Local application preparer returned a different portfolio")
        snapshots: dict[str, Path] = {}
        for name, value in record.items():
            if not isinstance(value, str) or not Path(value).is_absolute() or ".." in Path(value).parts:
                raise ValueError(f"Local application preparer returned an invalid snapshot for {name}")
            snapshot = Path(native(Path(value)))
            expected = Path(native(output / "profiles" / name / "snapshot"))
            if snapshot != expected:
                raise ValueError(f"Local application preparer returned a different snapshot for {name}")
            snapshots[name] = snapshot
        return snapshots
    except BaseException:
        _discard_failed_output(output, native=native)
        raise


def prepare(tool: Path, resolved: ResolvedSource, name: str, output: Path) -> dict[str, Any]:
    from agent_procutil import no_window_kwargs
    from .engine_environment import _engine_environment

    command = [
        sys.executable, "-I", "-B", "-X", "utf8", str(tool),
        "--source", str(resolved.checkout), "--commit", resolved.commit,
        "--branch", resolved.selection.branch, "--plugin", name, "--output", str(output),
    ]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, encoding="utf-8", errors="replace",
            stdin=subprocess.DEVNULL, env=_engine_environment(),
            timeout=600, check=False, **no_window_kwargs(),
        )
    except subprocess.SubprocessError as error:
        raise ValueError(f"Runtime source preparation for {name} failed: {error}") from error
    if result.returncode:
        raise ValueError(f"Runtime source preparation for {name} failed: {result.stderr.strip()}")
    record = json.loads(result.stdout)
    if (
        not isinstance(record, dict) or not isinstance(record.get("payload"), str)
        or not isinstance(record.get("identity"), dict)
    ):
        raise ValueError(f"Runtime source preparer returned an invalid receipt for {name}")
    payload = Path(record["payload"])
    identity = record["identity"]
    if (
        not payload.is_absolute() or not output.is_absolute() or ".." in payload.parts
        or identity.get("plugin") != name
        or not isinstance(identity.get("package_version"), str)
        or identity.get("source_commit") != resolved.commit
        or identity.get("source_tree") != resolved.tree
    ):
        raise ValueError(f"Runtime source preparer returned a different selection for {name}")
    installer = _runtime_installer()
    native = installer.engine._native_retained_path
    if Path(native(payload.parent)) != Path(native(output / name)):
        raise ValueError(f"Runtime source preparer returned a different selection for {name}")
    observed = installer.runtime_source.read_source_identity(
        Path(native(payload)), identity.get("package_version"), plugin=name,
    )
    if observed is None or observed.document() != identity or payload.name != observed.runtime_version:
        raise ValueError(f"Runtime source preparer returned conflicting bytes for {name}")
    return {
        "payload": str(payload),
        "identity": {"runtime_source": identity, "runtime_version": observed.runtime_version},
    }


_ISOLATED_PROVIDER = (
    "import runpy,sys;sys.path.append(sys.argv[1]);"
    "sys.argv=sys.argv[2:];runpy.run_path(sys.argv[0],run_name='__main__')"
)
_RECOVERY_PROVIDER = (
    "import json,runpy,sys;prefix=json.loads(sys.argv[1]);sys.path.append(prefix[-1]);"
    "sys.argv=sys.argv[2:];"
    "runpy.run_path(sys.argv[0],run_name='__main__',init_globals={'_PROFILE_PYTHON':prefix})"
)


def _application_provider_command(
    native: Callable[[Path], str], provider: Path, tool_dependencies: Path | None,
) -> list[str]:
    python = native(Path(sys.executable))
    script = native(provider)
    if tool_dependencies is None:
        return [python, "-I", "-B", "-X", "utf8", script]
    from .runtime_source import _ordinary

    _ordinary(tool_dependencies)
    if not tool_dependencies.is_absolute() or not tool_dependencies.is_dir():
        raise ValueError("Application producer requires an ordinary recovery tool dependency directory")
    prefix = [python, "-I", "-S", "-B", "-X", "utf8", "-c"]
    worker = [*prefix, _ISOLATED_PROVIDER, native(tool_dependencies)]
    return [*prefix, _RECOVERY_PROVIDER, json.dumps(worker), script]


def prepare_applications(
    tool: Path, resolved: ResolvedSource, names: tuple[str, ...], output: Path, *,
    deadline: float, environment: dict[str, str] | None = None,
    extras: dict[str, tuple[str, ...]] | None = None,
    uv: Path | None = None,
    source_descriptor: dict[str, Any] | None = None,
    tool_dependencies: Path | None = None,
) -> dict[str, Path]:
    """Run the compatible or fresh release provider under existing custody."""
    from .runtime_build_toolkit import application_builders, release_preparer

    if not output.is_absolute():
        raise ValueError("Application preparation requires an absolute output")
    with release_preparer(
        tool, resolved, output.parent, deadline=deadline, owners=application_builders(names),
    ) as selected_tool:
        return _prepare_applications(
            selected_tool, resolved, names, output,
            deadline=deadline, environment=environment, extras=extras, uv=uv,
            source_descriptor=source_descriptor, tool_dependencies=tool_dependencies,
        )


def _prepare_applications(
    tool: Path, resolved: ResolvedSource, names: tuple[str, ...], output: Path, *,
    deadline: float, environment: dict[str, str] | None = None,
    extras: dict[str, tuple[str, ...]] | None = None,
    uv: Path | None = None,
    source_descriptor: dict[str, Any] | None = None,
    tool_dependencies: Path | None = None,
) -> dict[str, Path]:
    if (
        isinstance(deadline, bool) or not isinstance(deadline, (int, float))
        or not math.isfinite(deadline) or deadline <= time.monotonic()
    ):
        raise ValueError("Application preparation requires a live finite deadline")
    if (
        not names or len(names) > 64
        or any(not isinstance(name, str) or re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) is None
               for name in names)
        or len(set(names)) != len(names)
        or not output.is_absolute()
        or resolved.main_head is None
    ):
        raise ValueError("Application preparation requires a bounded portfolio, absolute output and Main seed")
    if extras is not None and not isinstance(extras, dict):
        raise ValueError("Application extras require bounded unique names for selected components")
    _validate_application_extras(names, extras)
    provider = tool.parent / "local_install_source.py"
    if not provider.is_file():
        raise ValueError("Manager complete-application preparation assets are unavailable; update Manager")
    installer = _runtime_installer()
    selected_uv = str(uv) if uv is not None else shutil.which("uv")
    if selected_uv is None:
        raise ValueError("uv is required for complete-application preparation")
    selected_uv = installer.engine._select_uv_executable(selected_uv)
    if resolved.selection.branch == "main" and (tool.parent / "bootstrap_manager_release.py").is_file():
        from .runtime_source_release import try_prepare_released_applications

        released = try_prepare_released_applications(
            tool, resolved, names, output, installer=installer, selected_uv=selected_uv,
            deadline=deadline, environment=environment, extras=extras,
            tool_dependencies=tool_dependencies,
        )
        if released is not None:
            return released
    native: Callable[[Path], str] = installer.engine._native_retained_path
    command = [
        *_application_provider_command(native, provider, tool_dependencies),
        "--source-checkout", str(resolved.checkout), "--source-commit", resolved.commit,
        "--main-head", resolved.main_head, "--branch", resolved.selection.branch,
        "--output", native(output), "--prepare-applications", "--uv", selected_uv,
        "--deadline", str(deadline),
    ]
    for name in names:
        command.extend(["--project", name])
    if extras is not None:
        command.extend(["--application-extras", json.dumps(extras, sort_keys=True)])
    if source_descriptor is not None:
        command.extend(["--source-descriptor", json.dumps(source_descriptor, sort_keys=True)])
    return _run_application_preparer(
        installer, provider, command, names, output, deadline=deadline, environment=environment,
    )


def _run_application_preparer(
    installer: Any, provider: Path, command: list[str], names: tuple[str, ...], output: Path, *,
    deadline: float, environment: dict[str, str] | None,
) -> dict[str, Path]:
    """Run a portfolio provider in a fresh private output and validate its sibling snapshots."""
    from .engine_environment import _engine_environment

    native: Callable[[Path], str] = installer.engine._native_retained_path
    _require_fresh_output(output, native=native)
    _ensure_private_parent(output.parent, native=native)
    child_env = _engine_environment(environment)
    try:
        try:
            with _preparation_heartbeat("prepare-applications"):
                result = installer.engine.run_owned(
                    command, cwd=_windows_safe_cwd(provider), env=child_env,
                    timeout=deadline - time.monotonic(), deadline=deadline,
                    procutil=agent_procutil, construction_fd=None,
                )
        except subprocess.CalledProcessError as error:
            raise ValueError(
                _format_preparer_failure(
                    "Complete-application preparation", error, environment=child_env,
                )
            ) from error
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            raise ValueError(f"Complete-application preparation failed: {error}") from error
        if (
            not isinstance(result.stdout, str) or len(result.stdout.encode("utf-8")) > 4 << 20
            or time.monotonic() >= deadline
        ):
            raise ValueError("Application preparation returned an over-budget receipt")
        record = json.loads(result.stdout)
        if not isinstance(record, dict) or set(record) != set(names):
            raise ValueError("Application preparer returned a different portfolio")
        snapshots = {}
        preparation_roots = set()
        for name, value in record.items():
            if not isinstance(value, str) or not Path(value).is_absolute() or ".." in Path(value).parts:
                raise ValueError("Application preparer returned an invalid snapshot")
            snapshot = Path(native(Path(value)))
            if len(snapshot.parents) < 3:
                raise ValueError("Application preparer returned a different snapshot")
            preparation_root = snapshot.parents[2]
            if (
                preparation_root.parent != Path(native(output)).parent
                or snapshot != preparation_root / "profiles" / name / "snapshot"
            ):
                raise ValueError("Application preparer returned a different snapshot")
            preparation_roots.add(preparation_root)
            snapshots[name] = snapshot
        if len(preparation_roots) != 1:
            raise ValueError("Application preparer returned snapshots from different preparations")
        return snapshots
    except BaseException:
        _discard_failed_output(output, native=native)
        raise


_FULL_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def prepare_adopter_applications(
    tool: Path, checkout: Path, commit: str, ref: str, projects: tuple[str, ...], output: Path, *,
    deadline: float, environment: dict[str, str] | None = None, uv: Path | None = None,
) -> dict[str, Path]:
    """Prepare an adopter repository's projects at an exact commit of its fetched default branch.

    Separate from suite promotion: no Main seed or branch convention; the producer
    admits ``commit`` only when it is merged into ``ref``.
    """
    if (
        isinstance(deadline, bool) or not isinstance(deadline, (int, float))
        or not math.isfinite(deadline) or deadline <= time.monotonic()
    ):
        raise ValueError("Adopter application preparation requires a live finite deadline")
    if (
        not projects or len(projects) > 64 or len(set(projects)) != len(projects)
        or any(re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name) is None for name in projects)
        or not output.is_absolute() or not checkout.is_absolute()
        or _FULL_COMMIT.fullmatch(commit) is None
        or re.fullmatch(r"refs/remotes/[A-Za-z0-9._/-]+", ref) is None or ".." in ref
    ):
        raise ValueError(
            "Adopter application preparation requires bounded projects, an absolute checkout and output, "
            "a full commit and a fetched default-branch ref"
        )
    provider = tool.parent / "local_install_source.py"
    if not provider.is_file():
        raise ValueError("Manager adopter-application preparation assets are unavailable; update Manager")
    installer = _runtime_installer()
    selected_uv = str(uv) if uv is not None else shutil.which("uv")
    if selected_uv is None:
        raise ValueError("uv is required for adopter-application preparation")
    selected_uv = installer.engine._select_uv_executable(selected_uv)
    native: Callable[[Path], str] = installer.engine._native_retained_path
    command = [
        native(Path(sys.executable)), "-I", "-B", "-X", "utf8", native(provider),
        "--prepare-applications", "--source-checkout", str(checkout), "--source-commit", commit,
        "--adopter-ref", ref, "--uv", selected_uv, "--deadline", str(deadline),
        "--output", native(output),
    ]
    for name in projects:
        command.extend(["--project", name])
    return _run_application_preparer(
        installer, provider, command, projects, output, deadline=deadline, environment=environment,
    )


def export_prepared_footprint(
    tool: Path, snapshots: Mapping[str, Path], dependencies: Mapping[str, tuple[str, ...]], output: Path, *,
    deadline: float, environment: dict[str, str] | None = None, projects: Mapping[str, str] | None = None,
) -> Path:
    """Export already-prepared snapshots, in the given order, with the packaged exporter.

    ``projects`` maps a snapshot key to its project key when they differ.
    """
    from .engine_environment import _engine_environment

    remaining = deadline - time.monotonic()
    if not math.isfinite(remaining) or not 0 < remaining <= 7200:
        raise ValueError("Application footprint export requires a live finite deadline")
    if (
        not snapshots or not output.is_absolute()
        or any(not path.is_absolute() for path in snapshots.values())
        or any(edge not in snapshots for edges in dependencies.values() for edge in edges)
        or any(key not in snapshots for key in projects or {})
    ):
        raise ValueError("Application footprint export requires absolute snapshots and closed edges")
    provider = tool.parent / "application_footprint.py"
    if not provider.is_file():
        raise ValueError("Manager application footprint export assets are unavailable; update Manager")
    engine = _runtime_installer().engine
    native: Callable[[Path], str] = engine._native_retained_path
    command = [
        native(Path(sys.executable)), "-I", "-B", "-X", "utf8", native(provider),
        "--export-snapshots", json.dumps({name: native(path) for name, path in snapshots.items()}),
        "--dependencies", json.dumps({name: list(edges) for name, edges in dependencies.items()}, sort_keys=True),
        *(["--projects", json.dumps(dict(projects), sort_keys=True)] if projects else []),
        "--output", native(output), "--timeout", str(remaining),
    ]
    _require_fresh_output(output, native=native)
    _ensure_private_parent(output.parent, native=native)
    child_env = _engine_environment(environment)
    try:
        try:
            result = engine.run_owned(
                command, cwd=_windows_safe_cwd(provider), env=child_env,
                timeout=remaining, deadline=deadline, procutil=agent_procutil, construction_fd=None,
            )
        except subprocess.CalledProcessError as error:
            raise ValueError(
                _format_preparer_failure("Application footprint export", error, environment=child_env)
            ) from error
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            raise ValueError(f"Application footprint export failed: {error}") from error
        if (
            not isinstance(result.stdout, str) or len(result.stdout.encode("utf-8")) > 65536
            or time.monotonic() >= deadline
        ):
            raise ValueError("Application footprint export returned an over-budget receipt")
        record = json.loads(result.stdout)
        if (
            not isinstance(record, dict) or set(record) != {"footprint"}
            or not isinstance(record["footprint"], str)
            or Path(native(Path(record["footprint"]))) != Path(native(output))
        ):
            raise ValueError("Application footprint exporter returned a different output")
        return output
    except BaseException:
        _discard_failed_output(output, native=native)
        raise
