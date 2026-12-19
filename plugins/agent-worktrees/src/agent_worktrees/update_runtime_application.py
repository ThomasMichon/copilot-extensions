"""Complete prepared application inputs for the existing runtime update owner."""

from __future__ import annotations

import ast
import dataclasses
import importlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path, PurePosixPath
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
_MAX_GLOBAL_COMMAND_BYTES = 65536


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


def _declared_global_filenames(commands: list[str]) -> tuple[str, ...]:
    names: list[str] = []
    for cmd in commands:
        names.extend((cmd, f"{cmd}.sh", f"{cmd}.ps1", f"{cmd}.cmd"))
    return tuple(dict.fromkeys(names))


def activation_helper_payload(
    primary: Path, fallback: Path | None, script_name: str, *, allow_fallback: bool,
) -> Path:
    """Resolve the payload root containing an activation helper, failing closed on linked paths."""
    candidates: list[Path] = [primary]
    if allow_fallback and fallback is not None and fallback != primary:
        candidates.append(fallback)
    for root in candidates:
        scripts = root / "scripts"
        script = scripts / script_name
        for member in (root, scripts, script):
            if _is_indirect(member):
                raise ValueError(f"Activation helper must not be linked: {script}")
        if script.is_file():
            if not script.resolve().is_relative_to(root.resolve()):
                raise ValueError(f"Activation helper escapes payload root: {script}")
            return root
    return primary


def uses_decoupled_applications(sources: Mapping[str, Any] | None) -> bool:
    """Return True when updates consume prepared applications on the new footprint without global plugin installs."""
    from . import reconcile

    if (
        not sources
        or os.environ.get("COPILOT_EXTENSIONS_CONTEXT")
        or getattr(reconcile, "install_footprint", lambda: "legacy")() != "new"
    ):
        return False
    return any(isinstance(getattr(entry, "application", None), PreparedApplication) for entry in sources.values())


def fallback_engine_payload(
    plugin_dir: Path | None, sources: Mapping[str, Any] | None,
) -> Path | None:
    """Return plugin_dir or fall back to the prepared agent-worktrees application payload."""
    if plugin_dir is not None or not sources:
        return plugin_dir
    entry = sources.get("agent-worktrees")
    app = getattr(entry, "application", None)
    return app.payload if isinstance(app, PreparedApplication) else None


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
    application_dir: Path = dataclasses.field(init=False)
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
        application_dir = _member(snapshot, project["application"])
        declaration = _read(application_dir / "application.json")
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
        for scope_source in (declaration, project):
            if "runtime_scope" in scope_source:
                declared_scope = scope_source["runtime_scope"]
                if not isinstance(declared_scope, str) or declared_scope not in ("universal", "machine-gated"):
                    raise ValueError("Prepared application has invalid runtime_scope")
        object.__setattr__(self, "snapshot", snapshot)
        object.__setattr__(self, "payload", payload)
        object.__setattr__(self, "application_dir", application_dir)
        object.__setattr__(self, "identity", json.dumps(construction["identity"], sort_keys=True))
        object.__setattr__(self, "selection", json.dumps(selection, sort_keys=True))
        object.__setattr__(self, "declaration", json.dumps(declaration, sort_keys=True))
        object.__setattr__(self, "association", json.dumps(record, sort_keys=True))

    @property
    def version(self) -> str:
        return str(json.loads(self.selection)["runtime_version"])

    @property
    def runtime_scope(self) -> str | None:
        raw = json.loads(self.declaration).get("runtime_scope")
        if raw is None:
            raw = json.loads(self.association).get("projects", {}).get(self.component, {}).get("runtime_scope")
        return raw if isinstance(raw, str) and raw in ("universal", "machine-gated") else None

    def resolved_runtime_scope(self, fallback_payload: Path | None = None) -> str | None:
        """Resolve installable runtime scope from application.json first, decoupled from plugin.json."""
        from . import reconcile

        if self.runtime_scope is not None:
            return self.runtime_scope
        for candidate in (self.payload, fallback_payload):
            if candidate is None:
                continue
            scope = reconcile.manifest_runtime_scope(candidate)
            if scope in ("universal", "machine-gated"):
                return scope
        return None

    def helper(self, filename: str, *, owner: Path | None = None) -> Path:
        """Resolve an ordinary helper from owner/payload ``scripts/`` or bundled ``runtime/``."""
        candidates: list[tuple[Path, Path]] = []
        if owner is not None:
            candidates.append((owner, owner / "scripts" / filename))
        candidates.append((self.snapshot, self.payload / "scripts" / filename))
        candidates.append((self.snapshot, self.application_dir / "runtime" / filename))
        for root, candidate in candidates:
            current = candidate
            while True:
                if _is_indirect(current):
                    raise ValueError(f"Prepared application helper must not be linked: {candidate}")
                if current == root:
                    break
                parent = current.parent
                if parent == current:
                    raise ValueError(f"Prepared application helper escapes admitted root: {candidate}")
                current = parent
            if candidate.is_file():
                if not candidate.resolve().is_relative_to(root.resolve()):
                    raise ValueError(f"Prepared application helper escapes admitted root: {candidate}")
                return candidate
        raise FileNotFoundError(f"Prepared application helper is missing: {filename}")

    def validate(
        self, owner: Path, root: Path, environment: Mapping[str, str],
        *, profile_owner: Path | None = None,
    ) -> None:
        from .update_runtime_target import application_profile, installed_application_profile

        observed = PreparedApplication(self.snapshot, self.component, self.profile)
        if observed != self:
            raise ValueError("Prepared application inputs changed after selection")
        profile_source = owner
        if (
            not os.path.lexists(owner / "runtime-source-target.json")
            and profile_owner is not None
            and profile_owner != owner
        ):
            fallback_decl = profile_owner / "runtime-source-target.json"
            if _is_indirect(profile_owner) or _is_indirect(fallback_decl):
                raise ValueError(f"Prepared application profile provider must not be linked: {fallback_decl}")
            if fallback_decl.is_file():
                profile_source = profile_owner
        if (
            not os.path.lexists(profile_source / "runtime-source-target.json")
            and self.component == "agent-containers"
            and (root / "current-version").is_file()
            and not _is_indirect(root / "current-version")
            and not _is_indirect(root / "versions")
        ):
            slot_name = (root / "current-version").read_text(encoding="utf-8").strip()
            versions_dir = root / "versions"
            slot = versions_dir / slot_name
            valid_slot = (
                bool(slot_name)
                and "/" not in slot_name
                and "\\" not in slot_name
                and slot_name not in {".", ".."}
                and slot.is_dir()
                and not _is_indirect(slot)
                and slot.resolve().is_relative_to(versions_dir.resolve())
            )
            profile = (
                installed_application_profile(self.component, root, slot, environment)
                if valid_slot
                else application_profile(self.component, profile_source, root, environment)
            )
        else:
            profile = application_profile(self.component, profile_source, root, environment)
        selected = json.loads(self.selection)
        if json.dumps(profile, sort_keys=True) != self.profile or selected["extras"] != (
            profile["extras"] if profile is not None else []
        ):
            raise ValueError("Application profile changed after preparation")
        helper = self.helper("install_source.py")
        provider_roots_helper = helper.parent / "installer_provider_roots.py"
        if _is_indirect(provider_roots_helper):
            raise ValueError(f"Prepared application helper must not be linked: {provider_roots_helper}")
        has_provider_roots = provider_roots_helper.is_file()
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
            and not has_provider_roots
        ):
            expected = {k: v for k, v in expected.items() if k != "provider_roots"}
        if json.dumps(actual, sort_keys=True) != json.dumps(expected, sort_keys=True):
            mismatch = _selection_mismatch_detail(expected, actual)
            suffix = f" ({mismatch})" if mismatch else ""
            raise ValueError(f"Prepared application validator returned a different selection{suffix}")

    def verify_global_commands(
        self, root: Path, environment: Mapping[str, str], *, home: Path | None = None,
    ) -> None:
        """Validate ``~/.local/bin`` ancestry and bounded ordinary targets in the declared scope.

        Per ``visions/installer/README.md#authoritative-runtime-replacement``, explicit
        app-footprint updates replace bounded ordinary launchers within the application's
        declared ``commands`` scope without depending on incumbent launcher provenance,
        while refusing symlinked/reparse parents or non-ordinary/oversized files and
        leaving unrelated commands and user state untouched.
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
        filenames = _declared_global_filenames(commands)
        primary_home = home if home is not None else reconcile._home()
        homes: list[Path] = [primary_home]
        raw_env_home = (
            environment.get("USERPROFILE") or environment.get("HOME")
            if os.name == "nt"
            else environment.get("HOME")
        )
        if raw_env_home:
            env_home = Path(raw_env_home)
            if env_home.is_absolute() and not any(reconcile._same_path(env_home, h) for h in homes):
                homes.append(env_home)
        for candidate_home in homes:
            directory = candidate_home / ".local" / "bin"
            # Always validate ancestry even when ``bin`` does not exist yet so a linked
            # ``~/.local`` parent cannot redirect first-time publication.
            _require_ordinary_dir(directory)
            if not os.path.lexists(directory):
                continue
            for filename in filenames:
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

    def argv(self, root: Path, *, repair: bool) -> tuple[str, ...]:
        uv = shutil.which("uv")
        if uv is None:
            raise ValueError("uv is required for prepared application installation")
        selected = json.loads(self.selection)
        return (
            sys.executable,
            "-I",
            "-B",
            str(self.helper("install_source.py")),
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
                    str(self.helper("versioned_runtime.py", owner=owner)),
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
                timeout=120 if os.name == "nt" else 30,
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
