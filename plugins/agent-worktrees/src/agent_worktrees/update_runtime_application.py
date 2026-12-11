"""Complete prepared application inputs for the existing runtime update owner."""

from __future__ import annotations

import ast
import dataclasses
import hashlib
import importlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import TYPE_CHECKING, Any, cast

from agent_procutil import no_window_kwargs

from .installation_probe import strict_json_object

try:  # tomllib is stdlib on 3.11+; tomli backports it for 3.10.
    _tomllib = importlib.import_module("tomllib")
except ModuleNotFoundError:  # pragma: no cover - exercised only on 3.10
    _tomllib = importlib.import_module("tomli")

if TYPE_CHECKING:
    from .update_runtime_plan import RuntimeUpdateStep

_PROVIDER_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
_PROVIDER_ROOT_RE = re.compile(
    rf"({_PROVIDER_NAME})(?:\[({_PROVIDER_NAME}(?:,{_PROVIDER_NAME})*)\])?"
)


def _normalize_provider_name(value: str) -> str:
    return re.sub(r"[-_.]+", "-", value).lower()


def _normalize_provider_roots(roots: object, *, core: str | None = None) -> list[str]:
    if not isinstance(roots, list) or len(roots) > (256 if core is not None else 32):
        raise ValueError("Prepared application has invalid provider_roots")
    selected: dict[str, str] = {}
    for value in roots:
        if not isinstance(value, str) or len(value) > 1024:
            raise ValueError("Prepared application has invalid provider_roots")
        if core is not None:
            value = re.sub(r"\s+", "", value)
        match = _PROVIDER_ROOT_RE.match(value) if core is not None else _PROVIDER_ROOT_RE.fullmatch(value)
        if not match or (
            core is not None and value[match.end():] and value[match.end()] not in "<>=!~(;@"
        ):
            raise ValueError("Prepared application has invalid provider_roots")
        name = _normalize_provider_name(match[1])
        if core is not None and name == _normalize_provider_name(core):
            continue
        if name in selected:
            raise ValueError("Prepared application has duplicate provider_roots")
        extras = [_normalize_provider_name(extra) for extra in (match[2] or "").split(",") if extra]
        if len(set(extras)) != len(extras):
            raise ValueError("Prepared application has duplicate provider_roots extras")
        selected[name] = name + ("[" + ",".join(sorted(extras)) + "]" if extras else "")
    return sorted(selected.values())


def _provider_roots_from_profile(profile: Mapping[str, Any], *, core: str) -> list[str]:
    declared = profile.get("roots")
    if not isinstance(declared, list) or len(declared) > 256:
        raise ValueError("Prepared application profile has invalid roots")
    roots: list[str] = []
    for value in declared:
        parsed = _normalize_provider_roots([value], core=core)
        if isinstance(value, str) and ";" not in value:
            roots.extend(parsed)
    wheels = profile.get("wheels")
    if not isinstance(wheels, list):
        raise ValueError("Prepared application profile has invalid wheels")
    installed: dict[str, object] = {}
    for row in wheels:
        if not isinstance(row, dict) or not isinstance(row.get("name"), str):
            raise ValueError("Prepared application profile has invalid wheel entry")
        installed[_normalize_provider_name(row["name"])] = row.get("selected_extras", [])
    selected: dict[str, set[str]] = {}
    for root in roots:
        match = _PROVIDER_ROOT_RE.fullmatch(root)
        assert match is not None
        if match[1] not in installed:
            continue
        extras = installed[match[1]]
        if not isinstance(extras, list) or not all(isinstance(extra, str) for extra in extras):
            raise ValueError("Prepared application profile has invalid selected_extras")
        requested = set((match[2] or "").split(",")) - {""}
        if not requested <= {_normalize_provider_name(extra) for extra in extras}:
            continue
        selected.setdefault(match[1], set()).update(requested)
    return [
        name + ("[" + ",".join(sorted(extras)) + "]" if extras else "")
        for name, extras in sorted(selected.items())
    ]


def _core_package_name(payload: Path, component: str) -> str:
    manifest = payload / "pyproject.toml"
    if manifest.is_file() and not manifest.is_symlink():
        parsed = _tomllib.loads(manifest.read_text(encoding="utf-8"))
        project = parsed.get("project") if isinstance(parsed, dict) else None
        raw = project.get("name") if isinstance(project, dict) else None
        if isinstance(raw, str) and raw:
            return _normalize_provider_name(raw)
    return _normalize_provider_name(component)


def _selection_mismatch_detail(expected: Mapping[str, Any], actual: Mapping[str, Any]) -> str:
    parts: list[str] = []
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    differing = sorted(key for key in (set(expected) & set(actual)) if expected[key] != actual[key])
    if missing:
        parts.append("missing=" + ",".join(missing))
    if extra:
        parts.append("extra=" + ",".join(extra))
    if differing:
        parts.append("differing=" + ",".join(differing))
    return "; ".join(parts)


_APP_CMD_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_APP_ENV_RE = re.compile(r"[A-Z][A-Z0-9_]*")
_APP_DIR_RE = re.compile(r"\.[a-z0-9][a-z0-9-]*(?:/[a-z0-9][a-z0-9-]*)*")
_MAX_GLOBAL_COMMAND_BYTES = 256 << 10
GLOBAL_COMMAND_BASELINE_ENV = "COPILOT_EXTENSIONS_GLOBAL_COMMAND_BASELINE"
_TRUSTED_BINSTUBS_CACHE: ModuleType | None = None


def _is_indirect(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return path.is_symlink() or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _require_ordinary_dir(directory: Path) -> None:
    if ".." in directory.parts:
        raise ValueError("Command ownership conflict: global command directory contains parent traversal")
    for member in (directory, *directory.parents):
        if _is_indirect(member):
            raise ValueError(
                f"Command ownership conflict: global command directory is linked: {member}"
            )
    if directory.exists() and not directory.is_dir():
        raise ValueError(
            f"Command ownership conflict: global command path is not a directory: {directory}"
        )


def _same_dir(left: Path, right: Path) -> bool:
    try:
        return left.is_dir() and right.is_dir() and os.path.samefile(left, right)
    except OSError:
        return False


def _load_trusted_binstubs_module() -> ModuleType:
    """Load this installation's own trusted ``runtime_application_binstubs.py``."""
    global _TRUSTED_BINSTUBS_CACHE
    if _TRUSTED_BINSTUBS_CACHE is not None:
        return _TRUSTED_BINSTUBS_CACHE
    from . import app_footprint

    here = Path(__file__).resolve()
    candidates: list[Path] = []
    app = app_footprint.current()
    if app is not None:
        prefix = Path(sys.prefix).resolve()
        if prefix.name == ".venv" and _same_dir(prefix.parent.parent, app.root / "versions"):
            candidates.append(prefix.parent / "runtime_application_binstubs.py")
    # In a source checkout, prefer the canonical repository renderer over any bundled snapshot.
    if len(here.parents) >= 5 and here.parents[2].name == "agent-worktrees" and here.parents[3].name == "plugins":
        candidates.append(here.parents[4] / "libs" / "installer-engine" / "runtime_application_binstubs.py")
    rel = Path("_runtime_admission") / "libs" / "installer-engine" / "runtime_application_binstubs.py"
    candidates.append(here.parent / "_runtime_assets" / "scripts" / rel)
    if len(here.parents) >= 3:
        candidates.append(here.parents[2] / "scripts" / rel)
    for path in candidates:
        if not path.is_file() or _is_indirect(path):
            continue
        spec = importlib.util.spec_from_file_location("_aw_trusted_app_binstubs", path)
        if spec is None or spec.loader is None:
            continue
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _TRUSTED_BINSTUBS_CACHE = module
        return module
    raise ValueError("Trusted application launcher renderer is unavailable")


def _historical_global_binstubs(
    name: str, root_environment: str, default_directory: str, root_text: str, *, bind_root: bool,
) -> dict[str, str]:
    """Exact pre-#15940 app-footprint global binstub templates (post-#15751 and pre-#15751)."""
    shell_root = (
        f'root="${{{root_environment}:-}}"\n'
        f'[ -n "$root" ] || root={shlex.quote(root_text)}\n'
    )
    shell_bind = f"{root_environment}=$root\nexport {root_environment}\n" if bind_root else ""
    shell = (
        "#!/bin/sh\n"
        + shell_root
        + 'version=$(cat "$root/current-version") || exit\n'
        + 'case "$version" in [0-9]*) ;; *) '
        + "echo 'Invalid current application version' >&2; exit 1;; esac\n"
        + 'case "$version" in ""|*[!0-9A-Za-z._+-]*) '
        + "echo 'Invalid current application version' >&2; exit 1;; esac\n"
        + shell_bind
        + f'exec "$root/versions/$version/{name}.sh" "$@"\n'
    )
    ps_quote = "'" + root_text.replace("'", "''") + "'"
    if bind_root:
        ps_body = (
            f"$priorRoot = $env:{root_environment}\n"
            f"$env:{root_environment} = $root\n"
            "try {\n"
            "    if ($MyInvocation.ExpectingInput -and $MyInvocation.Line) {\n"
            f"        (Get-Variable input -ValueOnly) | & (Join-Path $slot '{name}.ps1') @args\n"
            "    } else {\n"
            f"        & (Join-Path $slot '{name}.ps1') @args\n"
            "    }\n"
            "} finally {\n"
            f"    $env:{root_environment} = $priorRoot\n"
            "}\n"
        )
    else:
        ps_body = f"& (Join-Path $slot '{name}.ps1') @args\n"
    ps1 = (
        "$ErrorActionPreference = 'Stop'\n"
        f"$root = if ($env:{root_environment}) {{ $env:{root_environment} }} else {{ {ps_quote} }}\n"
        "$version = [IO.File]::ReadAllText((Join-Path $root 'current-version')).Trim()\n"
        "if ($version -notmatch '^[0-9][0-9A-Za-z._+-]*$') { throw 'Invalid current application version' }\n"
        "$slot = Join-Path (Join-Path $root 'versions') $version\n"
        + ps_body
        + "exit $LASTEXITCODE\n"
    )
    cmd_root = root_text.replace("%", "%%")
    cmd = (
        "@echo off\r\nsetlocal EnableExtensions DisableDelayedExpansion\r\n"
        f'if not defined {root_environment} set "{root_environment}={cmd_root}"\r\n'
        f'set "ROOT=%{root_environment}%"\r\n'
        'set "VERSION="\r\n'
        "for /L %%R in (1,1,4096) do (\r\n"
        '    (set /p "VERSION="<"%ROOT%\\current-version") 2>nul\r\n'
        "    if errorlevel 1 goto selector_final\r\n"
        "    if defined VERSION goto selector_read\r\n"
        ")\r\n"
        ":selector_final\r\n"
        'set /p "VERSION="<"%ROOT%\\current-version"\r\n'
        "if errorlevel 1 exit /b 1\r\n"
        ":selector_read\r\n"
        "setlocal EnableDelayedExpansion\r\n"
        'if "!VERSION!"=="" exit /b 1\r\n'
        'for /f "delims=0123456789" %%I in ("!VERSION:~0,1!") do exit /b 1\r\n'
        'for /f "delims=0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ._+-" '
        '%%I in ("!VERSION!") do exit /b 1\r\n'
        'for /f "delims=" %%I in ("!VERSION!") do (\r\n'
        '    endlocal\r\n    set "VERSION=%%I"\r\n)\r\n'
        f'"%ROOT%\\versions\\%VERSION%\\{name}.cmd" %*\r\n'
    )
    return {name: shell, f"{name}.sh": shell, f"{name}.ps1": ps1, f"{name}.cmd": cmd}


def _root_text_variants(root: Path) -> tuple[str, ...]:
    plain = str(root)
    variants: list[str] = [plain]
    if plain.startswith("\\\\?\\"):
        if plain[:8].casefold() == "\\\\?\\unc\\":
            variants.append("\\\\" + plain[8:])
        elif len(plain) >= 6 and plain[5] == ":":
            variants.append(plain[4:])
    elif os.name == "nt":
        if plain.startswith("\\\\"):
            variants.append("\\\\?\\UNC\\" + plain[2:])
        elif len(plain) >= 3 and plain[1] == ":" and plain[2] in ("\\", "/"):
            variants.append("\\\\?\\" + plain.replace("/", "\\"))
    return tuple(dict.fromkeys(variants))


def _incumbent_binding_specs(root: Path, component: str) -> list[tuple[str, str]]:
    """Return ``(root_environment, default_directory)`` from the currently selected slot, if valid."""
    try:
        current = selected_version(root, component)
        if not current:
            return []
        decl = _read(_member(root, f"versions/{current}/application.json"))
    except (OSError, ValueError):
        return []
    root_env = decl.get("root_environment")
    default_dir = decl.get("default_directory")
    if (
        isinstance(root_env, str) and _APP_ENV_RE.fullmatch(root_env)
        and isinstance(default_dir, str) and _APP_DIR_RE.fullmatch(default_dir)
    ):
        return [(root_env, default_dir)]
    return []


def _allowed_application_global_commands(
    root: Path, component: str, commands: list[str], bindings: list[tuple[str, str]],
) -> dict[str, set[bytes]]:
    renderer = _load_trusted_binstubs_module()
    global_binstubs = cast(Callable[..., dict[str, str]], getattr(renderer, "global_binstubs"))
    allowed: dict[str, set[bytes]] = {}
    root_texts = _root_text_variants(root)

    def _add(rendered: Mapping[str, str]) -> None:
        for filename, text in rendered.items():
            allowed.setdefault(filename, set()).add(
                text.replace("\r\n", "\n").encode("utf-8"),
            )

    for cmd in commands:
        for root_env, default_dir in bindings:
            current = global_binstubs(cmd, root_env, default_dir, root=root)
            _add(current)
            _add(global_binstubs(cmd, root_env, default_dir, root=None))
            # Include pre-E15 Windows \\?\-prefixed baked-root variant of current template.
            plain_text = root_texts[0]
            for extra_text in root_texts[1:]:
                _add({
                    filename: text.replace(
                        plain_text.replace("%", "%%") if filename.endswith(".cmd") else plain_text,
                        extra_text.replace("%", "%%") if filename.endswith(".cmd") else extra_text,
                    )
                    for filename, text in current.items()
                })
            for root_text in root_texts:
                _add(_historical_global_binstubs(
                    cmd, root_env, default_dir, root_text, bind_root=True,
                ))
                _add(_historical_global_binstubs(
                    cmd, root_env, default_dir, root_text, bind_root=False,
                ))
    return allowed


def plan_step(step: RuntimeUpdateStep, *, force: bool) -> RuntimeUpdateStep:
    """Build the canonical application call without replacing the update executor."""
    from . import update_runtime as runtime

    try:
        assert step.source is not None and step.source.application is not None
        assert step.runtime_root is not None
        timeout_fn = cast(
            Callable[[str, Mapping[str, str], Path], int],
            getattr(runtime, "_installer_timeout"),
        )
        return dataclasses.replace(
            step,
            argv=step.source.application.argv(step.runtime_root, repair=force),
            deadline_s=max(
                600, timeout_fn(step.name, step.environment, step.artifact)
            ),
        )
    except (OSError, ValueError) as error:
        return dataclasses.replace(
            step, status=f"application installation inputs invalid: {error}"
        )


def _read(path: Path) -> dict[str, Any]:
    info = path.lstat()
    if (
        path.is_symlink()
        or getattr(info, "st_file_attributes", 0) & 0x400
        or not path.is_file()
        or info.st_size > 4 << 20
    ):
        raise ValueError("Application input must be a bounded ordinary document")
    with path.open("rb") as stream:
        content = stream.read((4 << 20) + 1)
    if len(content) > 4 << 20:
        raise ValueError("Application input exceeds its document bound")
    value = json.loads(content, object_pairs_hook=strict_json_object)
    if not isinstance(value, dict):
        raise ValueError("Application input must be an object")
    return value


def _member(root: Path, value: str) -> Path:
    if not isinstance(value, str):
        raise ValueError("Application input requires a relative member")
    relative = PurePosixPath(value)
    if (
        not relative.parts
        or relative.is_absolute()
        or ".." in relative.parts
        or "\\" in value
        or ":" in value
    ):
        raise ValueError("Application input requires a portable relative member")
    path = root
    for part in relative.parts:
        path /= part
        info = path.lstat()
        if path.is_symlink() or getattr(info, "st_file_attributes", 0) & 0x400:
            raise ValueError("Application input member must not be linked")
    return path


def _selector(root: Path, name: str) -> str:
    path = _member(root, name)
    if not path.is_file() or path.stat().st_size > 4096:
        raise ValueError("Application selector must be a bounded ordinary file")
    return path.read_text(encoding="utf-8-sig").strip()


def selected_version(root: Path, component: str) -> str | None:
    """Observe an application selector, without asserting completion or serving health."""
    try:
        selected = _selector(root, "current-version")
        if selected == "dev" or re.fullmatch(r"dev-(?:[0-9a-f]{32}|[0-9a-f]{64})", selected):
            return None
        if re.fullmatch(r"[0-9][A-Za-z0-9._+-]*", selected) is None:
            raise ValueError("Invalid selected application version")
        path = _member(root, "versions/" + selected + "/application.json")
    except FileNotFoundError:
        return None
    if _read(path).get("name") != component:
        raise ValueError("Selected application belongs to another component")
    return selected


@dataclasses.dataclass(frozen=True)
class PreparedApplication:
    snapshot: Path
    component: str
    profile: str
    payload: Path = dataclasses.field(init=False)
    identity: str = dataclasses.field(init=False)
    selection: str = dataclasses.field(init=False)
    declaration: str = dataclasses.field(init=False)
    association: str = dataclasses.field(init=False)

    def __post_init__(self) -> None:
        if not self.snapshot.is_absolute() or self.snapshot.is_symlink():
            raise ValueError("Prepared application requires an absolute ordinary snapshot")
        snapshot = self.snapshot.resolve(strict=True)
        record = _read(snapshot / "install-source.json")
        projects = record.get("projects")
        composition = record.get("composition")
        kind = record.get("kind")
        if kind == "main":
            valid_composition = composition is None
        else:
            valid_composition = (
                isinstance(composition, dict)
                and set(composition) == {"main_seed", "tree"}
                and composition["main_seed"] == record.get("main_head")
                and all(
                    isinstance(value, str)
                    and re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value) is not None
                    for value in composition.values()
                )
            )
        if (
            record.get("schema") != "copilot-extensions.install-source"
            or type(record.get("version")) is not int
            or record["version"] != 1
            or kind not in ("main", "source")
            or not isinstance(projects, dict)
            or self.component not in projects
            or not isinstance(projects[self.component], dict)
            or not isinstance(self.profile, str)
            or not isinstance(record.get("main_head"), str)
            or re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", record["main_head"]) is None
            or not valid_composition
        ):
            raise ValueError("Prepared application requires a complete source snapshot")
        project = projects[self.component]
        if (
            not {"source", "payload", "profile", "wheel_inputs", "artifact", "application"}
            <= project.keys()
        ):
            raise ValueError(
                "Prepared application requires complete wheel/profile/application inputs"
            )
        payload = _member(snapshot, project["payload"])
        declaration = _read(_member(snapshot, project["application"]) / "application.json")
        construction = declaration.get("construction")
        if (
            not isinstance(construction, dict)
            or not {"identity", "runtime_version", "payload_hash", "extras", "local_packages"}
            <= construction.keys()
            or not isinstance(project["source"], dict)
            or construction["identity"]
            != {
                "runtime_source": project["source"],
                "runtime_version": project["source"].get("runtime_version"),
            }
            or project["source"].get("plugin") != self.component
            or project["source"].get("source_commit") != record.get("source_commit")
            or project["source"].get("source_tree") != record.get("source_tree")
            or declaration.get("name") != self.component
            or not isinstance(declaration.get("module"), str)
            or re.fullmatch(
                r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*(?::\w+(?:\.\w+)*)?", declaration["module"]
            )
            is None
            or any(
                not isinstance(construction.get(key), str)
                or re.fullmatch(pattern, construction[key]) is None
                for key, pattern in (
                    ("runtime_version", r"[0-9][A-Za-z0-9._+-]*"),
                    ("payload_hash", r"[0-9a-f]{64}"),
                )
            )
        ):
            raise ValueError("Prepared application differs from its source selection")
        for key in ("extras", "local_packages"):
            values = construction[key]
            if (
                not isinstance(values, list)
                or len(values) > 256
                or any(
                    not isinstance(value, str)
                    or re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", value) is None
                    for value in values
                )
                or len(set(values)) != len(values)
            ):
                raise ValueError("Prepared application has invalid construction names")
        selection: dict[str, Any] = {
            key: construction[key]
            for key in (
                "identity",
                "runtime_version",
                "payload_hash",
                "extras",
                "local_packages",
            )
        }
        selection["source_descriptor"] = record.get("source_descriptor")
        if "provider_roots" in construction:
            normalized = _normalize_provider_roots(construction["provider_roots"])
            if normalized != construction["provider_roots"]:
                raise ValueError("Prepared application has non-canonical provider_roots")
            selection["provider_roots"] = normalized
        elif "wheel_inputs" in construction:
            wheel_inputs = construction["wheel_inputs"]
            binding = wheel_inputs.get("binding") if isinstance(wheel_inputs, dict) else None
            if not isinstance(binding, dict):
                raise ValueError("Prepared application wheel_inputs is missing profile binding")
            selection["provider_roots"] = _provider_roots_from_profile(
                binding, core=_core_package_name(payload, self.component),
            )
        else:
            profile_member = project.get("profile")
            if isinstance(profile_member, str):
                try:
                    profile_path = _member(snapshot, profile_member)
                except FileNotFoundError:
                    profile_path = None
                if profile_path is not None and profile_path.is_file():
                    selection["provider_roots"] = _provider_roots_from_profile(
                        _read(profile_path), core=_core_package_name(payload, self.component),
                    )
        object.__setattr__(self, "snapshot", snapshot)
        object.__setattr__(self, "payload", payload)
        object.__setattr__(self, "identity", json.dumps(construction["identity"], sort_keys=True))
        object.__setattr__(self, "selection", json.dumps(selection, sort_keys=True))
        object.__setattr__(self, "declaration", json.dumps(declaration, sort_keys=True))
        object.__setattr__(self, "association", json.dumps(record, sort_keys=True))

    @property
    def version(self) -> str:
        return str(json.loads(self.selection)["runtime_version"])

    def validate(self, owner: Path, root: Path, environment: Mapping[str, str]) -> None:
        from .update_runtime_target import application_profile

        observed = PreparedApplication(self.snapshot, self.component, self.profile)
        if observed != self:
            raise ValueError("Prepared application inputs changed after selection")
        profile = application_profile(self.component, owner, root, environment)
        selected = json.loads(self.selection)
        if json.dumps(profile, sort_keys=True) != self.profile or selected["extras"] != (
            profile["extras"] if profile is not None else []
        ):
            raise ValueError("Application profile changed after preparation")
        helper = self.payload / "scripts" / "install_source.py"
        supported = False
        for node in ast.parse(helper.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.Assign) and any(
                isinstance(target, ast.Name) and target.id == "APPLICATION_INSTALL_CONTRACT"
                for target in node.targets
            ):
                capability = ast.literal_eval(node.value)
                supported = (
                    isinstance(capability, dict)
                    and set(capability) == {"schema", "version"}
                    and capability["schema"] == "copilot-extensions.prepared-application-install"
                    and type(capability["version"]) is int
                    and capability["version"] == 1
                )
        if not supported:
            raise ValueError("Selected source lacks canonical application installation support")
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(helper),
                "--install-source",
                str(self.snapshot),
                "--component",
                self.component,
                "--payload",
                str(self.payload),
                "--native-inputs",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=600,
            env=dict(environment),
            check=False,
            **no_window_kwargs(),
        )
        if result.returncode:
            detail = result.stderr.strip() or result.returncode
            raise ValueError(f"Prepared application validation failed: {detail}")
        if len(result.stdout.encode("utf-8")) > 4 << 20:
            raise ValueError("Prepared application validator returned a different selection (over-budget)")
        actual = json.loads(result.stdout, object_pairs_hook=strict_json_object)
        if not isinstance(actual, dict):
            raise ValueError("Prepared application validator returned a different selection (non-object)")
        expected = json.loads(self.selection)
        if (
            "provider_roots" in expected
            and "provider_roots" not in actual
            and expected["provider_roots"] == []
            and not (self.payload / "scripts" / "installer_provider_roots.py").is_file()
        ):
            expected = {k: v for k, v in expected.items() if k != "provider_roots"}
        if json.dumps(actual, sort_keys=True) != json.dumps(expected, sort_keys=True):
            mismatch = _selection_mismatch_detail(expected, actual)
            suffix = f" ({mismatch})" if mismatch else ""
            raise ValueError(f"Prepared application validator returned a different selection{suffix}")

    def verify_global_commands(
        self, root: Path, environment: Mapping[str, str], *, home: Path | None = None,
    ) -> dict[str, str | None]:
        """Fail closed if any existing ``~/.local/bin/<cmd>*`` is not an authentic app front door.

        Returns the verified per-filename SHA-256 baseline (``None`` when absent) for the
        child installer's target ``~/.local/bin`` so publication can re-verify under its
        target leases without a TOCTOU window.
        """
        from . import reconcile

        declaration = json.loads(self.declaration)
        commands = declaration.get("commands")
        root_env = declaration.get("root_environment")
        default_dir = declaration.get("default_directory")
        if (
            not isinstance(commands, list) or not commands or len(commands) > 64
            or any(not isinstance(cmd, str) or not _APP_CMD_RE.fullmatch(cmd) for cmd in commands)
            or not isinstance(root_env, str) or not _APP_ENV_RE.fullmatch(root_env)
            or not isinstance(default_dir, str) or not _APP_DIR_RE.fullmatch(default_dir)
        ):
            raise ValueError("Prepared application declaration lacks valid global command metadata")
        bindings = list(dict.fromkeys([
            (root_env, default_dir),
            *_incumbent_binding_specs(root, self.component),
        ]))
        allowed = _allowed_application_global_commands(root, self.component, commands, bindings)
        primary_home = home if home is not None else reconcile._home()
        homes: list[Path] = [primary_home]
        raw_env_home = (
            environment.get("USERPROFILE") or environment.get("HOME")
            if os.name == "nt"
            else environment.get("HOME")
        )
        child_home = primary_home
        if raw_env_home:
            env_home = Path(raw_env_home)
            if env_home.is_absolute():
                child_home = env_home
                if not any(reconcile._same_path(env_home, h) for h in homes):
                    homes.append(env_home)
        child_baseline: dict[str, str | None] = {filename: None for filename in allowed}
        for candidate_home in homes:
            directory = candidate_home / ".local" / "bin"
            # Always validate ancestry even when ``bin`` does not exist yet so a linked
            # ``~/.local`` parent cannot redirect first-time publication.
            _require_ordinary_dir(directory)
            is_child_target = reconcile._same_path(candidate_home, child_home)
            if not os.path.lexists(directory):
                continue
            unrecognized: list[str] = []
            for filename, expected_forms in allowed.items():
                path = directory / filename
                if not os.path.lexists(path):
                    continue
                if _is_indirect(path):
                    raise ValueError(
                        f"Command ownership conflict: global command is linked: {path}"
                    )
                info = path.lstat()
                if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_GLOBAL_COMMAND_BYTES:
                    raise ValueError(
                        f"Command ownership conflict: global command is not a bounded regular file: {path}"
                    )
                raw = path.read_bytes()
                if raw.replace(b"\r\n", b"\n") not in expected_forms:
                    unrecognized.append(filename)
                elif is_child_target:
                    child_baseline[filename] = hashlib.sha256(raw).hexdigest()
            if unrecognized:
                names = ", ".join(sorted(unrecognized))
                raise ValueError(
                    "Command ownership conflict: Unrecognized global commands cannot be "
                    f"replaced without incumbent ownership ({names})."
                )
        return child_baseline

    def argv(self, root: Path, *, repair: bool) -> tuple[str, ...]:
        uv = shutil.which("uv")
        if uv is None:
            raise ValueError("uv is required for prepared application installation")
        selected = json.loads(self.selection)
        return (
            sys.executable,
            "-I",
            "-B",
            str(self.payload / "scripts" / "install_source.py"),
            "--install-source",
            str(self.snapshot),
            "--component",
            self.component,
            "--payload",
            str(self.payload),
            "--install-application",
            "--root",
            str(root),
            "--uv",
            os.path.abspath(uv),
            "--base-python",
            sys.executable,
            "--health-module",
            json.loads(self.declaration)["module"].partition(":")[0],
            "--expected-runtime-version",
            self.version,
            "--expected-payload-hash",
            selected["payload_hash"],
            *(("--repair",) if repair else ()),
        )

    def deployed_version(self, root: Path, owner: Path) -> str | None:
        try:
            selected = _selector(root, "current-version")
            if (
                re.fullmatch(re.escape(self.version) + r"(?:\.repair\.[0-9a-f]{32})?", selected)
                is None
            ):
                return None
            slot = root / "versions" / selected
            if slot.is_symlink():
                raise ValueError("Application slot must not be linked")
            interpreter = _member(
                slot,
                ".venv/" + ("Scripts/python.exe" if os.name == "nt" else "bin/python"),
            )
            if not interpreter.is_file():
                return None
            for name in ("current-version", "last-known-good"):
                if _selector(root, name) != selected:
                    return None
            if (
                _read(slot / "install-success.json") != {"state": "installed", "version": selected}
                or json.dumps(_read(slot / "application.json"), sort_keys=True) != self.declaration
                or json.dumps(_read(slot / "runtime-source.json"), sort_keys=True)
                != json.dumps(json.loads(self.identity)["runtime_source"], sort_keys=True)
            ):
                return None
        except (FileNotFoundError, UnicodeError, ValueError):
            return None
        try:
            result = subprocess.run(
                [
                    sys.executable,
                    "-I",
                    "-B",
                    str(owner / "scripts" / "versioned_runtime.py"),
                    "--root",
                    str(root),
                    "--json",
                    "is-complete",
                    selected,
                    "--expect-hash",
                    json.loads(self.selection)["payload_hash"],
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
                **no_window_kwargs(),
            )
        except subprocess.SubprocessError as error:
            raise ValueError(f"Application completion probe failed: {error}") from error
        if result.returncode not in (0, 1):
            detail = result.stderr.strip() or result.returncode
            raise ValueError(f"Application completion probe failed: {detail}")
        complete = json.loads(result.stdout, object_pairs_hook=strict_json_object)
        if (
            not isinstance(complete, dict)
            or complete.get("version") != selected
            or type(complete.get("complete")) is not bool
            or result.returncode != (0 if complete["complete"] else 1)
        ):
            raise ValueError("Application completion probe returned an invalid result")
        return self.version if complete["complete"] else None
