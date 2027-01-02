"""Source and closed-wheel inputs, independent of an installed runtime."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
from collections.abc import Iterator
import argparse
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import stat
import sys
import time
from types import ModuleType
from typing import Any, cast
import uuid

_SCRIPTS = Path(__file__).resolve().parent
if _SCRIPTS.name == "installer-engine" and _SCRIPTS.parent.name == "libs":
    sys.path.insert(0, str(_SCRIPTS.parent / "versioned-runtime"))
sys.path.insert(0, str(_SCRIPTS))
import installer_engine as _engine_module
from installer_wheel_inputs import WheelLimits, inspect_archive
from installer_wheel_snapshot import WheelInstallInputs, WheelReuseInputs, retain_wheel_inputs
import versioned_runtime_source as _sources_module
sources = _sources_module
versioned_runtime_source = _sources_module

engine: ModuleType = _engine_module

SCHEMA = "copilot-extensions.install-source"
MANIFEST = "install-source.json"
APPLICATION_INSTALL_CONTRACT = {
    "schema": "copilot-extensions.prepared-application-install",
    "version": 1,
}
APPLICATION_INSTALL_CAPABILITIES = ("callback-timeouts/v1", "global-bin/v1", "closed-wheel-source/v1", "runtime-scope/v1")


_HEX_HASH = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_MOD_RE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*")


def _norm_pkg(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _closed_kw(flag: bool) -> dict[str, bool]:
    return {"closed_wheel_source": True} if flag else {}


def _is_linked(path: Path) -> bool:
    return path.is_symlink() or bool(getattr(path.lstat(), "st_file_attributes", 0) & 0x400)


def _compact_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _has_diagnostics(plugin: Path) -> bool:
    return (plugin / "scripts" / "installer_diagnostics.py").is_file()


class _ApplicationDeclarationConflict(_engine_module.ContentRepairRequired):
    """Different valid contracts require explicit repair, not corruption recovery."""


@dataclass(frozen=True)
class ProjectSource:
    payload: Path
    identity: sources.SourceIdentity
    record: dict[str, Any]
    project_key: str
    source_fingerprint: str | None = field(default=None, compare=False, repr=False)

    @property
    def project(self) -> dict[str, Any]:
        return cast(dict[str, Any], self.record["projects"][self.project_key])

    @property
    def closed_wheel_source(self) -> bool:
        mode = self.project.get("input_mode", "source")
        if not isinstance(mode, str) or mode not in ("source", "closed-wheels"):
            raise ValueError("unsupported installation-source input mode")
        return mode == "closed-wheels"

    @property
    def source_descriptor(self) -> dict[str, str] | None:
        descriptor = self.record.get("source_descriptor")
        if descriptor is not None and (
            not isinstance(descriptor, dict) or set(descriptor) != {"kind", "canonical", "ref"}
            or any(
                not isinstance(value, str) or any(char in value for char in "\r\n\0")
                for value in descriptor.values()
            )
        ):
            raise ValueError("installation source has invalid repository provenance")
        return cast(dict[str, str] | None, descriptor)

    @property
    def composition(self) -> dict[str, str] | None:
        if "composition" not in self.record:
            return None
        composition = self.record["composition"]
        if (
            self.record.get("kind") != "source"
            or not isinstance(composition, dict) or set(composition) != {"main_seed", "tree"}
            or composition.get("main_seed") != self.record.get("main_head")
            or any(
                not isinstance(composition.get(key), str)
                or _HEX_HASH.fullmatch(composition[key]) is None
                for key in ("main_seed", "tree")
            )
        ):
            raise ValueError("installation source has an invalid Git composition association")
        return dict(composition)


def _read(path: Path) -> dict[str, Any]:
    if _is_linked(path):
        raise ValueError("installation input must not be linked")
    if not path.is_file() or path.stat().st_size > 4 << 20:
        raise ValueError("installation input is not a bounded ordinary document")
    with path.open("rb") as stream:
        content = stream.read((4 << 20) + 1)
    if len(content) > 4 << 20:
        raise ValueError("installation input exceeds its document bound")
    record = json.loads(content)
    if not isinstance(record, dict):
        raise ValueError("installation input must be an object")
    return cast(dict[str, Any], record)


def _member(root: Path, name: object) -> Path:
    if not isinstance(name, str):
        raise ValueError("installation input has no relative member")
    relative = PurePosixPath(name)
    if (
        relative.is_absolute() or not relative.parts or ".." in relative.parts
        or ":" in name or "\\" in name
    ):
        raise ValueError("installation input member is not a portable relative path")
    result = root
    for part in relative.parts:
        result /= part
        if _is_linked(result):
            raise ValueError("installation input member must not be linked")
    return result


_DEFAULT_READ_SOURCE_IDENTITY = sources.read_source_identity
_DEFAULT_CONSTRUCTION_HASH = engine._construction_hash


def _read_closed_wheel_identity(
    payload: Path, version: str, component: str,
) -> tuple[sources.SourceIdentity | None, str | None]:
    meta = payload / sources.SOURCE_FILE
    try:
        info = meta.lstat()
    except FileNotFoundError:
        return None, None
    if not stat.S_ISREG(info.st_mode) or _is_linked(meta):
        raise sources.SourceIdentityError("Source identity must be an ordinary file")
    data = json.loads(meta.read_text(encoding="utf-8"), object_pairs_hook=sources._unique_object)
    identity = sources.parse_source_identity(data, package_version=version, plugin=component)
    if sources.payload_package_version(payload, identity.plugin) != version:
        raise sources.SourceIdentityError("Source identity does not match the plugin and package version")
    runtime = sources._runtime()
    native_fn = runtime._runtime_component("versioned_runtime_construction").native_path
    norm = runtime._normalize_windows_extended_path if os.name == "nt" else str
    resolved = payload.resolve(strict=True)
    try:
        afiles = sources._identity.assembly_files(resolved, native_root=native_fn(resolved))
    except sources._identity.SourceIdentityError as error:
        raise sources.SourceIdentityError(str(error)) from error
    sfiles = engine._source_input_files(engine._package_roots(resolved, closed_wheels=True), closed_wheel_source=True)
    a_set, s_set = {Path(norm(str(p))) for p in afiles}, {Path(norm(str(p))) for p in sfiles}
    union = sorted(a_set | s_set)
    common = Path(os.path.commonpath([str(p) for p in union])) if a_set and s_set else None
    if (
        common is None
        or Path(os.path.commonpath([str(p) for p in a_set])) != common
        or Path(os.path.commonpath([str(p) for p in s_set])) != common
    ):
        return sources.read_source_identity(payload, version, plugin=component), None
    ad, sd, a_n, s_n = hashlib.sha256(), hashlib.sha256(), 0, 0

    def feed(path: Path, content: bytes) -> None:
        nonlocal a_n, s_n
        lb = (("." if path == common else path.relative_to(common).as_posix()) + "/.").encode("utf-8")
        rec = len(lb).to_bytes(8, "big") + lb + b"\0\0\0\0\0\0\0\x04file" + len(content).to_bytes(8, "big") + content
        if path in a_set:
            ad.update(rec)
            a_n += 1
        if path in s_set:
            sd.update(rec)
            s_n += 1

    runtime.fingerprint_source(union, on_file=feed, parallel_reads=True)
    if a_n != len(a_set) or ad.hexdigest() != identity.assembly_hash:
        raise sources.SourceIdentityError("Materialized payload bytes do not match the source identity")
    return identity, (sd.hexdigest() if s_n == len(s_set) else None)


def select_project(
    snapshot: Path, component: str, *, capture_source_fingerprint: bool = False,
) -> ProjectSource:
    """Consume an explicitly selected immutable source, never a payload fallback."""
    if not isinstance(component, str) or re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", component) is None:
        raise ValueError("installation source requires one portable project identifier")
    if not snapshot.is_absolute() or snapshot.is_symlink():
        raise ValueError("--install-source requires an absolute ordinary snapshot")
    snapshot = snapshot.resolve(strict=True)
    record = _read(snapshot / MANIFEST)
    if (
        record.get("schema") != SCHEMA or type(record.get("version")) is not int
        or record["version"] != 1 or record.get("kind") not in {"main", "source"}
        or (record.get("kind") == "main" and record.get("main_head") is None)
        or any(
            not isinstance(record.get(k), str) or _HEX_HASH.fullmatch(record[k]) is None
            for k in (("source_commit", "source_tree", "main_head") if record.get("main_head") is not None else ("source_commit", "source_tree"))
        )
        or not isinstance(record.get("projects"), dict)
    ):
        raise ValueError("unsupported or incomplete installation-source snapshot")
    keys = [key for key in (component, "standalone:" + component) if key in record["projects"]]
    if len(keys) != 1:
        raise ValueError(f"installation-source snapshot requires one {component} project")
    project_key = keys[0]
    project = record["projects"][project_key]
    if not isinstance(project, dict):
        raise ValueError("installation-source project must be an object")
    payload = _member(snapshot, project.get("payload"))
    version = sources.payload_package_version(payload, component)
    source_fp: str | None = None
    if (
        capture_source_fingerprint
        and project.get("input_mode") == "closed-wheels"
        and sources.read_source_identity is _DEFAULT_READ_SOURCE_IDENTITY
    ):
        identity, source_fp = _read_closed_wheel_identity(payload, version, component)
    else:
        identity = sources.read_source_identity(payload, version, plugin=component)
    if identity is None or identity.document() != project.get("source") or (
        identity.source_commit != record["source_commit"]
        or identity.source_tree != record["source_tree"]
    ):
        raise ValueError(f"{component} source differs from its immutable source association")
    selected = ProjectSource(payload, identity, record, project_key, source_fingerprint=source_fp)
    selected.composition
    selected.closed_wheel_source
    return selected


_DEFAULT_SELECT_PROJECT = select_project


def _select_with_fingerprint(snapshot: Path, component: str, capture: bool = True) -> ProjectSource:
    if capture and select_project is _DEFAULT_SELECT_PROJECT:
        return select_project(snapshot, component, capture_source_fingerprint=True)
    return select_project(snapshot, component)


def _verify_invocation_payload(payload: Path, selected: ProjectSource, component: str) -> bool:
    sel_payload = getattr(selected, "payload", None)
    if isinstance(sel_payload, Path):
        try:
            if not _is_linked(payload) and payload.resolve(strict=True) == sel_payload.resolve(strict=True):
                return True
        except OSError:
            pass
    return bool(
        sources.read_source_identity(
            payload, selected.identity.package_version, plugin=component,
        ) == selected.identity
    )


def select(snapshot: Path) -> ProjectSource:
    return select_project(snapshot, "worktree-manager")


@contextmanager
def wheel_inputs(
    profile_path: Path, wheel_directory: Path, *, deadline: float | None = None,
    expected_profile_sha256: str | None = None,
    retention_deadline: float | None = None,
    read_only: bool = False,
) -> Iterator[WheelInstallInputs]:
    """Retain an independently admitted profile; this receiver grants no approval."""
    if not profile_path.is_absolute() or not wheel_directory.is_absolute():
        raise ValueError("wheel inputs require absolute profile and directory paths")
    if _is_linked(wheel_directory):
        raise ValueError("wheel input directory must not be linked")
    deadline = deadline or time.monotonic() + 600
    profile = _read(profile_path)
    if expected_profile_sha256 is not None and hashlib.sha256(
        _compact_json(profile).encode()
    ).hexdigest() != expected_profile_sha256:
        raise ValueError("Native wheel profile changed after driver admission")
    rows = profile.get("wheels")
    if not isinstance(rows, list) or not rows or len(rows) > 256:
        raise ValueError("project requires a complete bounded wheel profile")
    archives: dict[str, Path] = {}
    expected: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("filename") in archives:
            raise ValueError("project wheel profile has invalid or duplicate inputs")
        filename, digest = row.get("filename"), row.get("sha256")
        if not isinstance(filename, str) or Path(filename).name != filename:
            raise ValueError("project wheel profile has an invalid filename")
        if not isinstance(digest, str):
            raise ValueError("project wheel profile has an invalid archive digest")
        archives[filename], expected[filename] = _member(wheel_directory, filename), digest
    limits = WheelLimits(
        max_archive_bytes=128 << 20, max_expanded_bytes=1 << 30, max_member_bytes=512 << 20,
        max_metadata_bytes=16 << 20, max_members=100_000, max_tags=10_000, max_metadata_member_bytes=4 << 20,
    )
    with retain_wheel_inputs(
        archives, expected, max_wheels=256, max_archive_bytes=128 << 20, max_total_bytes=512 << 20,
        max_snapshot_bytes=1 << 30, deadline=deadline, read_only=read_only,
        **({"retention_deadline": retention_deadline} if retention_deadline is not None else {}),
    ) as retained:
        from contextlib import closing
        from installer_wheel_inputs import _inspect_row_list

        distributions: list[tuple[str, str, str, str]] = []
        seen_names: set[str] = set()
        expanded = 0
        with closing(_inspect_row_list(
            rows, lambda r: inspect_archive(retained.archives[r["filename"]], limits=limits, deadline=deadline),
        )) as inspected:
            for row, facts in inspected:
                expanded += facts.unpacked_size
                if expanded > limits.max_expanded_bytes:
                    raise ValueError("project wheel closure exceeds its expanded byte budget")
                pkg_name = _norm_pkg(facts.name)
                if (
                    pkg_name != row.get("name")
                    or facts.version != row.get("version")
                    or facts.requires_python != row.get("requires_python")
                    or list(facts.requires_dist) != row.get("requires_dist")
                    or list(facts.provides_extras) != row.get("provides_extras")
                ):
                    raise ValueError("project wheel metadata differs from its prepared profile")
                if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", pkg_name) is None or pkg_name in seen_names:
                    raise ValueError("ambiguous wheel construction distribution set")
                seen_names.add(pkg_name)
                distributions.append((pkg_name, row["version"], row["filename"], row["sha256"]))
        inputs: WheelInstallInputs = engine.WheelInstallInputs(retained, _compact_json(profile), tuple(distributions))
        if not read_only:
            inputs.verify()
        yield inputs
        if not read_only:
            inputs.verify()
        if _read(profile_path) != profile:
            raise ValueError("wheel profile changed during installation")


@contextmanager
def project_inputs(
    snapshot: Path, component: str, *, deadline: float | None = None,
    retention_deadline: float | None = None, selected: ProjectSource | None = None, read_only: bool = False,
) -> Iterator[tuple[ProjectSource, WheelInstallInputs]]:
    """Hold the prepared complete wheel set through canonical installed health."""
    if selected is None:
        selected = select_project(snapshot, component)
    composition, project = selected.composition, selected.project
    if "profile" not in project or "wheel_inputs" not in project:
        raise ValueError("installation source has first-party inputs only; prepare its native wheel profile")
    with wheel_inputs(
        _member(snapshot, project.get("profile")), _member(snapshot, project["wheel_inputs"]),
        deadline=deadline, retention_deadline=retention_deadline, read_only=read_only,
    ) as inputs:
        profile = inputs.receipt()["binding"]
        if profile.get("release") != {
            "identity": "source:" + selected.identity.source_commit,
            "sha256": "sha256:" + selected.identity.assembly_hash,
        } or profile.get("component") != component:
            raise ValueError("project wheel profile differs from its source association")
        yield selected, inputs
        if read_only:
            return
        observed = select_project(snapshot, component)
        for mismatch, label in (
            (observed.identity != selected.identity, "source"),
            (observed.source_descriptor != selected.source_descriptor, "repository provenance"),
            (observed.composition != composition, "Git composition"),
            (observed.closed_wheel_source != selected.closed_wheel_source, "input mode"),
            (selected.closed_wheel_source and observed.project.get("source_artifact") != selected.project.get("source_artifact"), "source/artifact association"),
        ):
            if mismatch:
                raise ValueError(f"project {label} changed during installation")


@contextmanager
def manager_inputs(
    snapshot: Path, *, deadline: float | None = None,
) -> Iterator[tuple[ProjectSource, WheelInstallInputs]]:
    with project_inputs(snapshot, "worktree-manager", deadline=deadline) as inputs:
        yield inputs


def _wheel_selection_facts(
    payload: Path, version: str, inputs: WheelInstallInputs, *,
    closed_wheel_source: bool = False, verified: bool = False,
    source_fingerprint: str | None = None,
) -> tuple[dict[str, Any], str, tuple[Path, ...]]:
    if not verified:
        inputs.verify()
    receipt = inputs.receipt()
    packages = engine._package_roots(payload, **({"closed_wheels": True} if closed_wheel_source else {}))
    distributions = receipt["distributions"]
    local = tuple(sorted(
        engine._package_name(package) for package in packages
        if engine._package_name(package) in distributions
    ))
    name = engine._package_name(payload)
    if name not in local:
        raise ValueError("native wheel profile omits its application")
    profile = receipt["binding"]
    extras = tuple(next(
        row["selected_extras"] for row in profile["wheels"] if row["name"] == name
    ))
    extras = engine._selected_extras(payload, extras)
    from installer_provider_roots import from_profile

    if source_fingerprint is not None and engine._construction_hash is _DEFAULT_CONSTRUCTION_HASH:
        source_hash = engine._profile_hash(source_fingerprint, extras, local)
    else:
        source_hash = engine._construction_hash(engine._source_input_files(
            packages, closed_wheel_source=closed_wheel_source,
        ), extras, local)
    return {
        "runtime_version": version + ".profile." + receipt["lock_id"][7:23],
        "payload_hash": engine._wheel_construction_hash(source_hash, inputs),
        "extras": list(extras), "local_packages": list(local), "provider_roots": from_profile(profile, core=name),
    }, source_hash, packages


def _wheel_selection(
    payload: Path, version: str, inputs: WheelInstallInputs, *,
    closed_wheel_source: bool = False, verified: bool = False,
) -> dict[str, Any]:
    selection, _source_hash, _packages = _wheel_selection_facts(
        payload, version, inputs, closed_wheel_source=closed_wheel_source, verified=verified,
    )
    return selection


def wheel_selection(
    payload: Path, component: str, inputs: WheelInstallInputs, *, verified: bool = False,
) -> dict[str, Any]:
    version = sources.payload_package_version(payload, component)
    if sources.read_source_identity(payload, version, plugin=component) is not None:
        raise ValueError("Source payloads require their installation-source association")
    environment = inputs.receipt()["binding"].get("target", {}).get("environment", {})
    actual = {
        "implementation_name": sys.implementation.name, "os_name": os.name,
        "platform_machine": platform.machine(), "platform_system": platform.system(),
        "platform_python_implementation": platform.python_implementation(),
        "python_version": ".".join(platform.python_version_tuple()[:2]),
        "sys_platform": sys.platform,
    }
    if any(environment.get(key) != value for key, value in actual.items()):
        raise ValueError("wheel profile target differs from the selected native interpreter")
    selection = {"identity": {}, **_wheel_selection(payload, version, inputs, verified=verified)}
    admitted = os.environ.get("COPILOT_EXTENSIONS_NATIVE_WHEEL_SELECTION")
    if admitted is not None and json.loads(admitted) != selection:
        raise ValueError("Native wheel selection changed after driver admission")
    return selection


def native_current(root: Path, payload: Path, component: str) -> bool:
    """Read generation-qualified readiness; installation owns content admission."""
    try:
        version = sources.payload_package_version(payload, component)
        if os.path.lexists(payload / sources.SOURCE_FILE):
            return False
        current = engine.runtime.current_version(root)
        if not current:
            return False
        slot = Path(engine._native_retained_path(engine.runtime.version_dir(root, current)))
        record = _read(slot / ".runtime-input-origins.json")
        if record.get("schema") != "installer-engine.frozen-input-origins" or type(record.get("version")) is not int or record["version"] != 2:
            return False
        inputs = WheelReuseInputs(current, _compact_json(record["wheel_inputs"]), time.monotonic() + 60)
        receipt = inputs.receipt()
        name = engine._package_name(payload)
        from installer_provider_roots import check_construction

        check_construction(root, receipt, core=name)
        profile_wheels = receipt["binding"]["wheels"]
        if (
            name not in receipt["distributions"]
            or not isinstance(profile_wheels, list) or not 0 < len(profile_wheels) <= 256
            or receipt["distributions"] != {row["name"]: {k: row[k] for k in ("version", "filename", "sha256")} for row in profile_wheels}
            or len(profile_wheels) != len(receipt["distributions"])
            or name not in record.get("local_packages", [])
            or record.get("extras", []) != list(engine._selected_extras(
                payload, tuple(next(row["selected_extras"] for row in profile_wheels if row["name"] == name)),
            ))
        ):
            return False
        if re.fullmatch(re.escape(version + ".profile." + receipt["lock_id"][7:23]) + r"(?:[.+]repair\.[0-9a-f]{32})?", current) is None:
            return False
        manifest = _read(root / "deploy-manifest.json")
        source = manifest.get("source", {})
        if not isinstance(source, dict):
            return False
        fingerprint = source.get("content_hash")
        if (
            source.get("version") != version or source.get("plugin") != component
            or not isinstance(fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None
            or manifest.get("runtime_version") != current or manifest.get("runtime_source")
        ):
            return False
        return engine.runtime.is_complete(root, current, expect_hash=fingerprint) and engine.runtime.slot_python(root, current) is not None
    except (OSError, KeyError, TypeError, ValueError):
        return False


def _native_selection_facts(
    selected: ProjectSource, inputs: WheelInstallInputs, *,
    verified: bool = False, reuse_source_fingerprint: bool = False,
) -> tuple[dict[str, Any], str, tuple[Path, ...]]:
    selection, source_hash, packages = _wheel_selection_facts(
        selected.payload, selected.identity.runtime_version, inputs,
        verified=verified,
        source_fingerprint=selected.source_fingerprint if reuse_source_fingerprint else None,
        **_closed_kw(selected.closed_wheel_source),
    )
    distributions = inputs.receipt()["distributions"]
    artifact = selected.project.get("artifact")
    artifacts = artifact.get("wheels") if isinstance(artifact, dict) else None
    if selected.closed_wheel_source:
        association = selected.project.get("source_artifact")
        if (
            not isinstance(association, dict)
            or association.get("schema") != "copilot-extensions.source-associated-wheel"
            or type(association.get("version")) is not int or association["version"] != 1
            or association.get("source") != selected.identity.document()
        ):
            raise ValueError("closed-wheel source requires its original source/artifact association")
        artifacts = [association.get("wheel")]
    if not isinstance(artifacts, list) or not artifacts or len(artifacts) > 256:
        raise ValueError("native installation requires associated first-party wheels")
    associated = {}
    for row in artifacts:
        if not isinstance(row, dict) or not isinstance(row.get("name"), str):
            raise ValueError("native first-party wheel association is invalid")
        package_name = _norm_pkg(row["name"])
        if package_name in associated:
            raise ValueError("native first-party wheel associations are ambiguous")
        associated[package_name] = row
    for package_name in selection["local_packages"]:
        row = associated.get(package_name, {})
        if any(
            distributions[package_name][key] != row.get(key) for key in ("filename", "sha256")
        ):
            raise ValueError("native first-party wheel differs from its source association")
    return {
        "identity": sources.manifest_fields(selected.identity),
        "source_descriptor": selected.source_descriptor,
        **selection,
    }, source_hash, packages


def native_selection(
    selected: ProjectSource, inputs: WheelInstallInputs, *, verified: bool = False,
) -> dict[str, Any]:
    """Use the constructor's existing source/profile identity before native setup."""
    selection, _source_hash, _packages = _native_selection_facts(selected, inputs, verified=verified)
    return selection


def application_inputs(
    selected: ProjectSource, inputs: WheelInstallInputs, *,
    facts: tuple[dict[str, Any], str, tuple[Path, ...]] | None = None,
    verified: bool = False,
) -> dict[str, Any]:
    """Carry the actual Source constructor's facts into a copyable application."""
    selection, source_hash, packages = (
        facts if facts is not None else _native_selection_facts(selected, inputs, verified=verified)
    )
    local = tuple(selection["local_packages"])
    return {
        **{key: selection[key] for key in ("identity", "runtime_version", "payload_hash", "extras", "local_packages")},
        "source_hash": source_hash, "wheel_inputs": inputs.receipt(),
        "excluded_packages": sorted({engine._package_name(package) for package in packages} - set(local)),
    }


_DEFAULT_NATIVE_SELECTION = native_selection
_DEFAULT_APPLICATION_INPUTS = application_inputs


def install_application(
    snapshot: Path, component: str, payload: Path, root: Path, *,
    uv: Path, base_python: Path, health_module: str,
    expected_version: str, expected_hash: str, arguments: tuple[str, ...] = (),
    repair: bool = False, global_bin: Path | None = None, short_stage: bool = False,
    selected: ProjectSource | None = None,
) -> dict[str, str]:
    """Compose construction and application owners under caller-owned source approval."""
    if short_stage and (repair or arguments or global_bin is not None):
        raise ValueError("Short staging does not publish commands, repair, or run application callbacks.")
    if base_python.resolve(strict=True) != Path(sys.executable).resolve(strict=True):
        raise ValueError("source construction must use its selected base interpreter")
    if not root.is_absolute() or not uv.is_absolute():
        raise ValueError("application installation requires absolute runtime and UV paths")
    if not _MOD_RE.fullmatch(health_module):
        raise ValueError("source construction requires an ordinary application module")
    if (
        not isinstance(arguments, tuple) or len(arguments) > 64
        or any(not isinstance(value, str) or "\0" in value for value in arguments)
        or sum(len(value.encode("utf-8")) for value in arguments) > 65536
    ):
        raise ValueError("application installation arguments exceed their contract")
    preview = selected if selected is not None else _select_with_fingerprint(snapshot, component)
    if "application" not in preview.project:
        raise ValueError("application installation requires a prepared application project")
    preview_app = _member(snapshot, preview.project["application"])
    declaration = _read(preview_app / "application.json")
    from runtime_application_install import (
        _validate_application, application_install_timeout,
        publication_directory, require_publication_selection,
    )

    if global_bin is not None:
        publication_directory(global_bin, root=root)
        require_publication_selection(preview_app / "install.py")
    _validate_application(declaration)
    install_timeout = application_install_timeout(declaration)
    with project_inputs(
        snapshot, component, retention_deadline=time.monotonic() + 1200 + install_timeout, selected=preview,
    ) as (selected, inputs):
        if not _verify_invocation_payload(payload, selected, component):
            raise ValueError("invocation payload differs from selected installation source")
        if native_selection is _DEFAULT_NATIVE_SELECTION and application_inputs is _DEFAULT_APPLICATION_INPUTS:
            facts = _native_selection_facts(selected, inputs, verified=True, reuse_source_fingerprint=True)
            selection, app_inputs = facts[0], application_inputs(selected, inputs, facts=facts)
        else:
            selection, app_inputs = native_selection(selected, inputs), application_inputs(selected, inputs)
        if selection["payload_hash"] != expected_hash or selection["runtime_version"] != expected_version:
            raise ValueError("application source/profile selection changed before construction")
        if "application" not in selected.project:
            raise ValueError("application installation requires a prepared application project")
        application = _member(snapshot, selected.project["application"])
        if selected.identity != preview.identity or _read(application / "application.json") != declaration:
            raise ValueError("application declaration changed during retained input admission")
        if declaration.get("construction") != app_inputs:
            raise ValueError("application declaration differs from its retained Source/profile")
        if declaration.get("name") == "worktree-manager":
            raise ValueError("Manager installation requires its existing native lifecycle")
        if global_bin is not None:
            require_publication_selection(application / "install.py")
        version = expected_version + (".repair." + uuid.uuid4().hex if repair else "")
        if not repair and not short_stage:
            try:
                current = engine.runtime.current_version(root)
            except ValueError:
                current = None
            if current and re.fullmatch(re.escape(expected_version) + r"\.repair\.[0-9a-f]{32}", current):
                version = current

        def validate(slot: Path) -> None:
            repair_hint = "; select a distinct repair generation"
            unreusable = "application declaration is not reusable" + repair_hint
            if global_bin is not None:
                require_publication_selection(slot / "install.py")
            try:
                installed = _read(slot / "application.json")
            except (FileNotFoundError, ValueError, UnicodeError) as error:
                raise engine.ContentRepairRequired(unreusable) from error
            if installed != declaration:
                try:
                    _validate_application(installed)
                except ValueError as error:
                    raise engine.ContentRepairRequired(unreusable) from error
                if (
                    "runtime_scope" in declaration
                    and "runtime_scope" not in installed
                    and {k: v for k, v in declaration.items() if k != "runtime_scope"} == installed
                ):
                    raise engine.ContentRepairRequired("application declaration gained runtime_scope" + repair_hint)
                if (
                    component == "agent-containers"
                    and declaration.get("name") == component
                    and declaration.get("start") == []
                    and installed.get("start") == ["__source-start"]
                    and {**installed, "start": []} == declaration
                ):
                    raise engine.ContentRepairRequired("agent-containers removed its no-op start callback" + repair_hint)
                raise _ApplicationDeclarationConflict("application declaration differs from its completed slot" + repair_hint)

        candidate_options: dict[str, object] = {"health_module": health_module}
        if component == "agent-worktrees":
            identity = selection["identity"]["runtime_source"]
            candidate_options.update(
                health_module="agent_worktrees.runtime_candidate",
                health_callable="verify_runtime_candidate",
                construction_callable="agent_worktrees.runtime_candidate:prepare_runtime_candidate",
                construction_data={
                    "version": identity["package_version"], "commit": identity["source_commit"],
                    "branch": "source", "source": "source:" + identity["source_commit"],
                    "deployment_source": json.dumps(identity),
                },
            )
        with ExitStack() as retained:
            for attempt in range(2):
                existing = os.path.lexists(root / "versions" / version)
                try:
                    candidate = retained.enter_context(engine.numbered_candidate(
                        root, version, plugin=selected.payload, uv=uv, base_python=base_python,
                        **candidate_options, extras=tuple(selection["extras"]),
                        local_packages=tuple(selection["local_packages"]), wheel_inputs=inputs,
                        application=application, process_retention=True, reuse_generations=False,
                        expected_source_identity=selection["identity"], validate_candidate=validate,
                        diagnostics=_has_diagnostics(selected.payload),
                        **_closed_kw(selected.closed_wheel_source),
                        **({"short_application_slot": True} if short_stage else {}),
                    ))
                except (engine.ContentRepairRequired, engine.HealthRepairRequired) as error:
                    if (
                        isinstance(error, _ApplicationDeclarationConflict)
                        or short_stage or repair or attempt or not existing
                    ):
                        raise
                    inputs.verify()
                    if _read(application / "application.json") != declaration:
                        raise ValueError("prepared application changed before repair construction")
                    version = expected_version + ".repair." + uuid.uuid4().hex
                else:
                    break
            if candidate.payload_hash != expected_hash:
                raise ValueError("application candidate differs from its admitted construction inputs")
            inputs.verify()
            if _read(application / "application.json") != declaration:
                raise ValueError("prepared application declaration changed during construction")
            validate(candidate.slot)
            if short_stage:
                return {"state": "staged", "slot": str(candidate.slot), "version": version}
            if candidate.reused and not repair and not arguments and not declaration.get("setup") and not declaration.get("start"):
                from runtime_application_install import _publication_current

                if _publication_current(candidate.slot, declaration, global_bin=global_bin):
                    inputs.verify()
                    validate(candidate.slot)
                    return {"state": "installed", "slot": str(candidate.slot)}
            extend = getattr(inputs, "extend_retention", None)
            if callable(extend):
                extend(time.monotonic() + install_timeout + 60)
            frozen = engine.FrozenInputs(
                candidate.frozen_plugin, engine._package_roots(
                    candidate.frozen_plugin, **({"closed_wheels": True} if selected.closed_wheel_source else {}),
                ),
                candidate.payload_hash, wheel_inputs=inputs, closed_wheel_source=selected.closed_wheel_source,
                diagnostics=_has_diagnostics(candidate.frozen_plugin),
            )
            python = candidate.slot / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            command = [str(candidate.slot / "install.py"), *(["--global-bin", str(global_bin)] if global_bin is not None else []), "--", *arguments]
            cwd = candidate.slot
            if os.name == "nt":
                command = [
                    "-c", f"import os,runpy,sys\nos.chdir({engine._native_retained_path(candidate.slot)!r})\nrunpy.run_path(sys.argv.pop(1), run_name='__main__')",
                    *command,
                ]
                cwd = Path(candidate.slot.anchor)
            engine._child(
                [str(engine._native_retained_path(python)), "-I", "-X", "utf8", "-B", *command],
                inputs=frozen, descriptor=candidate.descriptor, timeout=install_timeout,
                cwd=cwd, candidate=candidate.slot, allow_breakaway=True, isolate_wheel_deadline=True,
            )
            inputs.verify()
            if _read(candidate.slot / "install-success.json") != {"state": "installed", "version": candidate.slot.name}:
                raise RuntimeError("application owner did not publish its installation result")
            return {"state": "installed", "slot": str(candidate.slot)}


_DEFAULT_INSTALL_APPLICATION = install_application


def _select_native(selected: ProjectSource, inputs: WheelInstallInputs) -> dict[str, Any]:
    if native_selection is _DEFAULT_NATIVE_SELECTION:
        return _native_selection_facts(selected, inputs, verified=True, reuse_source_fingerprint=True)[0]
    return native_selection(selected, inputs, verified=True)


def native_session(
    snapshot: Path, component: str, payload: Path, root: Path, *,
    uv: Path, base_python: Path, health_module: str,
    expected_version: str, expected_hash: str, repair: bool = False,
    health_callable: str | None = None,
    selected: ProjectSource | None = None,
) -> int:
    """Retain a completed wheel candidate while its native owner settles setup."""
    with project_inputs(snapshot, component, selected=selected) as (selected, inputs):
        if not _verify_invocation_payload(payload, selected, component):
            raise ValueError("invocation payload differs from selected installation source")
        return _native_candidate_session(
            selected.payload, root, inputs, _select_native(selected, inputs),
            uv=uv, base_python=base_python, health_module=health_module,
            health_callable=health_callable,
            expected_version=expected_version, expected_hash=expected_hash, repair=repair,
            application=_member(snapshot, selected.project["application"])
            if "application" in selected.project else None,
            **_closed_kw(selected.closed_wheel_source),
        )


_DEFAULT_NATIVE_SESSION = native_session


def _native_candidate_session(
    payload: Path, root: Path, inputs: WheelInstallInputs, selection: dict[str, Any], *,
    uv: Path, base_python: Path, health_module: str, expected_version: str, expected_hash: str,
    repair: bool = False, application: Path | None = None,
    nested_environment: bool = False,
    closed_wheel_source: bool = False,
    health_callable: str | None = None,
) -> int:
    if base_python.resolve(strict=True) != Path(sys.executable).resolve(strict=True):
        raise ValueError("native construction must use its selected base interpreter")
    if not _MOD_RE.fullmatch(health_module):
        raise ValueError("native construction requires an ordinary application module")
    if health_callable is not None and not re.fullmatch(r"[A-Za-z_]\w*", health_callable):
        raise ValueError("native construction requires an ordinary health callable")
    if selection["payload_hash"] != expected_hash or selection["runtime_version"] != expected_version:
        raise ValueError("native source/profile selection changed before construction")
    version = expected_version + (".repair." + uuid.uuid4().hex if repair else "")
    with engine.numbered_candidate(
        root, version, plugin=payload, uv=uv, base_python=base_python,
        health_module=health_module, health_callable=health_callable,
        extras=tuple(selection["extras"]),
        local_packages=tuple(selection["local_packages"]), wheel_inputs=inputs,
        application=application, process_retention=True, reuse_generations=False,
        nested_environment=nested_environment,
        **_closed_kw(closed_wheel_source),
        expected_source_identity=selection["identity"],
    ) as candidate:
        if candidate.payload_hash != expected_hash:
            raise ValueError("native candidate differs from its admitted construction inputs")
        print(json.dumps({
            "admission": "reuse", "version": candidate.slot.name,
            "payload_hash": candidate.payload_hash, "reused": candidate.reused,
        }), flush=True)
        for line in sys.stdin:
            if len(line) > 4096:
                raise ValueError("native construction command exceeds its protocol bound")
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("native construction command must be an object")
            command = request.get("command")
            if command == "complete":
                if request.get("payload_hash") != candidate.payload_hash or request.get("retain_helpers", False) is not True:
                    raise ValueError("native completion differs from its retained candidate")
                inputs.verify()
                print('{"complete": true}', flush=True)
            elif command == "settled":
                print('{"settled": true}', flush=True)
                return 0
            elif command == "abort":
                print('{"aborted": true, "candidate_retained": true}', flush=True)
                return 1
            else:
                raise ValueError("unsupported native construction command")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    source = parser.add_mutually_exclusive_group()
    for flag in ("--install-source", "--wheel-profile"):
        source.add_argument(flag, type=Path)
    parser.add_argument("--component", required=True)
    mode = parser.add_mutually_exclusive_group()
    for flag in ("--native-inputs", "--native-session", "--install-application", "--native-current"):
        mode.add_argument(flag, action="store_true")
    mode.add_argument("--stage-short-application", action="store_true",
                      help="Explicitly stage an unpublished short application candidate")
    for flag in ("--wheel-directory", "--payload", "--root", "--uv", "--base-python", "--global-bin"):
        parser.add_argument(flag, type=Path)
    for flag in ("--health-module", "--health-callable", "--expected-runtime-version", "--expected-payload-hash"):
        parser.add_argument(flag)
    for flag in ("--repair", "--nested-environment"):
        parser.add_argument(flag, action="store_true")
    parser.add_argument("arguments", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    for name, value in (
        ("global-bin", args.global_bin is not None and not args.install_application),
        ("health-callable", args.health_callable is not None and not args.native_session),
    ):
        if value:
            parser.error(f"--{name} requires --{'install-application' if name == 'global-bin' else 'native-session'}")
    if args.arguments and (not args.install_application or args.arguments[0] != "--"):
        parser.error("application arguments require --install-application and a -- separator")
    if args.nested_environment and not (args.wheel_profile is not None and args.native_session):
        parser.error("--nested-environment requires a closed-wheel native construction session")
    construction = (
        args.root, args.uv, args.base_python, args.health_module,
        args.expected_runtime_version, args.expected_payload_hash,
    )
    if args.native_current:
        if (
            args.root is None or args.payload is None
            or any(v is not None for v in (args.install_source, args.wheel_profile, args.wheel_directory, *construction[1:]))
            or args.repair
        ):
            parser.error("native readiness requires only root, payload and component")
        return 0 if native_current(args.root, args.payload, args.component) else 1
    if args.install_source is None and args.wheel_profile is None:
        parser.error("select an installation source or closed-wheel profile")
    common_kwargs: dict[str, Any] = {
        "uv": args.uv, "base_python": args.base_python, "health_module": args.health_module,
        "expected_version": args.expected_runtime_version, "expected_hash": args.expected_payload_hash, "repair": args.repair,
    }
    if args.wheel_profile is not None:
        if args.wheel_directory is None or args.payload is None:
            parser.error("closed wheels require a profile, wheel directory and payload")
        if args.native_session:
            if any(v is None for v in construction):
                parser.error("native construction requires root, uv, base Python, module and selection")
        elif not args.native_inputs or any(v is not None for v in construction) or args.repair:
            parser.error("closed wheels require --native-inputs or --native-session")
        with wheel_inputs(args.wheel_profile, args.wheel_directory, read_only=args.native_inputs) as inputs:
            selection = wheel_selection(args.payload, args.component, inputs, verified=True)
            if args.native_inputs:
                print(_compact_json(selection))
                return 0
            return _native_candidate_session(
                args.payload, args.root, inputs, selection, **common_kwargs,
                health_callable=args.health_callable, nested_environment=args.nested_environment,
            )
    if args.wheel_directory is not None:
        parser.error("--wheel-directory requires --wheel-profile")
    if args.native_session or args.install_application or args.stage_short_application:
        if args.payload is None or any(v is None for v in construction):
            parser.error("construction requires payload, root, uv, base Python, module and selection")
    elif any(v is not None for v in construction) or args.repair:
        parser.error("construction arguments require a native or application construction mode")
    capture = bool(args.native_inputs or args.install_application or args.stage_short_application or args.native_session)
    selected = _select_with_fingerprint(args.install_source, args.component, capture)
    if args.payload is not None and not _verify_invocation_payload(args.payload, selected, args.component):
        parser.error("invocation payload differs from selected installation source")
    if args.install_application or args.stage_short_application:
        kw: dict[str, Any] = {**common_kwargs, "arguments": tuple(args.arguments[1:])}
        if args.stage_short_application:
            kw["short_stage"] = True
        if install_application is _DEFAULT_INSTALL_APPLICATION:
            kw["selected"] = selected
        if args.global_bin is not None:
            kw["global_bin"] = args.global_bin
        print(json.dumps(install_application(args.install_source, args.component, args.payload, args.root, **kw), sort_keys=True))
        return 0
    if args.native_session:
        kw = {**common_kwargs, "health_callable": args.health_callable}
        if native_session is _DEFAULT_NATIVE_SESSION:
            kw["selected"] = selected
        return native_session(args.install_source, args.component, args.payload, args.root, **kw)
    if args.native_inputs:
        with project_inputs(args.install_source, args.component, selected=selected, read_only=True) as (selected, inputs):
            print(_compact_json(_select_native(selected, inputs)))
        return 0
    print(json.dumps({"identity": sources.manifest_fields(selected.identity), "source_descriptor": selected.source_descriptor}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
