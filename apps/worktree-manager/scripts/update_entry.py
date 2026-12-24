"""Fresh-installer ownership admission and dual-layout source lookup; never import the installed application."""
from __future__ import annotations

import hashlib
import json
import os
import re
import runpy
import stat
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, NamedTuple

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

_DOMAIN_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_SERVICE_DOMAIN_ALIASES: dict[str, str] = {
    "pr": "pull-requests",
}
_NON_AGENT_DOMAINS: frozenset[str] = frozenset({
    "budget-guidance",
    "context-handoff",
    "customizing-copilot",
    "efforts",
    "harness-knowledge",
    "visions",
    "wsl-setup",
})

# Built-in fallback hashes mirroring manager_launcher_ownership.py so
# standalone installed payloads without a sibling checkout still validate
# historical Manager launchers fail-closed.
_FALLBACK_OWNED_STUBS: dict[str, frozenset[str]] = {
    "worktree-manager.cmd": frozenset({
        "62ae2e9623bc954609d976e16ecd32676cf50ece2d3f6f3f9f024e6d97e46620",
        "d3b51a19396ab637da6bc48ddf6f8a050d011e8de4787b85b8394c9a5b3319da",
        "e5166fbe6d9bb2ffb2e18b6adb5b9fd28b6aada9be772da784508ef789b72efd",
        "fa96da97ca82f2f3ac72fc33bed22b04467ec1eee018e289bcc70d691766d858",
        "db1f2e5c3e7df70d8eee1659fd08d465485d4ad49d0bc7fb9900ff8667dd8022",
        "84c13cdc024a25402bbe1428ff13410da1ffb9b9f9c21245846bc8b02c46e443",
        "4b75cb5b0bada24cbcf1a65ba9c6bde2ae2dfaddaf37e367c5a6e564eca42ce3",
    }),
    "worktree-manager.ps1": frozenset({
        "5b62b9bb3cda33f3593d3d7b5b39767c457ed71495b27b68d2610df7f64dba8c",
        "178c23ea5f11a521702b23a6055b182b3f45323697189a46c504a9e1de19351a",
        "3ca986ce56b2a4bd8ffe1a1cd20dad83ba69c8a77eb5162f66b2cf745104eeff",
        "29c2bae43865a9307665f83fb2ed3c7e24c6d661b906dc47f44950d8900febbc",
        "55d2077997a9d1528b5c1e9aba3a4eb04327366ba2460e9244254f42b42ba2db",
        "fe7809ba94fa714b866ce6f6e33d136b4b3e877db909778c41181cdd4ad0b030",
        "56e68cfacd94738a19081a5ca0e843524c7be939aa28bedc77a8e79efbf527ae",
        "aa592e68512b709c894e02be04710cacf91cd90942e40af0cfd74e031981fd71",
    }),
    "worktree-manager": frozenset({
        "0d441295c7d436c25c3aaabe1ff47faaf15af161839787716b99d915fc635727",
        "6fcbee70bde487cf763063d6a2533721b4a10cabe6a19fe2a2c82108057d0ecc",
        "1d378d9461dcb0c892d1b64f443c8a38dee4ff666ca484db62697bb3424b2c65",
        "37836dbddadb559b209ec2ab08ba0f9fd062503f6794441c17c2cb9f44390ca2",
        "c23fd51c53fd009783ff161163a76f7fef4674e3822278a7ff228529e508d5b2",
        "da4d602f53b5c55c242e567c037d0a1e47cf8b7cc6bc34483234242008f5657d",
    }),
}
_OWNED_APPLICATION_RENDERERS = frozenset({
    "1255fbcf99f35a95313e3508e5c6089ee1ea2da15b02bfe242edd76008894ea4",
    "11b843f66e768c0676cdef78bcb80ce62450432d9368c3296b9e39b9884d2c16",
    "0d57acb0d065fe81248ebad08b2a6e1bdd34cf4e7514c72de4143cea6190eaa9",
    "0e6b5af44b2fde1b3c1528d385430a878a33901abd3297a044863b5e04066079",
})


class DualLayoutSource(NamedTuple):
    """Resolved runtime package source under dual layout (new ``apps/`` or legacy ``plugins/``)."""

    domain: str
    layout: str
    path: Path
    pyproject: Path
    install_script: Path | None


def _is_link_or_reparse_point(path: Path) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return (
        os.path.islink(path)
        or stat.S_ISLNK(info.st_mode)
        or bool(getattr(info, "st_file_attributes", 0) & 0x400)
    )


def _ordinary(path: Path) -> None:
    if _is_link_or_reparse_point(path) or path.resolve() != path.absolute():
        raise RuntimeError(f"Update ownership path is indirect: {path}")


def _ordinary_within(path: Path, root: Path) -> None:
    """Verify ``path`` and every existing ancestor up to ``root`` is ordinary and contained."""
    root_resolved = root.resolve()
    _ordinary(root)
    if ".." in path.parts:
        raise RuntimeError(f"Update ownership path contains parent traversal: {path}")
    current = path
    while True:
        if _is_link_or_reparse_point(current):
            raise RuntimeError(f"Update ownership path is indirect: {current}")
        if current == root or current.parent == current:
            break
        current = current.parent
    resolved = path.resolve()
    if resolved != root_resolved and root_resolved not in resolved.parents:
        raise RuntimeError(f"Update ownership path escapes source root: {path}")


def normalize_domain_id(identifier: str) -> str:
    """Validate and normalize a domain/plugin/service name to its canonical domain ID."""
    if not isinstance(identifier, str) or not _DOMAIN_RE.fullmatch(identifier):
        raise ValueError(f"Invalid domain identifier: {identifier!r}")
    bare = identifier.removeprefix("agent-")
    return _SERVICE_DOMAIN_ALIASES.get(bare, bare)


def legacy_plugin_name(identifier: str) -> str:
    """Map a domain or plugin name to its legacy ``plugins/<name>`` directory name."""
    domain = normalize_domain_id(identifier)
    if identifier.startswith("agent-"):
        return f"agent-{domain}"
    if domain in _NON_AGENT_DOMAINS:
        return domain
    return f"agent-{domain}"


def _find_entrypoint(directory: Path, *, platform_name: str | None = None) -> Path | None:
    is_windows = (os.name == "nt") if platform_name is None else (platform_name in {"nt", "win32"})
    ext = "ps1" if is_windows else "sh"
    for rel in (Path("bin") / f"setup.{ext}", Path("scripts") / f"install.{ext}", Path(f"bootstrap.{ext}")):
        candidate = directory / rel
        if not candidate.is_symlink() and candidate.is_file():
            return candidate
    return None


def resolve_domain_source(
    source_root: Path,
    identifier: str,
    *,
    include_services: bool = False,
    prefer_layout: str | None = None,
    platform_name: str | None = None,
) -> DualLayoutSource | None:
    """Resolve a domain's runtime source under ``source_root`` (``apps/<domain>`` preferred).

    Supports both new ``apps/<domain>/`` and legacy ``plugins/<name>/`` layouts
    (and optionally ``services/<domain>/``) without requiring any sibling repo
    checkout outside ``source_root``.
    """
    if prefer_layout not in (None, "app", "plugin"):
        raise ValueError(f"Unsupported prefer_layout: {prefer_layout!r}")
    domain = normalize_domain_id(identifier)
    legacy = legacy_plugin_name(identifier)
    _ordinary(source_root)

    app_candidates: list[tuple[str, Path]] = [("app", source_root / "apps" / domain)]
    if identifier != domain:
        app_candidates.append(("app", source_root / "apps" / identifier))

    plugin_candidates: list[tuple[str, Path]] = [("plugin", source_root / "plugins" / legacy)]
    if identifier != legacy:
        plugin_candidates.append(("plugin", source_root / "plugins" / identifier))

    service_candidates: list[tuple[str, Path]] = []
    if include_services:
        service_candidates.append(("service", source_root / "services" / domain))
        for alias, target in _SERVICE_DOMAIN_ALIASES.items():
            if target == domain:
                service_candidates.append(("service", source_root / "services" / alias))

    ordered = (
        [*plugin_candidates, *app_candidates, *service_candidates]
        if prefer_layout == "plugin"
        else [*app_candidates, *plugin_candidates, *service_candidates]
    )
    seen: set[Path] = set()
    for layout, candidate in ordered:
        if candidate in seen:
            continue
        seen.add(candidate)
        if not candidate.exists() and not candidate.is_symlink():
            continue
        _ordinary_within(candidate, source_root)
        if not candidate.is_dir():
            continue
        manifest = candidate / "pyproject.toml"
        if not manifest.exists() and not manifest.is_symlink():
            continue
        _ordinary_within(manifest, source_root)
        if manifest.is_file():
            return DualLayoutSource(
                domain=domain,
                layout=layout,
                path=candidate,
                pyproject=manifest,
                install_script=_find_entrypoint(candidate, platform_name=platform_name),
            )
    return None


def resolve_install_entrypoint(
    source_root: Path,
    identifier: str,
    *,
    platform_name: str | None = None,
) -> Path | None:
    """Resolve the explicit setup/update entrypoint for ``identifier`` under dual layout."""
    domain = normalize_domain_id(identifier)
    legacy = legacy_plugin_name(identifier)
    _ordinary(source_root)
    is_windows = (os.name == "nt") if platform_name is None else (platform_name in {"nt", "win32"})
    ext = "ps1" if is_windows else "sh"

    candidates = [
        source_root / "apps" / domain / "bin" / f"setup.{ext}",
        source_root / "apps" / domain / "scripts" / f"install.{ext}",
        source_root / "install" / domain / f"bootstrap.{ext}",
        source_root / "plugins" / legacy / "scripts" / f"install.{ext}",
        source_root / "services" / domain / f"bootstrap.{ext}",
    ]
    for alias, target in _SERVICE_DOMAIN_ALIASES.items():
        if target == domain:
            candidates.append(source_root / "services" / alias / f"bootstrap.{ext}")
            candidates.append(source_root / "install" / alias / f"bootstrap.{ext}")
    candidates.extend([
        source_root / "bin" / f"setup.{ext}",
        source_root / "scripts" / f"install.{ext}",
        source_root / f"bootstrap.{ext}",
    ])
    for candidate in candidates:
        if not candidate.exists() and not _is_link_or_reparse_point(candidate):
            continue
        _ordinary_within(candidate, source_root)
        if candidate.is_file():
            return candidate
    return None


def owns_launcher(name: str, body: bytes | None) -> bool:
    """Verify published Manager launchers solely from the digest-covered built-in hash table.

    Never executes any sibling helper file outside the digest-verified Manager payload.
    """
    if body is None:
        return False
    tag = rb"rem manager-installation: [0-9a-f]{64}\r\n" if name.endswith(".cmd") else (
        rb"# manager-installation: [0-9a-f]{64}\n"
    )
    stock = re.sub(rb"(?<=\n)" + tag + rb"\Z", b"", body)
    return hashlib.sha256(stock).hexdigest() in _FALLBACK_OWNED_STUBS.get(name, frozenset())


def _publication_api(engine: Path) -> tuple[dict[str, Any], ModuleType]:
    api = runpy.run_path(str(engine / "scripts/command_binding.py"))
    primitive = api["_load_primitive"](engine)
    return api, primitive


def _render_application_launchers(root: Path, body: bytes, commands: tuple[str, ...]) -> dict[str, bytes]:
    code: dict[str, Any] = {"__name__": "_manager_application_launcher_renderer"}
    exec(compile(body, "<verified Manager launcher renderer>", "exec"), code)
    return {
        name: text.encode("utf-8")
        for command in commands
        for name, text in code["global_binstubs"](
            command, "WORKTREE_MANAGER_ROOT", ".worktree-manager", root=root,
        ).items()
    }


def _historical_application_renderer(root: Path, slot: Path) -> bytes | None:
    declaration = slot / "application.json"
    try:
        _ordinary_within(declaration, root)
        if not stat.S_ISREG(declaration.lstat().st_mode):
            return None
        record = json.loads(declaration.read_bytes())
    except (OSError, ValueError, RuntimeError):
        return None
    if (
        not isinstance(record, dict) or record.get("name") != "worktree-manager"
        or record.get("module") != "worktree_manager.__main__:console_entry"
    ):
        return None
    historical = slot / "runtime_application_binstubs.py"
    try:
        _ordinary_within(historical, root)
        if not stat.S_ISREG(historical.lstat().st_mode):
            raise OSError("historical Manager renderer is not a regular file")
        with historical.open("rb") as stream:
            body = stream.read((128 << 10) + 1)
    except (OSError, RuntimeError):
        return None
    return body if len(body) <= 128 << 10 and hashlib.sha256(body).hexdigest() in _OWNED_APPLICATION_RENDERERS else None


def _application_launcher_bytes(
    root: Path, application_slot: Path | None, commands: tuple[str, ...] = ("worktree-manager",),
) -> dict[str, set[bytes]]:
    candidates: list[bytes] = []
    owner = Path(__file__).resolve().parent
    trusted = owner / "runtime-input-provider" / "libs" / "installer-engine" / "runtime_application_binstubs.py"
    _ordinary_within(trusted, owner)
    if trusted.is_file():
        candidates.append(trusted.read_bytes())
    if application_slot is not None:
        historical = _historical_application_renderer(root, application_slot)
        if historical is not None:
            candidates.append(historical)
    result: dict[str, set[bytes]] = {}
    for body in candidates:
        for name, rendered in _render_application_launchers(root, body, commands).items():
            result.setdefault(name, set()).add(rendered)
    return result


def _read_provider_card(path: Path, *, canonical: bool) -> Any:
    try:
        _ordinary(path)
        if not stat.S_ISREG(path.lstat().st_mode):
            raise RuntimeError(f"Control-plane registration is not a regular file: {path}")
        return json.loads(path.read_bytes())
    except (OSError, ValueError, RuntimeError):
        if not canonical:
            raise
        return None


def _manager_card_binds(document: Any, root: Path, command: list[str]) -> bool:
    return (
        isinstance(document, dict) and document.get("provider") == "worktree-manager"
        and type(document.get("schema_version")) is int and document["schema_version"] == 1
        and isinstance(document.get("provider_root"), str) and Path(document["provider_root"]) == root
        and document.get("command") == command
    )


def _generated_manager_card_binds(document: Any, root: Path, command: list[str]) -> bool:
    if not _manager_card_binds(document, root, command) or document.get("minimum_version") != "0.1.0-dev21":
        return False
    resident = document.get("resident_picker")
    session = resident.get("session") if isinstance(resident, dict) else None
    return (
        isinstance(resident, dict) and type(resident.get("version")) is int and resident["version"] == 1
        and resident.get("command") == [*command, "--resident-picker"]
        and isinstance(session, dict) and type(session.get("version")) is int and session["version"] == 1
        and isinstance(session.get("root"), str) and Path(session["root"]) == root
    )


def _prepared_commands(application: Path | None) -> tuple[str, ...]:
    if application is None:
        return ("worktree-manager",)
    declaration = application / "application.json"
    _ordinary_within(declaration, application)
    data = json.loads(declaration.read_bytes())
    names = data.get("commands") if isinstance(data, dict) and data.get("name") == "worktree-manager" else None
    if (
        not isinstance(names, list) or "worktree-manager" not in names
        or any(not isinstance(name, str) or name not in ("worktree-manager", "worktree-manager-install") for name in names)
        or len(set(names)) != len(names)
    ):
        raise RuntimeError("Prepared Manager application names unsupported shared commands")
    return tuple(names)


def manager_slot_package(slot: Path) -> str:
    _ordinary(slot)
    payload = slot / "payload" if (slot / "payload").is_dir() else slot
    metadata = payload / "pyproject.toml"
    _ordinary(metadata)
    try:
        if not stat.S_ISREG(metadata.lstat().st_mode):
            raise RuntimeError(f"Manager package declaration is not a regular file: {metadata}")
        project = tomllib.loads(metadata.read_text(encoding="utf-8")).get("project", {})
    except FileNotFoundError:
        return ""
    name = project.get("name", "")
    return re.sub(r"[-_.]+", "-", name).lower() if isinstance(name, str) else ""


def manager_slot_is_application(slot: Path, package: str) -> bool:
    from worktree_manager.runtime_identity import is_application_slot

    return (
        is_application_slot(slot) or os.path.lexists(slot / "application.json")
        or package == "uv-application-copilot-extensions-worktree-manager"
    )


def _named_provider(document: Any) -> str | None:
    provider = document.get("provider") if isinstance(document, dict) else None
    return provider if isinstance(provider, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", provider) else None


def selected_manager_provider() -> str:
    selected = os.environ.get("AGENT_WORKTREES_CONTROL_PLANE_PROVIDER", "").strip()
    if selected and selected != "worktree-manager":
        raise RuntimeError("Update bootstrap cannot replace a selected alternate provider")
    return selected


def _manager_installation(root: Path, *, require_package: bool = True) -> tuple[Path | None, Path | None, bool, bool]:
    _ordinary(root)
    marker = root / "current-version"
    _ordinary(marker)
    slot, named_slot = _manager_incumbent_slots(root, marker)
    package_bound = False
    application = False
    if slot is not None:
        _ordinary(slot)
        if slot.exists():
            package = manager_slot_package(slot)
            application = manager_slot_is_application(slot, package)
            if (package or require_package) and package != (
                "uv-application-copilot-extensions-worktree-manager"
                if application else "copilot-extensions-worktree-manager"
            ):
                raise RuntimeError("Manager slot belongs to another package")
            package_bound = bool(package)
    return slot, named_slot, application, package_bound


def _manager_registration(root: Path, application: bool) -> tuple[Path, str, bool, bool]:
    selected = selected_manager_provider()
    home = Path(os.environ.get("USERPROFILE") or Path.home())
    local_bin = home / ".local" / "bin"
    _ordinary(local_bin)
    registry = Path(os.environ.get(
        "AGENT_WORKTREES_CONTROL_PLANE_PROVIDERS_DIR",
        str(home / ".agent-worktrees/control-plane-providers.d"),
    ))
    _ordinary(registry)
    registrations = sorted(registry.glob("*.json"))
    canonical_manager_card = registry / "worktree-manager.json"
    registered_cards = {path: _read_provider_card(path, canonical=path == canonical_manager_card)
                        for path in registrations}
    primary = "worktree-manager.cmd" if os.name == "nt" else "worktree-manager"
    manager_command = [str(local_bin / primary)]
    absolute_root = root.absolute()
    generated = registered_cards.get(canonical_manager_card)
    generated_root = generated.get("provider_root") if isinstance(generated, dict) else None
    if (
        not application and canonical_manager_card in registered_cards
        and (_named_provider(generated) is None or (
            isinstance(generated_root, str) and Path(generated_root).is_absolute()
            and _generated_manager_card_binds(generated, Path(generated_root), manager_command)
        ))
    ):
        aliases = [
            path for path, document in registered_cards.items()
            if path != canonical_manager_card and _manager_card_binds(document, absolute_root, manager_command)
        ]
        if len(aliases) == 1:
            del registered_cards[canonical_manager_card]
    if len(registered_cards) > 1 and not selected and not application:
        raise RuntimeError("Update bootstrap requires an unambiguous Manager provider")
    manager_seen = False
    for path, document in registered_cards.items():
        provider = _named_provider(document)
        if path == canonical_manager_card and provider is None:
            if manager_seen and not application:
                raise RuntimeError("Duplicate Manager registration")
            manager_seen = True
            continue
        if not isinstance(document, dict):
            raise RuntimeError("Control-plane provider registration is not an object")
        if provider != "worktree-manager":
            if not selected or path == canonical_manager_card:
                raise RuntimeError("Update bootstrap cannot replace another control-plane provider")
            continue
        if manager_seen and not application:
            raise RuntimeError("Duplicate Manager registration")
        manager_seen = True
        if application:
            continue
        manager_bound = _manager_card_binds(document, absolute_root, manager_command)
        if not manager_bound and path != canonical_manager_card:
            raise RuntimeError("Manager registration does not own the selected installation")
    return local_bin, selected, manager_seen, bool(registrations)


def validate_manager_provider(root: Path) -> None:
    """Verify effective provider selection before touching pending publication."""
    selected_manager_provider()
    _, _, application, _ = _manager_installation(root, require_package=False)
    _manager_registration(root, application)


def validate_manager_ownership(
    root: Path, payload: Path, *, expected: dict[Path, bytes | None] | None = None,
    prepared_application: Path | None = None,
) -> dict[Path, bytes | None]:
    """Admit only the Manager files this bootstrap is about to publish."""
    slot, named_slot, application, package_bound = _manager_installation(root)
    local_bin, selected, manager_seen, registrations = _manager_registration(root, application)
    prepared_commands = _prepared_commands(prepared_application)
    application_launchers = _application_launcher_bytes(root, slot if application else None, prepared_commands)
    if named_slot is not None and named_slot != slot:
        try:
            historical = (
                _historical_application_renderer(root, named_slot)
                if manager_slot_package(named_slot) == "uv-application-copilot-extensions-worktree-manager"
                else None
            )
        except (OSError, ValueError, RuntimeError, RecursionError):
            historical = None
        if historical is not None:
            for name, rendered in _render_application_launchers(root, historical, prepared_commands).items():
                application_launchers.setdefault(name, set()).add(rendered)
    commands: dict[Path, bytes | None] = {}
    for name in (command + suffix for command in prepared_commands for suffix in ("", ".cmd", ".ps1", ".sh")):
        path = local_bin / name
        _ordinary(path)
        if path.exists() and not path.is_file():
            raise RuntimeError(f"Foreign Manager command preserved: {path}")
        body = path.read_bytes() if path.is_file() else None
        if body is not None and not owns_launcher(name, body) and body not in application_launchers.get(name, ()):
            raise RuntimeError(f"Foreign Manager command preserved: {path}")
        commands[path] = body
    if selected and not manager_seen and not (application and package_bound and any(commands.values())) and (
        registrations or not (package_bound or any(commands.values()))
    ):
        raise RuntimeError("Selected Manager provider is not registered")
    if expected is not None and commands != expected:
        raise RuntimeError("Manager commands changed during construction")
    return commands


def _manager_incumbent_slots(root: Path, marker: Path) -> tuple[Path | None, Path | None]:
    if not root.is_dir():
        return None, None
    from versioned_runtime import resolve_python

    versions = root / "versions"
    python = resolve_python(root)
    effective = versions / python.relative_to(versions).parts[0] if python is not None else None
    if not marker.exists():
        return effective, None
    try:
        version = marker.read_text(encoding="utf-8").strip()
    except UnicodeDecodeError:
        version = ""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", version) or version.endswith("."):
        if effective is None:
            raise RuntimeError("Manager selection is not an ordinary slot name")
        return effective, None
    named = versions / version
    return effective or named, named
