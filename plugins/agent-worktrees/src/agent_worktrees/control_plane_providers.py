"""Control-plane provider manifest parsing and discovery.

Extracted from ``front_door_cli`` (copilot-extensions' own 1000-line module-
size cap left that module with zero headroom) rather than grown in place.
Owns the ``control-plane-providers.d/<provider>.json`` registration schema:
parsing a single manifest, discovering every manifest on disk, and the
leaked-pytest-tmp_path guard that rejects a manifest a misbehaving test
corrupted (copilot-extensions#5122 -- see
``_LeakedTestTmpPathManifestError`` below for the full incident writeup).
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, replace
from importlib import import_module
from pathlib import Path

from . import config as cfg
from . import output

_CONTROL_PLANE_PROVIDERS_SUBDIR = "control-plane-providers.d"
_CONTROL_PLANE_PROVIDERS_DIR_ENV = "AGENT_WORKTREES_CONTROL_PLANE_PROVIDERS_DIR"

_CONTROL_PLANE_PROVIDER_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_MANAGER = "worktree-manager"
_MANAGER_VERSION_FLOOR = "0.1.0-dev21"
_MANAGER_SLOT_NAME = re.compile(r"[0-9][A-Za-z0-9._+-]*")
_MANAGER_PACKAGE_NAMES = {
    "copilot-extensions-worktree-manager",
    "uv-application-copilot-extensions-worktree-manager",
}


@dataclass(frozen=True)
class _ControlPlaneProviderManifest:
    provider: str
    command: tuple[str, ...]
    minimum_version: tuple[int, int, int, int]
    minimum_version_text: str
    description: str = ""
    provider_root: str = ""
    source_path: str = ""
    resident_picker_command: tuple[str, ...] = ()
    resident_picker_session_root: str = ""
    layout_bound: bool = False
    binding_unavailable: bool = False
    application_bound: bool = False


def _parse_comparable_version(text: str) -> tuple[int, int, int, int] | None:
    match = re.search(r"\b(\d+)\.(\d+)\.(\d+)(?:-dev(\d+))?\b", text)
    if match is None:
        return None
    major, minor, patch = (int(match.group(i)) for i in range(1, 4))
    dev = int(match.group(4)) if match.group(4) is not None else 1_000_000
    return (major, minor, patch, dev)


def _control_plane_providers_dir() -> Path:
    configured = os.environ.get(_CONTROL_PLANE_PROVIDERS_DIR_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    from . import app_footprint

    install = cfg.install_dir()
    try:
        app = app_footprint.current()
    except ValueError:
        app = None
    if app is not None and install == app.root:
        return _machine_control_plane_providers_dir()
    return install / _CONTROL_PLANE_PROVIDERS_SUBDIR


def _machine_control_plane_providers_dir() -> Path:
    """Standalone Manager registration is machine-global, never cell-owned."""
    configured = os.environ.get(_CONTROL_PLANE_PROVIDERS_DIR_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    return home / ".agent-worktrees" / _CONTROL_PLANE_PROVIDERS_SUBDIR  # marketplace-isolation: allow standalone-manager-registration


def _manager_application_root() -> Path | None:
    from . import app_footprint

    try:
        app = app_footprint.current()
    except ValueError:
        return None
    return app.suite / "apps" / _MANAGER if app is not None else None


def _profile_manager_application_selected() -> bool:
    from agent_procutil.footprint import install_footprint

    return _manager_application_root() is not None or install_footprint() == "new"


def _application_layout_selected() -> bool:
    return not os.environ.get("COPILOT_EXTENSIONS_CONTEXT") and _profile_manager_application_selected()


def _cell_manager_uses_layout() -> bool:
    return bool(os.environ.get("COPILOT_EXTENSIONS_CONTEXT")) and _profile_manager_application_selected()


def _manager_root_override(root: Path | None) -> Path | None:
    if root is None or not _application_layout_selected():
        return root
    from .app_footprint import strip_extended_prefix

    def normalized(path: Path) -> Path:
        return Path(os.path.normpath(strip_extended_prefix(path)))

    override = normalized(root)
    for profile in (os.environ.get("USERPROFILE"), os.environ.get("HOME"), str(Path.home())):
        if not profile:
            continue
        home = normalized(Path(profile))
        apps = home / ".copilot-extensions" / "apps"
        if override == home / ".worktree-manager" or override.is_relative_to(apps):
            return None
    return root


def _binstub_ignores_application_pin(root: Path) -> bool:
    from .app_footprint import strip_extended_prefix

    pin = Path(os.path.normpath(strip_extended_prefix(root)))
    for profile in (os.environ.get("USERPROFILE"), os.environ.get("HOME")):
        if profile:
            home = Path(os.path.normpath(strip_extended_prefix(Path(profile))))
            if pin == home / ".worktree-manager" or pin.is_relative_to(home / ".copilot-extensions" / "apps"):
                return True
    return False


def _registered_manager_root() -> Path:
    configured = os.environ.get("WORKTREE_MANAGER_ROOT", "").strip()
    override = _manager_root_override(Path(configured).expanduser() if configured else None)
    return override or _manager_layout_root()


def _manager_layout_root() -> Path:
    """Resolve the installation independently of the discovery card."""
    from agent_procutil.footprint import peer_root

    if os.environ.get("COPILOT_EXTENSIONS_CONTEXT"):
        return Path.home() / ".worktree-manager"  # footprint-path: allow cells use legacy Manager regardless of profile selector
    return _manager_application_root() or peer_root(_MANAGER, respect_env=False)


def _version_slot_path(value: str, selected_root: Path, *, cwd: Path | None = None) -> bool:
    from .app_footprint import strip_extended_prefix

    path = strip_extended_prefix(Path(value))
    if not path.is_absolute():
        if not path.parts:
            return False
        if path.parts[0].casefold() == "versions":
            return True
        if len(path.parts) == 1 and not any(separator in value for separator in ("/", "\\")):
            return False
        path = strip_extended_prefix(cwd) / path if cwd is not None else path.absolute()
    versions = strip_extended_prefix(selected_root) / "versions"
    normalized = Path(os.path.normpath(path))
    if normalized.is_relative_to(Path(os.path.normpath(versions))):
        return True
    try:
        resolved = path.resolve()
        return (
            resolved.is_relative_to(versions.resolve())
            or _has_manager_slot_ancestor(normalized)
            or (resolved != normalized and _has_manager_slot_ancestor(resolved))
        )
    except (OSError, RuntimeError) as error:
        raise ValueError("Manager registration path cannot be resolved") from error


def _has_manager_slot_ancestor(path: Path) -> bool:
    for slot in (path, *path.parents):
        if (
            slot.parent.name.casefold() != "versions"
            or _MANAGER_SLOT_NAME.fullmatch(slot.name) is None or slot.name.endswith(".")
        ):
            continue
        try:
            toml = import_module("tomllib")
        except ModuleNotFoundError:
            toml = import_module("tomli")
        for metadata in (slot / "pyproject.toml", slot / "payload" / "pyproject.toml"):
            if not metadata.is_file():
                continue
            try:
                with metadata.open("rb") as stream:
                    body = stream.read((64 << 10) + 1)
                if len(body) > 64 << 10:
                    continue
                project = toml.loads(body.decode("utf-8")).get("project")
            except (OSError, ValueError, RecursionError):
                continue
            name = project.get("name") if isinstance(project, dict) else None
            if isinstance(name, str) and re.sub(r"[-_.]+", "-", name).lower() in _MANAGER_PACKAGE_NAMES:
                return True
    return False


def _application_binstub_path() -> Path:
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    return home / ".local" / "bin" / (f"{_MANAGER}.cmd" if os.name == "nt" else _MANAGER)


def _is_generated_manager_card(manifest: _ControlPlaneProviderManifest) -> bool:
    root = Path(manifest.provider_root)
    command = (str(_application_binstub_path()),)
    return (
        manifest.provider == _MANAGER and not manifest.layout_bound and root.is_absolute()
        and manifest.minimum_version_text == _MANAGER_VERSION_FLOOR
        and manifest.command == command and manifest.resident_picker_command == (*command, "--resident-picker")
        and Path(manifest.resident_picker_session_root) == root
    )


def _bind_manager_application_card(manifest: _ControlPlaneProviderManifest) -> _ControlPlaneProviderManifest:
    from .app_footprint import strip_extended_prefix

    if len(manifest.command) != 1 or (
        manifest.resident_picker_command
        and manifest.resident_picker_command != (*manifest.command, "--resident-picker")
    ):
        raise ValueError("Manager application must use a versionless command")
    expected = _application_binstub_path()
    supplied = strip_extended_prefix(Path(manifest.command[0]))
    plain_expected = strip_extended_prefix(expected)
    if expected.is_symlink():
        raise ValueError("Manager versionless binstub is indirect")
    if supplied.parts != plain_expected.parts:
        if (
            os.name != "nt" or not supplied.is_absolute()
            or supplied.anchor.casefold() != plain_expected.anchor.casefold()
            or supplied.name.casefold() != plain_expected.name.casefold()
            or not supplied.parent.samefile(plain_expected.parent)
            or not supplied.samefile(plain_expected)
        ):
            raise ValueError("Manager card must name the installed versionless binstub")
    root = _registered_manager_root()
    if not root.is_absolute():
        raise ValueError("Manager application root must be absolute")
    from .manager_launcher_ownership import require_application_binstub

    # The installed launcher ignores inherited footprint pins, including sibling apps.
    launcher_roots = (root,) if _binstub_ignores_application_pin(root) else (root, _manager_layout_root())
    require_application_binstub(expected, launcher_roots)
    command = (str(expected),)
    resident = (*command, "--resident-picker") if manifest.resident_picker_command else ()
    return replace(
        manifest, command=command, resident_picker_command=resident,
        provider_root=str(root), layout_bound=True, application_bound=True,
    )


class _LeakedTestTmpPathManifestError(ValueError):
    """A manifest field resolves into a pytest sandbox, not a real install.

    Raised by ``_parse_control_plane_provider_manifest`` when ``command``/
    ``provider_root`` carries a ``pytest-of-<user>`` path segment -- the
    unmistakable signature of a test run (``self_install()``/
    ``self_update(dry_run=False)`` in the ``worktree-manager`` payload, or
    any similarly-shaped test elsewhere) that failed to isolate
    ``control_plane_providers_dir()`` and wrote its own ``tmp_path`` straight
    through to the real, shared registry (copilot-extensions#5122). Once
    written, the corrupt manifest wedges every project's interactive launch
    on this machine until someone notices and repairs it by hand.

    Caught specifically (not folded into the generic parse-error skip) so
    ``_discover_control_plane_provider_manifests`` can surface a pointed
    diagnostic instead of silently falling through to the "no Worktree
    Manager installed" install-trigger message, which would be actively
    misleading when a real install is sitting right there, just not
    currently selectable because its own registration entry is corrupt.
    """


class _ManagerSlotRegistrationError(ValueError):
    def __init__(self, manifest: _ControlPlaneProviderManifest) -> None:
        super().__init__("Manager registration must not point into a version slot")
        self.manifest = manifest


def _pytest_sandbox_marker(value: str) -> str | None:
    """Return the ``pytest-of-<user>/pytest-<n>`` segment in ``value``, if any."""
    match = re.search(r"pytest-of-[^/\\]+[/\\]pytest-\d+", value.replace("\\", "/"), re.IGNORECASE)
    return match.group(0) if match else None


def _leaked_pytest_tmp_path_segment(source_path: str, *values: str) -> str | None:
    """Return the first ``values`` entry carrying a pytest-sandbox marker that
    ``source_path`` itself does not, if any.

    A manifest that lives *inside* a pytest sandbox is a normal, correctly-
    isolated test fixture (every test in this suite does exactly this via
    ``_CONTROL_PLANE_PROVIDERS_DIR_ENV``, and its own ``command``/
    ``provider_root`` legitimately point back into that same sandbox) -- not
    a bug, so ``source_path`` carrying a marker at all is enough to skip the
    check entirely; comparing the two markers for exact equality would be
    fragile (a value nested one level deeper under the same real tmp_path
    still carries a *different* literal marker than a synthetic one crafted
    inside that value, as this guard's own unit tests show, while being a
    perfectly legitimate test fixture).

    The real-world incident this guards against (copilot-extensions#5122) is
    different: the manifest FILE sits in the real, production registry (no
    pytest-sandbox marker in ``source_path`` at all), but its ``command``/
    ``provider_root`` values carry one anyway --
    i.e. a test failed to isolate ``control_plane_providers_dir()`` and
    overwrote the real file with its own ``tmp_path``. Flagging a marker in
    ``values`` only when ``source_path`` has none catches exactly that,
    without ever tripping on a legitimately-isolated test fixture (whose
    ``source_path`` always carries a marker of its own).
    """
    if _pytest_sandbox_marker(source_path):
        return None
    for value in values:
        if _pytest_sandbox_marker(value):
            return value
    return None


def _parse_control_plane_provider_manifest(
    payload: object, *, source_path: str, launch_validation: bool = True,
    selected_root: Path | None = None,
) -> _ControlPlaneProviderManifest:
    if not isinstance(payload, dict):
        raise ValueError("manifest root must be a JSON object")
    schema_version = payload.get("schema_version")
    if isinstance(schema_version, bool) or schema_version != 1:
        raise ValueError("`schema_version` must be the integer 1")
    provider = payload.get("provider")
    if not isinstance(provider, str) or not _CONTROL_PLANE_PROVIDER_TOKEN_RE.fullmatch(provider):
        raise ValueError("`provider` must be a safe-token string")
    command = payload.get("command")
    if (
        not isinstance(command, list)
        or not command
        or any(not isinstance(part, str) or not part for part in command)
    ):
        raise ValueError("`command` must be a non-empty array of strings")
    minimum_version_text = payload.get("minimum_version")
    if not isinstance(minimum_version_text, str) or not minimum_version_text.strip():
        raise ValueError("`minimum_version` must be a non-empty version string")
    minimum_version = _parse_comparable_version(minimum_version_text.strip())
    if minimum_version is None:
        raise ValueError("`minimum_version` must parse as MAJOR.MINOR.PATCH[-devN]")
    description = payload.get("description", "")
    if not isinstance(description, str):
        raise ValueError("`description` must be a string when present")
    provider_root = payload.get("provider_root", "")
    if not isinstance(provider_root, str):
        raise ValueError("`provider_root` must be a string when present")
    resident = payload.get("resident_picker")
    resident_command: tuple[str, ...] = ()
    session_root = ""
    if resident is not None:
        if (
            not isinstance(resident, dict) or type(resident.get("version")) is not int
            or resident["version"] != 1
            or not isinstance(resident.get("command"), list) or not resident["command"]
            or any(not isinstance(part, str) or not part for part in resident["command"])
        ):
            raise ValueError("`resident_picker` must declare version 1 and an exact command")
        resident_command = tuple(resident["command"])
        session = resident.get("session")
        if session is not None:
            if (
                not isinstance(session, dict) or type(session.get("version")) is not int
                or session["version"] != 1 or not isinstance(session.get("root"), str)
                or "\0" in session["root"] or not Path(session["root"]).is_absolute()
            ):
                raise ValueError("resident session must declare version 1 and an absolute root")
            session_root = session["root"]
    leaked = _leaked_pytest_tmp_path_segment(source_path, *command, *resident_command, provider_root, session_root)
    if leaked:
        raise _LeakedTestTmpPathManifestError(
            f"path {leaked!r} looks like a leaked pytest tmp_path -- a test run "
            f"likely overwrote {source_path} instead of using an isolated "
            "sandbox; delete it and re-run the real install/update to repair."
        )
    if provider == _MANAGER:
        floor = _parse_comparable_version(_MANAGER_VERSION_FLOOR)
        if floor is not None and minimum_version < floor:
            minimum_version = floor
            minimum_version_text = _MANAGER_VERSION_FLOOR
    manifest = _ControlPlaneProviderManifest(
        provider=provider,
        command=tuple(command),
        minimum_version=minimum_version,
        minimum_version_text=minimum_version_text.strip(),
        description=description,
        provider_root=provider_root,
        source_path=source_path,
        resident_picker_command=resident_command,
        resident_picker_session_root=session_root,
    )
    if provider == _MANAGER and launch_validation:
        roots = [selected_root if selected_root is not None else _registered_manager_root()]
        declared_root = Path(provider_root)
        if declared_root.is_absolute():
            roots.append(declared_root)
        fixed = (part.split("=", 1)[1] if part.startswith("--") and "=" in part else part
                 for part in (*command[1:], *resident_command[1:]))
        operands = tuple(part for part in fixed if (
            Path(part).is_absolute() or not part.startswith("-") and ("/" in part or "\\" in part)
        ))
        if any(
            _version_slot_path(path, root)
            or not Path(path).is_absolute() and _version_slot_path(path, root, cwd=root)
            for root in roots
            for path in (command[0], *resident_command[:1], *operands, provider_root, session_root)
        ):
            raise _ManagerSlotRegistrationError(manifest)
    return manifest


def _discover_control_plane_provider_manifests(
    *, directory: Path | None = None,
) -> dict[str, _ControlPlaneProviderManifest]:
    # Local import: avoids a module-load-time cycle with front_door_cli (which
    # imports this module). By call time front_door_cli is always fully
    # loaded, so this only exists to preserve the long-standing test-patching
    # seam (monkeypatching `m._control_plane_providers_dir`).
    from .front_door_cli import _core_helper

    manifests: dict[str, _ControlPlaneProviderManifest] = {}
    root = (directory if directory is not None else
            _core_helper("_control_plane_providers_dir", _control_plane_providers_dir)())
    try:
        entries = sorted(root.glob("*.json"))
    except OSError:
        return manifests
    manager_app = _application_layout_selected()
    cell_legacy = _cell_manager_uses_layout()
    canonical_manager_card = root / "worktree-manager.json"
    for path in entries:
        try:
            canonical = path == canonical_manager_card
            if canonical and (
                path.is_symlink() or getattr(path.lstat(), "st_file_attributes", 0) & 0x400
                or path.resolve() != path.absolute()
            ):
                continue
            if not path.is_file():
                continue
            document = json.loads(path.read_bytes())
            manifest = _parse_control_plane_provider_manifest(
                document, source_path=str(path),
            )
        except _LeakedTestTmpPathManifestError as exc:
            output.warn(f"Ignoring a corrupt control-plane provider manifest at {path}: {exc}")
            continue
        except _ManagerSlotRegistrationError as exc:
            manifest = replace(exc.manifest, binding_unavailable=True, resident_picker_command=())
        except (OSError, ValueError, TypeError, RecursionError):
            continue
        if manager_app and manifest.provider == _MANAGER:
            try:
                if not manifest.binding_unavailable:
                    manifest = _bind_manager_application_card(manifest)
            except (OSError, ValueError, TypeError, RecursionError):
                manifest = replace(manifest, binding_unavailable=True, resident_picker_command=())
            if manifest.binding_unavailable:
                manifest = replace(manifest, layout_bound=True, provider_root=str(_registered_manager_root()))
        generated = (
            not manager_app and canonical and isinstance(document, dict)
            and type(document.get("schema_version")) is int
            and document.get("minimum_version") == _MANAGER_VERSION_FLOOR
            and _is_generated_manager_card(manifest)
        )
        if generated:
            manifest = replace(manifest, layout_bound=True, provider_root=str(_registered_manager_root()))
        if cell_legacy and manifest.provider == _MANAGER and Path(manifest.command[0]) == _application_binstub_path():
            from .manager_launcher_ownership import owns_launcher

            launcher = _application_binstub_path()
            try:
                body = None
                if launcher.is_file() and not launcher.is_symlink() and not (
                    getattr(launcher.lstat(), "st_file_attributes", 0) & 0x400
                ):
                    with launcher.open("rb") as stream:
                        body = stream.read(65537)
            except OSError:
                body = None
            if not owns_launcher(launcher.name, body):
                manifest = replace(manifest, binding_unavailable=True, resident_picker_command=())
        incumbent = manifests.get(manifest.provider)
        if incumbent is None or manifest.provider == _MANAGER and (
            incumbent.binding_unavailable and not manifest.binding_unavailable
            or not manager_app and incumbent.layout_bound and not manifest.layout_bound and not manifest.binding_unavailable
            or manager_app and incumbent.binding_unavailable == manifest.binding_unavailable
            and path == canonical_manager_card
        ):
            manifests[manifest.provider] = manifest
    return manifests
