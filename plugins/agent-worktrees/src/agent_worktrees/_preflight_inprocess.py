"""Isolated in-process execution for runtime_preflight activation & footprint probes.

Replaces cold ``python -I -B`` subprocess spawns during ``runtime_preflight``
while preserving per-payload module, ``sys.path``, ``os.environ``, and working
directory isolation.
"""

from __future__ import annotations

import contextlib
import importlib
import io
import json
import os
import re
import runpy
import stat
import sys
import sysconfig
import time
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

_MAX_METADATA_BYTES = 1_048_576
_DEFAULT_FOOTPRINT_DEADLINE_S = 15.0

_ISOLATED_PREFIXES = (
    "versioned_runtime",
    "runtime_profile",
    "resolve_effective_config",
    "config_schema",
    "agent_vault",
    "agent_index",
    "configuration_context",
    "configuration_layers",
)


def _matches_isolated_prefix(name: str) -> bool:
    return any(
        name == prefix or name.startswith(prefix + ".") or name.startswith(prefix + "_")
        for prefix in _ISOLATED_PREFIXES
    )


def _trusted_interpreter_paths() -> list[str]:
    """Return trusted stdlib/site-packages roots, excluding ambient CWD/PYTHONPATH."""
    roots: list[Path] = []
    for raw in (sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix):
        if raw:
            try:
                roots.append(Path(raw).resolve())
            except OSError:
                pass
    paths_cfg = sysconfig.get_paths()
    trusted: list[str] = []
    seen: set[str] = set()

    def _add(entry: str) -> None:
        if entry and entry not in seen:
            seen.add(entry)
            trusted.append(entry)

    for key in ("stdlib", "platstdlib", "purelib", "platlib"):
        val = paths_cfg.get(key)
        if val:
            _add(val)

    for entry in sys.path:
        if not entry or entry in (".", "./"):
            continue
        try:
            resolved = Path(entry).resolve()
        except OSError:
            continue
        if any(resolved == root or resolved.is_relative_to(root) for root in roots):
            _add(entry)
    return trusted


def _is_payload_module(name: str, module: object, payload_roots: tuple[Path, ...]) -> bool:
    if _matches_isolated_prefix(name):
        return True
    origin = getattr(module, "__file__", None)
    if not isinstance(origin, str) or not origin:
        return False
    try:
        resolved = Path(origin).resolve()
    except OSError:
        return False
    return any(resolved == root or resolved.is_relative_to(root) for root in payload_roots)


def _read_ordinary_text(path: Path, *, max_bytes: int = _MAX_METADATA_BYTES) -> str:
    """Read a regular, bounded UTF-8 file; reject FIFOs, sockets, devices, and symlinks."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or (getattr(info, "st_file_attributes", 0) & 0x400):
        raise ValueError(f"metadata path is not an ordinary regular file: {path}")
    if info.st_size > max_bytes:
        raise ValueError(f"metadata file exceeds {max_bytes} bytes: {path}")
    return path.read_text(encoding="utf-8-sig")


@contextlib.contextmanager
def isolated_preflight_context(
    script_dirs: Sequence[Path],
    *,
    environment: Mapping[str, str],
    cwd: Path | None = None,
) -> Iterator[None]:
    """Run payload preflight code in-process with isolated sys.path/modules/env/cwd."""
    saved_path = list(sys.path)
    saved_modules = dict(sys.modules)
    saved_env = dict(os.environ)
    saved_cwd = os.getcwd() if cwd is not None else None
    has_fork_reg = hasattr(os, "register_at_fork")
    saved_register_at_fork: Any = getattr(os, "register_at_fork", None)
    payload_roots: list[Path] = []
    for directory in script_dirs:
        try:
            resolved = directory.resolve()
            payload_roots.append(resolved)
            if resolved.parent != resolved:
                payload_roots.append(resolved.parent)
        except OSError:
            pass
    root_tuple = tuple(dict.fromkeys(payload_roots))
    try:
        for mod_name in list(sys.modules):
            if _matches_isolated_prefix(mod_name):
                sys.modules.pop(mod_name, None)
        sys.path[:] = [str(directory) for directory in script_dirs] + _trusted_interpreter_paths()
        importlib.invalidate_caches()
        if has_fork_reg:
            # Read-only ephemeral preflight probes tear down their modules on exit;
            # suppress process-lifetime POSIX at-fork registrations to avoid leaks.
            setattr(os, "register_at_fork", lambda **_kw: None)
        os.environ.clear()
        os.environ.update(environment)
        if cwd is not None:
            os.chdir(cwd)
        yield
    finally:
        if has_fork_reg:
            setattr(os, "register_at_fork", saved_register_at_fork)
        if saved_cwd is not None:
            try:
                os.chdir(saved_cwd)
            except OSError:
                pass
        os.environ.clear()
        os.environ.update(saved_env)
        sys.path[:] = saved_path
        # Evict only payload-owned modules; retain newly imported stdlib/site-packages
        # modules so repeated probes do not re-run interpreter shutdown registrations.
        for mod_name in list(sys.modules):
            if mod_name not in saved_modules and _is_payload_module(
                mod_name, sys.modules[mod_name], root_tuple,
            ):
                sys.modules.pop(mod_name, None)
        for mod_name, module in saved_modules.items():
            if sys.modules.get(mod_name) is not module:
                sys.modules[mod_name] = module


def run_preflight_script(
    script: Path,
    argv: Sequence[str],
    *,
    cwd: Path,
    environment: Mapping[str, str],
) -> tuple[int, str]:
    """Execute a payload preflight helper script in-process without spawning Python."""
    if not script.is_file():
        return 1, ""
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    saved_argv = list(sys.argv)
    returncode = 0
    try:
        with (
            isolated_preflight_context((script.parent,), environment=environment, cwd=cwd),
            contextlib.redirect_stdout(stdout_buf),
            contextlib.redirect_stderr(stderr_buf),
        ):
            sys.argv = [str(script), *argv]
            try:
                runpy.run_path(str(script), run_name="__main__")
            except SystemExit as exc:
                if exc.code is None:
                    returncode = 0
                elif isinstance(exc.code, int):
                    returncode = exc.code
                else:
                    returncode = 1
            except Exception:
                returncode = 1
    finally:
        sys.argv = saved_argv
    return returncode, stdout_buf.getvalue()


def runtime_footprint_current(
    *,
    scripts_dir: Path,
    payload: Path,
    root: Path,
    package: str,
    plugin: str,
    prepared: bool,
    promoted_commit: str,
    environment: Mapping[str, str],
    deadline_s: float = _DEFAULT_FOOTPRINT_DEADLINE_S,
) -> bool:
    """Verify deployed runtime slot completeness in-process against deploy-manifest.json."""
    if deadline_s <= 0:
        return False
    deadline = time.monotonic() + deadline_s

    def _expired() -> bool:
        return time.monotonic() > deadline

    if (
        not (scripts_dir / "versioned_runtime.py").is_file()
        or not (scripts_dir / "versioned_runtime_readiness.py").is_file()
    ):
        return False
    if not prepared and plugin == "agent-containers" and not (scripts_dir / "runtime_profile.py").is_file():
        return False
    try:
        deployment = json.loads(_read_ordinary_text(root / "deploy-manifest.json"))
        if _expired():
            return False
        with isolated_preflight_context((scripts_dir,), environment=environment):
            runtime = importlib.import_module("versioned_runtime")
            readiness = importlib.import_module("versioned_runtime_readiness")
            if _expired():
                return False
            if prepared:
                expected = deployment.get("runtime_version")
            elif plugin == "agent-containers":
                runtime_profile = importlib.import_module("runtime_profile")
                target = runtime_profile._select_target(root, payload, None, None, None)
                if (
                    target.package_version != package
                    or deployment.get("runtime_profile") != target.profile
                    or deployment.get("runtime_version") != target.runtime_version
                    or deployment.get("runtime_source")
                    != runtime_profile.source.manifest_fields(target.identity).get("runtime_source")
                ):
                    return False
                expected = target.runtime_version
            elif promoted_commit:
                rs = deployment.get("runtime_source")
                rv = deployment.get("runtime_version")
                if (
                    isinstance(rs, dict)
                    and rs.get("plugin") == plugin
                    and rs.get("package_version") == package
                    and rs.get("source_commit") == promoted_commit
                    and isinstance(rv, str)
                ):
                    vrs = importlib.import_module("versioned_runtime_source")
                    digest = vrs.assembly_hash(payload)
                    if _expired():
                        return False
                    expected_base = vrs.runtime_version(package, promoted_commit, digest)
                    rv_ok = (
                        rs.get("assembly_hash") == digest
                        and rs.get("runtime_version") == expected_base
                        and (
                            rv == expected_base
                            or re.fullmatch(
                                re.escape(expected_base) + r"\.repair\.[0-9a-f]{32}", rv,
                            )
                            is not None
                        )
                    )
                    if not rv_ok:
                        return False
                    expected = rv
                elif (payload / "scripts" / "versioned_runtime_source.py").is_file():
                    return False
                else:
                    expected = readiness.deployment_runtime_version(payload, package, plugin, deployment)
            else:
                expected = readiness.deployment_runtime_version(payload, package, plugin, deployment)
            if _expired():
                return False
            marker = root / "current-version"
            if marker.exists() or marker.is_symlink():
                current_text = _read_ordinary_text(marker).strip()
                if _expired():
                    return False
                return bool(
                    current_text == expected
                    and runtime.is_complete(root, expected)
                    and runtime.slot_python(root, expected) is not None
                )
            return bool(
                not prepared
                and expected == package
                and any(
                    not runtime._is_link(root / name) and (root / name / sub).is_file()
                    for name in (".venv", "venv")
                    for sub in runtime.SLOT_PYTHON_SUBPATHS
                )
            )
    except (
        OSError, ValueError, KeyError, TypeError, ImportError, AttributeError, RuntimeError, SyntaxError,
    ):
        return False
