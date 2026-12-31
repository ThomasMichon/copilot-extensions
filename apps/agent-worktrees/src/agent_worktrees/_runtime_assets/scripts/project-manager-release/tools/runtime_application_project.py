"""Emit wheel-first uv application projects without installing them."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import re
import shutil
import sys
from collections.abc import Iterable
from typing import Any, TypedDict
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "libs" / "installer-engine"))
from runtime_application_binstubs import slot_binstubs  # noqa: E402
from runtime_application_install import callback_timeouts, removal_callback  # noqa: E402

def helper_supports_runtime_scope(payload_dir: Path) -> bool:
    helper = payload_dir / "scripts" / "install_source.py"
    if not helper.is_file() or helper.is_symlink():
        return False
    try:
        tree = ast.parse(helper.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeError):
        return False
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "APPLICATION_INSTALL_CAPABILITIES"
            for target in node.targets
        ):
            try:
                caps = ast.literal_eval(node.value)
            except (SyntaxError, ValueError):
                return False
            return isinstance(caps, (tuple, list)) and "runtime-scope/v1" in caps
    return False


_ROOTS = {
    "worktree-manager": ("WORKTREE_MANAGER_ROOT", ".worktree-manager"),
    "agent-worktrees": ("AGENT_WORKTREES_ROOT", ".agent-worktrees"),
    "agent-bridge": ("AGENT_BRIDGE_INSTALL_DIR", ".agent-bridge"),
    "agent-mcp": ("AGENT_MCP_INSTALL_DIR", ".agent-mcp"),
    "agent-dispatch": ("AGENT_DISPATCH_INSTALL_DIR", ".agent-dispatch"),
    "agent-dispatch-service": ("AGENT_DISPATCH_INSTALL_DIR", ".agent-dispatch"),
    "agent-index-engine": ("AGENT_INDEX_ENGINE_HOME", ".agent-index/engine"),
}
_START_CALLBACKS = {
    "agent-bridge", "agent-codespaces",
    "agent-dispatch", "agent-dispatch-service",
    "agent-pull-requests", "agent-vault",
    "agent-ssh-service",
}
_NO_CALLBACKS = {
    "agent-logger", "agent-machines", "agent-ssh",
    "fleet-manager", "agent-remote-driver",
    "agent-pull-requests-service",
    "agent-chat-service",
    "agent-index", "agent-index-service", "agent-index-engine",
}


_UNIVERSAL_RUNTIME_SCOPES = {
    "worktree-manager", "agent-worktrees", "agent-logger",
    "agent-pull-requests", "agent-pull-requests-service",
    "agent-ssh", "agent-ssh-service",
    "agent-remote-driver", "fleet-manager", "agent-chat-service",
}
_MACHINE_GATED_RUNTIME_SCOPES = {
    "agent-bridge", "agent-codespaces", "agent-containers",
    "agent-dispatch", "agent-dispatch-service",
    "agent-index", "agent-index-service", "agent-index-engine",
    "agent-machines", "agent-mcp", "agent-vault",
}
_VALID_RUNTIME_SCOPES = ("universal", "machine-gated")


class _ApplicationPath(TypedDict):
    path: str


class _ApplicationSource(_ApplicationPath, total=False):
    editable: bool


def root_binding(name: str) -> tuple[str, str]:
    return _ROOTS.get(name, (name.upper().replace("-", "_") + "_HOME", "." + name))


def runtime_scope(
    name: str, *, metadata: dict[str, Any] | None = None, payload: Path | None = None,
) -> str | None:
    tool = (metadata or {}).get("tool", {})
    settings = tool.get("copilot-extensions", {}) if isinstance(tool, dict) else {}
    declaration = settings.get("application") if isinstance(settings, dict) else None
    if isinstance(declaration, dict) and "runtime_scope" in declaration:
        declared = declaration["runtime_scope"]
        if not isinstance(declared, str) or declared not in _VALID_RUNTIME_SCOPES:
            raise ValueError(f"application runtime_scope must be one of {_VALID_RUNTIME_SCOPES}")
        return declared
    if payload is not None:
        manifest = payload / "plugin.json"
        if manifest.is_file() and not manifest.is_symlink():
            try:
                parsed = json.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                parsed = None
            if isinstance(parsed, dict) and parsed.get("runtimeScope") in _VALID_RUNTIME_SCOPES:
                return str(parsed["runtimeScope"])
    if name in _UNIVERSAL_RUNTIME_SCOPES:
        return "universal"
    if name in _MACHINE_GATED_RUNTIME_SCOPES:
        return "machine-gated"
    return None


def install_callbacks(
    name: str, *, extras: Iterable[str] = (), metadata: dict[str, Any] | None = None,
) -> tuple[list[str] | None, list[str] | None]:
    tool = (metadata or {}).get("tool", {})
    if not isinstance(tool, dict):
        raise ValueError("application tool settings must be a table")
    settings = tool.get("copilot-extensions", {})
    if not isinstance(settings, dict):
        raise ValueError("application settings must be a table")
    if "application" in settings:
        declaration = settings["application"]
        if (
            not isinstance(declaration, dict)
            or set(declaration) - {"callback_timeout_seconds", "remove", "runtime_scope"} != {"setup", "start"}
            or any(
                not isinstance(declaration[key], list)
                or any(not isinstance(argument, str) or "\0" in argument for argument in declaration[key])
                for key in ("setup", "start")
            )
        ):
            raise ValueError("application declaration requires setup and start argument lists")
        if "runtime_scope" in declaration:
            declared_scope = declaration["runtime_scope"]
            if not isinstance(declared_scope, str) or declared_scope not in _VALID_RUNTIME_SCOPES:
                raise ValueError(f"application runtime_scope must be one of {_VALID_RUNTIME_SCOPES}")
        callback_timeouts(declaration)
        if "remove" in declaration:
            removal_callback(declaration["remove"])
        return list(declaration["setup"]), list(declaration["start"])
    if name == "worktree-manager":
        return [], []
    if name in {"agent-mcp", "agent-worktrees"} or (
        name == "fleet-manager" and "gateway-host" in extras
    ):
        return ["__source-setup"], ["__source-start"]
    if name == "agent-codespaces":
        return ["__source-setup"], ["__source-start"]
    if name == "agent-containers":
        return ["__source-setup"], []
    if name in _START_CALLBACKS:
        return [], ["__source-start"]
    if name in _NO_CALLBACKS:
        return [], []
    return None, None


def target_python_request(target_environment: dict[str, str] | None, target_tags: list[str] | None) -> str | None:
    if target_environment is not None and target_environment["sys_platform"] == "win32":
        platforms = {tag.rsplit("-", 1)[-1] for tag in target_tags or []} - {"any"}
        targets = {
            "win_amd64": "x86_64",
            "win_arm64": "aarch64",
            "win32": "x86",
        }
        if len(platforms) != 1 or not platforms <= targets.keys():
            raise ValueError("application profile has no unambiguous Windows Python ABI platform")
        platform = platforms.pop()
        version = target_environment["python_full_version"]
        tag = "cp" + "".join(version.split(".")[:2])
        if (
            target_environment.get("implementation_name", "cpython") != "cpython"
            or re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version) is None
            or f"{tag}-{tag}-{platform}" not in (target_tags or [])
            or any(
                re.fullmatch(r"cp[0-9]+[a-z]+", field)
                for entry in target_tags or [] for field in entry.split("-")[:2]
            )
        ):
            raise ValueError("Windows applications require a standard CPython target interpreter")
        return f"cpython-{version}-windows-{targets[platform]}-none"
    return None


def publication_renderer(source: Path, wheel: Path | None) -> bytes:
    renderer = source.read_bytes()
    if wheel and wheel.is_file():
        with ZipFile(wheel) as archive:
            parts = [p for p in archive.infolist() if p.filename == "zdd/native_passive_launcher.py"]
            if parts:
                if len(parts) != 1 or parts[0].file_size > 65536:
                    raise ValueError("Invalid native launcher wheel member")
                renderer += b"\n" + archive.read(parts[0]) + b"\n_render_native_gate = render\n"
    return renderer


def emit(
    destination: Path, *, distribution: str, version: str, requires_python: str,
    commands: dict[str, str], wheels: dict[str, Path], primary: str | None = None,
    setup: list[str] | None = None, start: list[str] | None = None,
    runtime_source: dict[str, Any] | None = None, target_environment: dict[str, str] | None = None,
    target_tags: list[str] | None = None,
    requirements: list[str] | None = None,
    source_fallbacks: dict[str, Path] | None = None,
    construction: dict[str, Any] | None = None,
    callback_timeout_seconds: dict[str, float] | None = None,
    remove: str | None = None,
    runtime_scope: str | None = None,
) -> Path:
    """Stage relative inputs for uv locking."""
    if not commands:
        raise ValueError(f"{distribution}: a declared application command is required")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", distribution):
        raise ValueError("application distribution has no ordinary name")
    primary = primary or (distribution if distribution in commands else next(iter(commands)))
    if primary not in commands:
        raise ValueError("primary application command is not declared")
    python_request = target_python_request(target_environment, target_tags)
    if remove is not None:
        removal_callback(remove)
    launchers = {}
    for name, entry in commands.items():
        for filename, content in slot_binstubs(
            name, entry, python_request=python_request, removal=remove is not None and name == primary,
        ).items():
            if filename in {"install", "install.cmd", "install.ps1", "install.sh"} and name != primary:
                continue
            if filename in launchers:
                raise ValueError(f"application commands collide: {filename}")
            launchers[filename] = content
    sources: dict[str, _ApplicationSource] = {}
    fallback_inputs = {}
    for name, path in wheels.items():
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
            raise ValueError(f"invalid associated application name: {name}")
        try:
            path.lstat()
        except FileNotFoundError:
            fallback = (source_fallbacks or {}).get(name)
            if fallback is None:
                raise ValueError(f"missing associated application wheel: {name}") from None
            if not fallback.is_dir() or not (fallback / "pyproject.toml").is_file():
                raise ValueError(f"missing application source fallback: {name}")
            fallback_inputs[name] = fallback
            sources[name] = {"path": "source/" + name, "editable": False}
            continue
        if (
            not path.is_file() or path.is_symlink() or path.suffix != ".whl"
            or path.name in {source["path"].rsplit("/", 1)[-1] for source in sources.values()}
        ):
            raise ValueError(f"invalid or missing associated application wheel: {name}")
        sources[name] = {"path": "wheels/" + path.name}
    if distribution not in sources:
        raise ValueError("the application has no associated root wheel")
    tool = "package = false\n"
    # A time-relative cutoff would make a closed profile's lock drift.
    if construction is None:
        tool += 'exclude-newer = "7 days"\n'
    if target_environment is not None:
        platform = target_environment["sys_platform"]
        machine = target_environment["platform_machine"]
        tool += "environments = " + json.dumps([
            f"sys_platform == {platform!r} and platform_machine == {machine!r}",
        ]) + "\n"
    manifest = (
        "[project]\n"
        f"name = {json.dumps('uv-application-' + distribution.lower().replace('_', '-'))}\n"
        f"version = {json.dumps(version)}\n"
        f"requires-python = {json.dumps(requires_python)}\n"
        f"dependencies = {json.dumps(requirements or [distribution + '==' + version])}\n\n"
        "[tool.uv]\n" + tool + "\n[tool.uv.sources]\n"
        + "".join(f"{json.dumps(name)} = {{ path = {json.dumps(row['path'])}"
                  + (", editable = false" if "editable" in row else "") + " }\n"
                  for name, row in sorted(sources.items()))
    )
    root_environment, default_directory = root_binding(primary)
    declaration = {
        "name": primary, "module": commands[primary],
        "commands": list(commands),
        "root_environment": root_environment, "default_directory": default_directory,
        "setup": setup, "start": start,
        "construction": construction,
    }
    if callback_timeout_seconds is not None:
        declaration["callback_timeout_seconds"] = dict(callback_timeout_seconds)
    if remove is not None:
        declaration["remove"] = remove
    if runtime_scope is not None:
        if runtime_scope not in _VALID_RUNTIME_SCOPES:
            raise ValueError(f"application runtime_scope must be one of {_VALID_RUNTIME_SCOPES}")
        declaration["runtime_scope"] = runtime_scope
    callback_timeouts(declaration)
    destination.mkdir(parents=True, exist_ok=False)
    (destination / "wheels").mkdir()
    for name, path in wheels.items():
        if name not in fallback_inputs:
            shutil.copyfile(path, destination / sources[name]["path"])
    if fallback_inputs:
        sys.path.insert(0, str(ROOT / "libs" / "versioned-runtime"))
        from installer_engine import freeze_inputs

        for name, path in fallback_inputs.items():
            freeze_inputs(path, destination / sources[name]["path"])
    (destination / "pyproject.toml").write_text(manifest, encoding="utf-8", newline="\n")
    if target_environment is not None:
        (destination / ".python-version").write_text(
            (python_request or target_environment["python_full_version"]) + "\n", encoding="utf-8",
        )
    (destination / "application.json").write_text(
        json.dumps(declaration, indent=2) + "\n", encoding="utf-8", newline="\n",
    )
    for filename, text in launchers.items():
        path = destination / filename
        path.write_text(text, encoding="utf-8", newline="")
        if path.suffix == ".sh" or not path.suffix:
            path.chmod(0o700)
    canonical = ROOT / "libs" / "installer-engine"
    shutil.copyfile(canonical / "runtime_application_install.py", destination / "install.py")
    renderer = canonical / "runtime_application_binstubs.py"
    zdd = wheels.get("agent-zdd") if {"agent-bridge", "agent-dispatch"} & commands.keys() else None
    (destination / renderer.name).write_bytes(publication_renderer(renderer, destination / "wheels" / zdd.name if zdd else None))
    runtime = destination / "runtime"
    runtime.mkdir()
    for directory in (canonical, ROOT / "libs" / "versioned-runtime"):
        for source in directory.glob("*.py"):
            shutil.copyfile(source, runtime / source.name)
    from daemon_lifecycle_assets import ARCHIVE_NAME, lifecycle_archive

    (runtime / ARCHIVE_NAME).write_bytes(lifecycle_archive(ROOT))
    if runtime_source is not None:
        (destination / "runtime-source.json").write_text(
            json.dumps(runtime_source, sort_keys=True) + "\n", encoding="utf-8", newline="\n",
        )
    return destination
