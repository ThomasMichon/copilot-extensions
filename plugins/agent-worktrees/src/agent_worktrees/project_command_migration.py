"""Lineage admission for generated project commands, not an owner arbiter."""

from __future__ import annotations

import json
import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePath, PureWindowsPath
from types import MappingProxyType
from typing import Any

from packaging.version import InvalidVersion, Version

from . import config as cfg
from . import project_command_templates as templates
from . import registry_paths


@dataclass(frozen=True)
class CommandAdmission:
    """Immutable bytes actually checked at the admission boundary."""

    historical: bool
    stubs: Mapping[str, bytes | None]

    def __post_init__(self) -> None:
        captured = dict(self.stubs)
        if not all(
            isinstance(name, str) and (data is None or isinstance(data, bytes))
            for name, data in captured.items()
        ):
            raise TypeError("command admission requires immutable bytes and string names")
        object.__setattr__(self, "stubs", MappingProxyType(captured))

    def __bool__(self) -> bool:
        return self.historical


def _capture_admission_bytes(project: str) -> dict[str, bytes | None]:
    from . import installer as inst

    captured = {}
    for path, _ in inst._project_binstub_specs(project):
        if path.is_symlink() or (path.exists() and not path.is_file()):
            raise inst.BinstubContentError(f"refusing linked/non-file project command for {project}")
        captured[inst._stub_key(path.name)] = path.read_bytes() if path.exists() else None
    return captured


def admit_transfer(project: str) -> CommandAdmission:
    """Capture the specific bytes a caller's explicit transfer authorizes."""
    return CommandAdmission(False, _capture_admission_bytes(project))


def _json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _strip_extended_prefix(value: str) -> str:
    if value.startswith(("\\\\?\\", "//?/")):
        rest = value[4:]
        if rest[:4].casefold() in ("unc\\", "unc/"):
            return ("\\\\" if value.startswith("\\\\") else "//") + rest[4:]
        if len(rest) >= 2 and rest[1] == ":":
            return rest
    return value


def _path_equal(left: str, right: str) -> bool:
    if not (left and right):
        return False
    return Path(_strip_extended_prefix(left)).resolve() == Path(_strip_extended_prefix(right)).resolve()


def _same_owner(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    from . import installer as inst

    if inst._same_identity(left, right, inst._OWNER_IDENTITY_FIELDS):
        return True
    non_path = tuple(f for f in inst._OWNER_IDENTITY_FIELDS if f != "payload_root")
    return inst._same_identity(left, right, non_path) and _path_equal(
        str(left.get("payload_root") or ""), str(right.get("payload_root") or ""),
    )


def _forward(old: dict[str, Any], current: dict[str, Any]) -> bool:
    try:
        return Version(old["plugin_version"]) <= Version(current["plugin_version"])
    except (KeyError, InvalidVersion, TypeError):
        return False


def snapshot_lineage(payload: Path, owner: dict[str, Any], runtime: Path) -> bool:
    """A legacy snapshot must belong to this runtime's exact recorded source."""
    from . import installer as inst

    if owner.get("marketplace_id") or owner.get("install_receipt"):
        return False  # legacy-to-cell adoption belongs to the explicit transfer flow
    if payload.is_symlink() or payload.parent.resolve() != (runtime / "snapshots").resolve():
        return False
    source = _json(runtime / "deploy-manifest.json").get("source", {})
    manifest = _json(payload / "plugin.json")
    if not isinstance(source, dict):
        return False
    old = {"plugin_version": manifest.get("version")}
    return bool(
        _path_equal(str(source.get("path") or ""), str(owner.get("payload_root") or ""))
        and source.get("plugin") == owner.get("plugin") == manifest.get("name")
        and bool(owner.get("repository"))
        and manifest.get("repository") == owner["repository"]
        and payload.name == manifest.get("version")
        and _forward(old, owner)
        and not _path_equal(str(payload), str(inst._payload_root()))
    )


def active_promoted_override(plugin: str, payload_root: str) -> Any | None:
    """Return the active leased promoted override for ``(plugin, payload_root)``.

    Excludes ordinary directory marketplaces (which carry an empty ``source_commit``
    and hold no promoted-footprint lease).
    """
    if not (isinstance(plugin, str) and plugin and isinstance(payload_root, str) and payload_root):
        return None
    try:
        from ._promoted_payload import _matching_leased_override
    except ImportError:
        return None
    matched = _matching_leased_override(plugin, Path(payload_root))
    if matched is None or not getattr(matched, "source_commit", ""):
        return None
    return matched


def annotate_promoted_owner(
    owner: dict[str, str], receipt: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Stamp or preserve ``promoted_override`` provenance on a legacy local owner."""
    if owner.get("marketplace_id") or owner.get("install_receipt") or owner.get("marketplace") != "local":
        return owner
    previous = receipt.get("owner") if isinstance(receipt, Mapping) else None
    if (
        active_promoted_override(owner.get("plugin", ""), owner.get("payload_root", "")) is not None
        or (isinstance(previous, Mapping) and _same_owner(previous, owner) and previous.get("promoted_override") == "1")
    ):
        owner["promoted_override"] = "1"
    return owner


def _promoted_override_lineage(previous: Mapping[str, Any], owner: Mapping[str, Any]) -> bool:
    """Admit legacy marketplace or previously promoted-override transitions onto a leased override."""
    if (
        owner.get("marketplace_id")
        or owner.get("install_receipt")
        or owner.get("marketplace") != "local"
    ):
        return False
    if previous.get("marketplace") in ("", "local") and previous.get("promoted_override") != "1":
        return False
    payload_raw = owner.get("payload_root")
    plugin = owner.get("plugin")
    if not isinstance(payload_raw, str) or not isinstance(plugin, str):
        return False
    return active_promoted_override(plugin, payload_raw) is not None


def same_lineage(receipt: dict[str, Any], owner: dict[str, Any]) -> bool:
    """Preserve physical equality; admit only proven forward relocations."""
    from . import installer as inst

    previous = receipt.get("owner", {})
    if _same_owner(previous, owner):
        return True
    runtime = receipt.get("runtime", {})
    if not isinstance(runtime, dict) or not _path_equal(
        str(runtime.get("root") or ""), str(inst.install_dir())
    ):
        return False
    if not inst._same_identity(previous, owner, ("marketplace_id", "install_receipt", "plugin", "repository")):
        return False
    if not owner.get("repository") or not _forward(previous, owner):
        return False
    if owner.get("marketplace_id") and owner.get("install_receipt"):
        return bool(previous.get("marketplace") == owner.get("marketplace"))
    if _promoted_override_lineage(previous, owner):
        return True
    old = Path(previous.get("payload_root", ""))
    if previous.get("marketplace") != "local":
        return False
    if (
        _json(old / "plugin.json").get("version") == previous.get("plugin_version")
        and snapshot_lineage(old, owner, inst.install_dir())
    ):
        return True
    # A recorded legacy runtime may have moved from checkout to marketplace.
    # Its deploy manifest, not a matching repository URL alone, selects the owner.
    source = _json(inst.install_dir() / "deploy-manifest.json").get("source", {})
    return bool(
        isinstance(source, dict)
        and not owner.get("marketplace_id") and not owner.get("install_receipt")
        and owner.get("marketplace") not in ("", "local")
        and source.get("kind") == "marketplace"
        and source.get("plugin") == previous.get("plugin") == owner.get("plugin")
        and _path_equal(str(source.get("path") or ""), str(owner.get("payload_root") or ""))
        and source.get("version") == owner.get("plugin_version")
    )


def _historical_user_bins(user_bin: PurePath | None, *, windows: bool) -> tuple[PurePath | None, ...]:
    """Return ``user_bin`` plus its pre-E15 Windows ``\\\\?\\`` extended-length variant."""
    if user_bin is None:
        return (None,)
    if not windows:
        return (user_bin,)
    raw = str(user_bin)
    candidates: list[PurePath] = [user_bin]
    if raw.startswith("\\\\?\\"):
        if raw[:8].casefold() == "\\\\?\\unc\\":
            candidates.append(PureWindowsPath("\\\\" + raw[8:]))
        elif len(raw) >= 6 and raw[5] == ":":
            candidates.append(PureWindowsPath(raw[4:]))
    elif raw.startswith("\\\\"):
        candidates.append(PureWindowsPath("\\\\?\\UNC\\" + raw[2:]))
    elif len(raw) >= 3 and raw[1] == ":" and raw[2] in ("\\", "/"):
        candidates.append(PureWindowsPath("\\\\?\\" + raw.replace("/", "\\")))
    return tuple(candidates)


def _is_windows() -> bool:
    from . import installer as inst

    platform_mod = getattr(inst, "platform")
    return bool(platform_mod.system() == "Windows")


def _candidate_payload(project: str, contents: dict[str, bytes], owner: dict[str, Any]) -> Path | None:
    """Use only this owner or its recorded legacy runtime snapshots."""
    from . import installer as inst

    current = Path(owner["payload_root"])
    candidates = [current]
    snapshots = inst.install_dir() / "snapshots"
    if snapshots.is_dir():
        candidates += [p for p in snapshots.iterdir() if p.is_dir() and snapshot_lineage(p, owner, inst.install_dir())]
    windows = _is_windows()
    user_bin = inst.local_bin() if registry_paths.installation_context() is None else None
    for payload in candidates:
        # User-side shortcuts contain no owner identity; only a receipt can
        # attribute them. Receipt-free admission needs a payload-bearing family.
        for family in ("payload", "traced", "ambient"):
            expected = {
                inst._stub_key(name): text
                for name, text in templates.render(
                    project, payload, windows=windows, family=family, user_bin=user_bin,
                ).items()
            }
            if contents and all(
                templates.matches(data, expected.get(name, "")) for name, data in contents.items()
            ):
                return payload
    return None


def validate(
    project: str, receipt: dict[str, Any] | None, owner: dict[str, Any], identity: dict[str, Any] | None,
) -> CommandAdmission:
    """Validate one captured command and return its immutable admitted bytes."""
    from . import installer as inst

    paths = [p for p, _ in inst._project_binstub_specs(project)]
    captured = _capture_admission_bytes(project)
    contents = {name: data for name, data in captured.items() if data is not None}
    existing = [p for p in paths if captured[inst._stub_key(p.name)] is not None]
    if receipt is None:
        if not existing:
            return CommandAdmission(False, captured)
        if owner.get("marketplace_id") or owner.get("install_receipt"):
            raise inst.BinstubOwnershipError(f"refusing unreceipted command without cell ownership for {project}")
        payload = _candidate_payload(project, contents, owner)
        if payload is None:
            raise inst.BinstubContentError(f"refusing unknown unreceipted project command for {project}; verify ownership before --transfer")
        if identity is not None and not identity.get("path"):
            raise inst.BinstubOwnershipError(f"registered project identity is unavailable for {project}")
        return CommandAdmission(True, captured)
    if not same_lineage(receipt, owner):
        raise inst.BinstubOwnershipError(f"refusing project command ownership transfer for {project}; source/cell lineage is not proven")
    previous_identity = receipt["project"]
    relocating = not _same_owner(receipt["owner"], owner)
    fields = ("name", "path", "remote") if relocating else ("name",)
    if relocating and identity is not None and not identity.get("path"):
        raise inst.BinstubOwnershipError(f"registered project identity is unavailable for {project}")
    if previous_identity.get("name") != inst._stub_key(project) or (
        identity is not None and not inst._same_identity(previous_identity, identity, fields)
    ):
        raise inst.BinstubOwnershipError(f"refusing project command identity change for {project}")
    allowed = {inst._stub_key(p.name) for p in paths}
    if {inst._stub_key(name) for name in receipt["stubs"]} != allowed or any(
        inst._stub_hash(receipt, p) != hashlib.sha256(contents[inst._stub_key(p.name)]).hexdigest()
        for p in existing
    ):
        raise inst.BinstubContentError(f"refusing modified project command for {project}; all sibling files are protected")
    windows = _is_windows()
    base_user_bin = inst.local_bin() if registry_paths.installation_context() is None else None
    historical_bins = _historical_user_bins(base_user_bin, windows=windows)
    if relocating:
        old = Path(receipt["owner"]["payload_root"])
        if not any(
            all(
                templates.matches(
                    contents[inst._stub_key(p.name)],
                    templates.render(
                        project, old, windows=windows, family=family, user_bin=candidate_bin,
                    )[p.name],
                )
                for p in existing
            )
            for family in ("current", "payload", "traced", "ambient")
            for candidate_bin in (historical_bins if family == "current" else (base_user_bin,))
        ):
            raise inst.BinstubContentError(f"refusing unknown historical generated bytes for {project}")
    if not relocating and existing:
        desired = dict(inst._project_binstub_specs(project))
        if any(not templates.matches(contents[inst._stub_key(p.name)], desired[p]) for p in existing):
            historical_current = any(
                all(
                    templates.matches(
                        contents[inst._stub_key(p.name)],
                        templates.render(
                            project, Path(owner["payload_root"]), windows=windows,
                            family="current", user_bin=candidate_bin,
                        )[p.name],
                    )
                    for p in existing
                )
                for candidate_bin in historical_bins[1:]
            )
            if not historical_current and _candidate_payload(project, contents, owner) is None:
                raise inst.BinstubContentError(f"refusing unknown generated bytes for {project}")
            return CommandAdmission(True, captured)
    return CommandAdmission(relocating, captured)


def inventory() -> set[str]:
    """Include receipts even when edits removed a launcher's detectable header."""
    from . import installer as inst

    root = inst._command_arbitration_dir()
    if not root.is_dir():
        return set()
    return {p.stem for p in root.glob("*.json") if cfg._PROJECT_NAME_RE.fullmatch(p.stem)}
