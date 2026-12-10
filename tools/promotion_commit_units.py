"""Commit-bound unit evidence for a Dev commit without a checked-in unit manifest.

The reviewed test directory is the selection, the files the run read are the
closure, and the clean commit (Dev SHA or candidate tree) binds their bytes.
Nothing here stores or emits a per-file digest of the checkout.
"""
from __future__ import annotations

import hashlib
import math
import os
import stat
from collections.abc import Callable, Collection, Iterable, Mapping
from pathlib import Path
from typing import Any

from promotion_unit_contract import (
    BUILD_SOURCE_DATA, UnitEvidenceError, bounded_bytes,
    manifest_digest, source_sha, verify_observations,
)

LEGACY_MANIFEST = "tools/promotion-unit-manifest.json"
PACKET_DIRECTORY = "tools/promotion_unit_tests"
PROFILE = "copilot-extensions.promotion-derived-units/v1"
CANDIDATE_PROFILE = "copilot-extensions.promotion-derived-candidate-units/v1"
MAX_SECONDS = 300
PACKET_FILES = ("unit-manifest.json", "unit-proof.json", "coverage.json")
# Derived coverage measures every module the run executes, not a reviewed
# subset, so its line contexts outgrow the listed packet's file bound.
MAX_DERIVED_FILE_BYTES = 384 * 1024 * 1024
MAX_DERIVED_PACKET_BYTES = len(PACKET_FILES) * MAX_DERIVED_FILE_BYTES
PROOF_FIELDS = frozenset({
    "profile", "source_sha", "manifest_sha256", "elapsed_seconds", "collected",
    "reports", "effects", "imported_sources", "coverage_file", "coverage_sha256",
})
RELEASE_HELPERS = "tools/promotion_release_helpers.py"

Git = Callable[..., str]
Manifest = dict[str, Any]


def manifest_absent(root: Path) -> bool:
    """Derived evidence applies only to a commit that carries no unit manifest."""
    return not os.path.lexists(root / LEGACY_MANIFEST)


def canonical_path(value: object) -> str:
    """Any committed file a run may read, not only Python or listed build data."""
    if (
        not isinstance(value, str) or not value or "\\" in value or ":" in value
        or value.startswith("/") or any(ord(char) < 32 or ord(char) == 127 for char in value)
        or any(part.casefold() in ("", ".", "..", ".git") for part in value.split("/"))
    ):
        raise UnitEvidenceError(f"unit read is not a canonical repository path: {value!r}")
    return value


def _regular(root: Path, name: str) -> Path:
    canonical_path(name)
    path = root
    for part in name.split("/"):
        path /= part
        if path.is_symlink():
            raise UnitEvidenceError(f"indirect unit input refused: {name}")
    if not path.is_file() or not stat.S_ISREG(path.stat().st_mode):
        raise UnitEvidenceError(f"unit input is not a regular checkout file: {name}")
    return path


def selected_test_files(root: Path) -> list[str]:
    """Every regular test_*.py directly in the reviewed packet directory."""
    directory = root / PACKET_DIRECTORY
    if directory.is_symlink() or not directory.is_dir():
        raise UnitEvidenceError("the unit packet directory is missing or indirect")
    names = sorted(
        f"{PACKET_DIRECTORY}/{entry.name}" for entry in directory.iterdir()
        if entry.name.startswith("test_") and entry.name.endswith(".py")
    )
    for name in names:
        _regular(root, name)
    if not names:
        raise UnitEvidenceError("the unit packet directory selects no test files")
    return names


def checkout_identity(root: Path, git: Git) -> tuple[str, str, frozenset[str]]:
    """Return HEAD, its tree and tracked paths of a clean checkout."""
    if git(root, "status", "--porcelain", "--untracked-files=no"):
        raise UnitEvidenceError("derived unit evidence requires a clean checkout")
    head = source_sha(git(root, "rev-parse", "HEAD"))
    tree = source_sha(git(root, "rev-parse", "HEAD^{tree}"))
    tracked = frozenset(name for name in git(root, "ls-files", "-z").split("\0") if name)
    return head, tree, tracked


def verify_reads(
    root: Path, names: Iterable[str], *, tracked: Collection[str],
    released: Callable[[str], bool] | None = None,
) -> list[str]:
    """Admit the observed closure by policy: tracked, regular and released."""
    result = sorted(set(names))
    if len({name.casefold() for name in result}) != len(result):
        raise UnitEvidenceError("unit reads contain case-equivalent aliases")
    refused = []
    for name in result:
        try:
            _regular(root, name)
        except UnitEvidenceError:
            refused.append(name)
            continue
        if name not in tracked or (released is not None and not released(name)):
            refused.append(name)
    if refused:
        raise UnitEvidenceError(
            "unit run read files that are untracked, indirect or not released: " + ", ".join(refused),
        )
    return result


def _uv_routes(development_root: Path, candidate_root: Path) -> list[tuple[str, str]]:
    """(candidate prefix, Dev prefix) for each composed uv path dependency."""
    import sys

    if sys.version_info >= (3, 11):
        import tomllib
    else:  # pragma: no cover - Python 3.10 runners
        import tomli as tomllib

    def sources(project: Path) -> dict[str, Any]:
        table = tomllib.loads(project.read_text(encoding="utf-8")).get("tool", {}).get("uv", {}).get("sources", {})
        return table if isinstance(table, dict) else {}

    development, candidate = development_root.resolve(), candidate_root.resolve()
    routes: dict[str, str] = {}
    projects = list(candidate_root.glob("plugins/*/pyproject.toml"))
    projects += list(candidate_root.glob("*/pyproject.toml"))
    projects += list(candidate_root.glob("services/*/pyproject.toml"))
    # (Dev project directory, candidate project directory, materialized library)
    pending = [
        (development_root / project.parent.relative_to(candidate_root), project.parent, False)
        for project in projects
    ]
    visited: set[Path] = set()
    while pending:
        original_directory, project_directory, library = pending.pop()
        if project_directory.resolve() in visited:
            continue
        visited.add(project_directory.resolve())
        original, project = original_directory / "pyproject.toml", project_directory / "pyproject.toml"
        if (
            not original.is_file() or not project.is_file()
            or original.is_symlink() or project.is_symlink()
        ):
            continue
        before, after = sources(original), sources(project)
        for dependency, spec in before.items():
            composed = after.get(dependency)
            if not isinstance(spec, dict) or not isinstance(composed, dict):
                continue
            src, dst = spec.get("path"), composed.get("path")
            if not isinstance(src, str) or not isinstance(dst, str):
                continue
            source = (original_directory / src).resolve()
            destination = (project_directory / dst).resolve()
            if library:
                # A materialized library's own sibling dependency is copied beside it,
                # usually with its "../<library>" path unchanged.
                if (
                    source.parent != original_directory.resolve().parent
                    or destination.parent != project_directory.resolve().parent
                ):
                    continue
            elif not dst.startswith("libs/"):
                continue
            if not source.is_relative_to(development) or not destination.is_relative_to(candidate):
                raise UnitEvidenceError("vendor admission escapes the composition roots")
            prefix = destination.relative_to(candidate).as_posix() + "/"
            origin = source.relative_to(development).as_posix() + "/"
            if routes.setdefault(prefix, origin) != origin:
                raise UnitEvidenceError("composed library has conflicting Dev origins: " + prefix)
            pending.append((source, destination, True))
    return list(routes.items())


def _installer_engine_origin(development_root: Path, candidate_root: Path, copy: str) -> str | None:
    import installer_engine_ref

    if copy not in BUILD_SOURCE_DATA or not copy.startswith("plugins/") or "/scripts/installer-engine." not in copy:
        return None
    consumer, _, filename = copy.rpartition("/scripts/")
    ext = filename.rpartition(".")[2]
    origin = "libs/installer-engine/" + filename
    script = consumer + "/scripts/install." + ext
    original_consumer, composed_consumer = development_root / consumer, candidate_root / consumer
    before_ref = installer_engine_ref.find_engine_ref(development_root / script, ext)
    after_ref = installer_engine_ref.find_engine_ref(candidate_root / script, ext)
    if (
        original_consumer.name not in installer_engine_ref.ADOPTERS
        or before_ref is None or after_ref is None
        or not installer_engine_ref.is_canonical_ref(before_ref, original_consumer, repo_root=development_root)
        or not installer_engine_ref.is_local_ref(after_ref, composed_consumer)
    ):
        raise UnitEvidenceError("installer-engine data has no declared materialization route")
    return origin


def candidate_origins(
    development_root: Path, candidate_root: Path, names: Iterable[str],
) -> dict[str, str]:
    """Map each candidate path read to its Dev origin; Python copies equal their origin.

    Python must come from Dev. Composition rewrites some copied data (a vendored
    library's pyproject.toml, for example), and data that only composition
    generates (packaged assets) has no Dev path and maps to itself. The candidate
    tree binds those bytes and candidate validation covers how they were composed.
    """
    routes = _uv_routes(development_root, candidate_root)
    origins = {}
    for name in sorted(set(names)):
        origin = next(
            (source + name.removeprefix(destination) for destination, source in routes
             if name.startswith(destination)),
            None,
        ) or _installer_engine_origin(development_root, candidate_root, name) or name
        if origin == name and not name.endswith(".py") and not os.path.lexists(development_root / name):
            _regular(candidate_root, name)
            origins[name] = name
            continue
        _regular(development_root, origin)
        if origin != name and name.endswith(".py") and (
            _regular(candidate_root, name).read_bytes() != _regular(candidate_root, origin).read_bytes()
        ):
            raise UnitEvidenceError(f"vendored unit input differs from its composed canonical origin: {name}")
        origins[name] = origin
    return origins


def _canonical_list(value: object, label: str) -> list[str]:
    if (
        not isinstance(value, list) or any(not isinstance(item, str) for item in value)
        or value != sorted(set(value))
    ):
        raise UnitEvidenceError(f"{label} must be a sorted list of unique paths")
    for item in value:
        canonical_path(item)
    return value


def admit_manifest(data: object) -> Manifest:
    """Validate the derived packet manifest a run emitted."""
    candidate = isinstance(data, dict) and data.get("profile") == CANDIDATE_PROFILE
    fields = {"profile", "nodes", "sources", "coverage_targets", "max_seconds"} | (
        {"composition"} if candidate else set()
    )
    if not isinstance(data, dict) or set(data) != fields or data["profile"] not in (PROFILE, CANDIDATE_PROFILE):
        raise UnitEvidenceError("invalid derived unit manifest fields")
    if type(data["max_seconds"]) is not int or data["max_seconds"] != MAX_SECONDS:
        raise UnitEvidenceError(f"the entire unit packet must fit within {MAX_SECONDS} seconds")
    sources = _canonical_list(data["sources"], "sources")
    targets = _canonical_list(data["coverage_targets"], "coverage targets")
    nodes = data["nodes"]
    if (
        not isinstance(nodes, list) or not nodes or any(not isinstance(node, str) for node in nodes)
        or len(nodes) != len(set(nodes)) or not sources
        or len({name.casefold() for name in sources}) != len(sources)
    ):
        raise UnitEvidenceError("derived unit nodes and sources must be explicit")
    admitted = set(sources)
    for node in nodes:
        path, separator, case = node.partition("::")
        if (
            not separator or not case or any(ord(char) < 32 or ord(char) == 127 for char in node)
            or path.rpartition("/")[0] != PACKET_DIRECTORY
            or not path.rpartition("/")[2].startswith("test_") or not path.endswith(".py")
            or path not in admitted
        ):
            raise UnitEvidenceError(f"node is outside the reviewed unit directory: {node}")
    for path in targets:
        if path not in admitted or path.startswith(PACKET_DIRECTORY + "/") or not path.endswith(".py"):
            raise UnitEvidenceError(f"coverage target is not read production source: {path}")
    if candidate:
        composition = data["composition"]
        if not isinstance(composition, dict) or set(composition) != {"dev_sha", "candidate_tree", "origins"}:
            raise UnitEvidenceError("invalid derived candidate composition")
        source_sha(composition["dev_sha"])
        source_sha(composition["candidate_tree"])
        origins = composition["origins"]
        if not isinstance(origins, dict) or set(origins) != admitted:
            raise UnitEvidenceError("derived candidate origins are incomplete")
        for origin in origins.values():
            canonical_path(origin)
    return data


def build_manifest(
    *, nodes: list[str], sources: Iterable[str], coverage_targets: Iterable[str],
    dev_sha: str | None = None, candidate_tree: str | None = None,
    origins: Mapping[str, str] | None = None,
) -> Manifest:
    """Record what one run selected, read and measured; no byte digests."""
    data: Manifest = {
        "profile": PROFILE, "nodes": list(nodes), "sources": sorted(set(sources)),
        "coverage_targets": sorted(set(coverage_targets)), "max_seconds": MAX_SECONDS,
    }
    if (dev_sha is None) != (candidate_tree is None) or (dev_sha is None) != (origins is None):
        raise UnitEvidenceError("candidate evidence requires the Dev SHA, candidate tree and origins")
    if dev_sha is not None and candidate_tree is not None and origins is not None:
        data["profile"] = CANDIDATE_PROFILE
        data["composition"] = {
            "dev_sha": dev_sha, "candidate_tree": candidate_tree, "origins": dict(sorted(origins.items())),
        }
    return admit_manifest(data)


def verify_selection(manifest: Manifest, root: Path) -> None:
    """Every reviewed test file contributes a node, and nothing else does."""
    selected = set(selected_test_files(root))
    observed = {node.partition("::")[0] for node in manifest["nodes"]}
    if observed != selected:
        raise UnitEvidenceError(
            "unit nodes differ from the reviewed test directory; collected nothing from: "
            + ", ".join(sorted(selected - observed)) + "; unexpected: " + ", ".join(sorted(observed - selected)),
        )


def _packet_bytes(directory: Path, name: str) -> bytes:
    """Read one regular, bounded packet file without decoding it."""
    path = directory / name
    try:
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_DERIVED_FILE_BYTES:
            raise UnitEvidenceError(f"packet file must be regular, unlinked and bounded: {name}")
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
                raise UnitEvidenceError(f"packet file changed during opening: {name}")
            raw = bounded_bytes(stream, MAX_DERIVED_FILE_BYTES)
    except OSError as error:
        raise UnitEvidenceError(f"cannot read packet file {name}: {error}") from error
    if len(raw) > MAX_DERIVED_FILE_BYTES:
        raise UnitEvidenceError(f"packet file exceeds its size limit: {name}")
    return raw


def _read_packet_file(directory: Path, name: str) -> tuple[bytes, dict[str, Any]]:
    from promotion_unit_contract import decode_json

    raw = _packet_bytes(directory, name)
    try:
        data = decode_json(raw, finite=True)
    except ValueError as error:
        raise UnitEvidenceError(f"invalid packet JSON in {name}: {error}") from error
    if not isinstance(data, dict):
        raise UnitEvidenceError(f"packet JSON must contain an object: {name}")
    return raw, data


def _string_list(value: object, label: str) -> list[str]:
    if (
        not isinstance(value, list) or any(not isinstance(item, str) for item in value)
        or len(value) != len(set(value))
    ):
        raise UnitEvidenceError(f"{label} must be a list of unique strings")
    return value


def verify_helper_contract(
    root: Path, manifest: Manifest, coverage: Mapping[str, Any], *,
    development_root: Path | None = None, controllers: tuple[str, ...] = (),
) -> None:
    """Release helpers were read and their decisions executed by a unit call."""
    from promotion_release_helpers import verify_helper_coverage

    verify_helper_coverage(
        root, manifest, dict(coverage), development_root=development_root, controllers=controllers,
    )


def verify_packet(
    directory: Path, *, source_sha_value: str, source_root: Path,
    development_root: Path | None = None, candidate_tree: str | None = None,
    controllers: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Verify one derived packet against the checkouts it claims to describe."""
    from promotion_unit_packet import _verify_coverage

    source_sha(source_sha_value)
    try:
        if (
            directory.is_symlink() or not directory.is_dir()
            or {p.name for p in directory.iterdir()} != set(PACKET_FILES)
        ):
            raise UnitEvidenceError("unit packet must contain exactly the three declared files")
    except OSError as error:
        raise UnitEvidenceError(f"cannot inspect unit packet: {error}") from error
    manifest_raw, raw_manifest = _read_packet_file(directory, "unit-manifest.json")
    proof_raw, proof = _read_packet_file(directory, "unit-proof.json")
    coverage_raw, coverage = _read_packet_file(directory, "coverage.json")
    manifest = admit_manifest(raw_manifest)
    candidate = development_root is not None
    if (manifest["profile"] == CANDIDATE_PROFILE) != candidate or candidate != (candidate_tree is not None):
        raise UnitEvidenceError("derived packet profile differs from the qualifying checkouts")
    digest = manifest_digest(manifest)
    coverage_digest = hashlib.sha256(coverage_raw).hexdigest()
    if (
        set(proof) != PROOF_FIELDS or proof["profile"] != manifest["profile"]
        or proof["source_sha"] != source_sha_value or proof["manifest_sha256"] != digest
        or proof["coverage_file"] != "coverage.json" or proof["coverage_sha256"] != coverage_digest
    ):
        raise UnitEvidenceError("unit proof identity or byte binding differs from expectation")
    elapsed = proof["elapsed_seconds"]
    if type(elapsed) is not float or not math.isfinite(elapsed):
        raise UnitEvidenceError("elapsed_seconds must be a finite float")
    collected = _string_list(proof["collected"], "collected unit nodes")
    effects = _string_list(proof["effects"], "unit effects")
    imports = _string_list(proof["imported_sources"], "imported sources")
    if not isinstance(proof["reports"], list):
        raise UnitEvidenceError("unit phase reports must be a list")
    if not set(imports) <= set(manifest["sources"]):
        raise UnitEvidenceError("unit packet imported a file it did not record as read")
    if not {node.partition("::")[0] for node in manifest["nodes"]} <= set(imports):
        raise UnitEvidenceError("unit packet did not observe every selected test module")
    verify_observations(manifest["nodes"], collected, proof["reports"], effects, elapsed, MAX_SECONDS)
    _verify_coverage(coverage, manifest)
    verify_selection(manifest, source_root)
    for name in manifest["sources"]:
        _regular(source_root, name)
    # Extra controllers (Main's active one) run helpers this checkout may not reference.
    if controllers or (source_root / RELEASE_HELPERS).exists():
        verify_helper_contract(
            source_root, manifest, coverage, development_root=development_root, controllers=controllers,
        )
    if development_root is not None:
        from promotion_development_map import project_coverage, validate_projection, verify_mapping

        composition = manifest["composition"]
        if composition["dev_sha"] != source_sha_value or composition["candidate_tree"] != candidate_tree:
            raise UnitEvidenceError("derived candidate packet has a different Dev or candidate anchor")
        if composition["origins"] != candidate_origins(development_root, source_root, manifest["sources"]):
            raise UnitEvidenceError("derived candidate origins differ from the composition routes")
        origins = {name: composition["origins"][name] for name in coverage["files"]}
        try:
            mapping = verify_mapping(
                coverage.get("development_mapping"), dev_sha=source_sha_value, candidate_tree=candidate_tree,
                sources={origin: _regular(development_root, origin).read_bytes() for origin in set(origins.values())},
                candidate_sources={name: _regular(source_root, name).read_bytes() for name in origins},
                origins=origins,
            )
            raw = {key: value for key, value in coverage.items()
                   if key not in ("development_mapping", "development_projection")}
            if "development_projection" in coverage:
                projection = project_coverage(raw, mapping)
            else:
                validate_projection(raw, mapping)
                projection = None
        except ValueError as error:
            raise UnitEvidenceError(f"development coverage mapping is invalid: {error}") from error
        if projection is not None and coverage["development_projection"] != projection:
            raise UnitEvidenceError("development coverage projection differs from verified raw hits")
    raw_digests = {
        "manifest_file_sha256": hashlib.sha256(manifest_raw).hexdigest(),
        "proof_sha256": hashlib.sha256(proof_raw).hexdigest(),
        "coverage_sha256": coverage_digest,
    }
    return {
        "profile": manifest["profile"], "source_sha": source_sha_value, "manifest_sha256": digest,
        **raw_digests, "packet_sha256": manifest_digest(raw_digests), "manifest": manifest, "proof": proof,
    }


def packet_binding(
    directory: Path, *, dev_root: Path, candidate_root: Path, dev_sha: str, candidate_tree: str,
) -> tuple[dict[str, Any], str]:
    """Qualifier binding for a derived candidate packet: (receipt fields, inputs digest)."""
    if not manifest_absent(dev_root) or not manifest_absent(candidate_root):
        raise UnitEvidenceError("derived unit evidence requires Dev and candidate without a unit manifest")
    if set(selected_test_files(dev_root)) != set(selected_test_files(candidate_root)):
        raise UnitEvidenceError("the candidate does not keep the reviewed Dev test directory")

    def snapshot() -> dict[str, bytes]:
        return {name: _packet_bytes(directory, name) for name in PACKET_FILES}

    before = snapshot()
    verified = verify_packet(
        directory, source_sha_value=dev_sha, source_root=candidate_root,
        development_root=dev_root, candidate_tree=candidate_tree,
    )
    if snapshot() != before:
        raise UnitEvidenceError("unit packet changed during verification")
    files = {name: hashlib.sha256(raw).hexdigest() for name, raw in before.items()}
    if (
        files["unit-manifest.json"] != verified["manifest_file_sha256"]
        or files["unit-proof.json"] != verified["proof_sha256"]
        or files["coverage.json"] != verified["coverage_sha256"]
    ):
        raise UnitEvidenceError("validated unit packet bindings are inconsistent")
    manifest = verified["manifest"]
    inputs = manifest_digest({
        "dev_sha": dev_sha, "candidate_tree": candidate_tree, "sources": manifest["sources"],
    })
    return {
        "unit_profile": verified["profile"], "unit_manifest_digest": verified["manifest_sha256"],
        "packet_files": files, "packet_digest": verified["packet_sha256"],
    }, inputs
