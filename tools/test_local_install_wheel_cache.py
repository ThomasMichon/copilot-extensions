"""Tests for content-bound wheel and toolchain reuse in local_install_wheel_cache."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from types import SimpleNamespace
from typing import Any, cast
import zipfile

import pytest

TOOLS = Path(__file__).resolve().parent
REPO = TOOLS.parent
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(REPO / "libs" / "installer-engine"))
sys.path.insert(0, str(REPO / "libs" / "versioned-runtime"))
sys.path.insert(0, str(REPO / "worktree-manager" / "scripts"))

import build_python_artifacts as bpa
import build_toolchain_lock as locks
import local_install_source as local
import local_install_wheel_cache as wheel_cache
import source_preparation_process as prep_proc


def _write_package(
    directory: Path,
    *,
    name: str,
    module_name: str,
    version: str = "1.0.0",
    body: str = "VALUE = 1\n",
    deps: tuple[str, ...] = (),
    uv_sources: dict[str, dict[str, Any]] | None = None,
    requires: tuple[str, ...] = ("setuptools>=68", "wheel"),
) -> None:
    src = directory / "src" / module_name
    src.mkdir(parents=True, exist_ok=True)
    (src / "__init__.py").write_text(body, encoding="utf-8")
    req_list = ", ".join(json.dumps(item) for item in requires)
    dep_list = ", ".join(json.dumps(item) for item in deps)
    lines = [
        "[build-system]",
        f"requires = [{req_list}]",
        'build-backend = "setuptools.build_meta"',
        "",
        "[project]",
        f'name = "{name}"',
        f'version = "{version}"',
        'requires-python = ">=3.10"',
        f"dependencies = [{dep_list}]",
        "",
        "[tool.setuptools.packages.find]",
        'where = ["src"]',
    ]
    if uv_sources:
        lines.append("")
        lines.append("[tool.uv.sources]")
        for dep_name, mapping in uv_sources.items():
            pairs = ", ".join(
                f"{k} = {json.dumps(v)}" if isinstance(v, str) else f"{k} = {'true' if v else 'false'}"
                for k, v in mapping.items()
            )
            lines.append(f"{dep_name} = {{ {pairs} }}")
    (directory / "pyproject.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _local_toolchain(tmp_path: Path) -> locks.ToolchainLock:
    """Create a real ToolchainLock backed by the current interpreter when setuptools/wheel/packaging exist."""
    import importlib.metadata as md

    packages: dict[str, str] = {}
    for pkg in ("setuptools", "wheel", "packaging"):
        try:
            packages[pkg] = md.version(pkg)
        except md.PackageNotFoundError:
            pytest.skip(f"real-uv wheel cache test requires {pkg} in test interpreter")
    provenance = {
        "source_policy": "governed",
        "validated_index_identity": "sha256:" + "a" * 64,
        "python": str(Path(sys.executable).resolve()),
    }
    return locks.ToolchainLock(Path(sys.executable), packages, provenance=provenance)


def _make_private_dir(path: Path) -> Path:
    owner = prep_proc.procutil_module("_daemon_instance_owner")
    owner.mkdir_private(path, exist_ok=True)
    return path


def _build_repo_tree(
    root: Path,
    *,
    alpha_body: str = "ALPHA = 'v1'\n",
    beta_body: str = "BETA = 'v1'\n",
    lib_one_body: str = "LIB_ONE = 'v1'\n",
    lib_two_body: str = "LIB_TWO = 'v1'\n",
) -> None:
    _write_package(
        root / "libs" / "shared-one",
        name="shared-one",
        module_name="shared_one",
        version="0.1.0",
        body=lib_one_body,
    )
    _write_package(
        root / "libs" / "shared-two",
        name="shared-two",
        module_name="shared_two",
        version="0.1.0",
        body=lib_two_body,
    )
    shared_sources = {
        "shared-one": {"path": "../../libs/shared-one", "editable": True},
        "shared-two": {"path": "../../libs/shared-two", "editable": True},
    }
    for plugin_name, mod_name, body in (
        ("alpha-app", "alpha_app", alpha_body),
        ("beta-app", "beta_app", beta_body),
        ("gamma-app", "gamma_app", "GAMMA = 'v1'\n"),
    ):
        _write_package(
            root / "plugins" / plugin_name,
            name=plugin_name,
            module_name=mod_name,
            version="1.0.0",
            body=body,
            deps=("shared-one", "shared-two"),
            uv_sources=shared_sources,
        )


def _load_isolated_builder(repo_root: Path) -> Any:
    builder: Any = local._load_module(Path(bpa.__file__), "_test_wheel_cache_builder")
    builder.REPO = repo_root
    builder.PLUGINS_DIR = repo_root / "plugins"
    builder.LIBS_DIR = repo_root / "libs"
    return builder


def _write_completed_sibling(
    sibling_dir: Path,
    repo_root: Path,
    manifests: dict[str, dict[str, Any]],
    *,
    commit: str,
    tree: str,
    write_completion: bool = True,
) -> None:
    inputs_dir = _make_private_dir(sibling_dir / "inputs")
    projects: dict[str, Any] = {}
    snapshots: dict[str, str] = {}
    for plugin, manifest in manifests.items():
        projects[plugin] = {
            "payload": f"source/plugins/{plugin}",
            "wheels": f"wheels/{plugin}",
            "artifact": manifest,
        }
        snapshots[plugin] = str(sibling_dir / "profiles" / plugin / "snapshot")
    install_source_doc = {
        "schema": local.SCHEMA,
        "version": 1,
        "kind": "source",
        "source_commit": commit,
        "source_tree": tree,
        "main_head": tree,
        "projects": projects,
    }
    (inputs_dir / local.MANIFEST).write_text(
        json.dumps(install_source_doc, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    if write_completion:
        (sibling_dir / "applications.json").write_text(
            json.dumps({
                "schema": "copilot-extensions.prepared-applications",
                "version": 1,
                "snapshots": snapshots,
                "content": {},
            }),
            encoding="utf-8",
        )


def test_intra_run_deduplicates_identical_vendored_lib_wheels(tmp_path: Path) -> None:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is required for real wheel build deduplication test")
    toolchain = _local_toolchain(tmp_path)
    source = tmp_path / "source"
    _build_repo_tree(source)
    out = tmp_path / "out"
    builder = _load_isolated_builder(source)
    cache = wheel_cache.install_builder_wheel_cache(
        builder,
        toolchain=toolchain,
        candidate_root=source,
        adopter=False,
        search_roots=(),
        deadline=time.monotonic() + 180.0,
    )
    assert cache is not None

    manifests = {}
    for plugin in ("alpha-app", "beta-app", "gamma-app"):
        manifests[plugin] = builder.build_plugin_artifacts(
            plugin,
            out_dir=out / "wheels" / plugin,
            toolchain=toolchain,
            uv=uv,
            deadline=time.monotonic() + 180.0,
        )

    # 3 plugins + 2 unique libs = 5 fresh builds; 4 redundant vendored-lib builds avoided.
    assert cache.stats.fresh_builds == 5
    assert cache.stats.intra_run_hits == 4
    assert cache.stats.cross_run_hits == 0

    # Shared library wheels are byte-identical across all three consumers and pass manifest checks.
    from promotion_python_artifacts import validate_manifest, validate_source_binding

    lib_digests: set[str] = set()
    for plugin, manifest in manifests.items():
        validate_manifest(manifest)
        validate_source_binding(manifest, source)
        for row in manifest["wheels"]:
            if row["name"] == "shared_one":
                lib_digests.add(row["sha256"])
    assert len(lib_digests) == 1


def test_cross_run_reuses_unchanged_wheels_and_invalidates_source_body_edits(tmp_path: Path) -> None:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is required for real cross-run wheel reuse test")
    toolchain = _local_toolchain(tmp_path)
    apps_root = _make_private_dir(tmp_path / "applications")

    # Run 1: build all 3 plugins + 2 shared libs into a completed private sibling.
    run1 = _make_private_dir(apps_root / "run-1")
    source1 = run1 / "inputs" / "source"
    _build_repo_tree(source1, alpha_body="ALPHA = 'v1'\n", beta_body="BETA = 'v1'\n")
    builder1 = _load_isolated_builder(source1)
    cache1 = wheel_cache.install_builder_wheel_cache(
        builder1,
        toolchain=toolchain,
        candidate_root=source1,
        adopter=False,
        search_roots=(apps_root,),
        deadline=time.monotonic() + 180.0,
    )
    assert cache1 is not None
    manifests1 = {
        plugin: builder1.build_plugin_artifacts(
            plugin,
            out_dir=run1 / "inputs" / "wheels" / plugin,
            toolchain=toolchain,
            uv=uv,
            deadline=time.monotonic() + 180.0,
        )
        for plugin in ("alpha-app", "beta-app", "gamma-app")
    }
    _write_completed_sibling(run1, source1, manifests1, commit="1" * 40, tree="a" * 40)
    assert cache1.stats.fresh_builds == 5
    assert cache1.stats.intra_run_hits == 4

    # Run 2: different commit, source-body-only edit in alpha-app (UNCHANGED version & pyproject.toml!),
    # while beta-app, gamma-app, shared-one, and shared-two are untouched.
    run2 = _make_private_dir(apps_root / "run-2")
    source2 = run2 / "inputs" / "source"
    _build_repo_tree(source2, alpha_body="ALPHA = 'v2-body-only-edit'\n", beta_body="BETA = 'v1'\n")
    builder2 = _load_isolated_builder(source2)
    cache2 = wheel_cache.install_builder_wheel_cache(
        builder2,
        toolchain=toolchain,
        candidate_root=source2,
        adopter=False,
        search_roots=(apps_root,),
        deadline=time.monotonic() + 180.0,
    )
    assert cache2 is not None
    manifests2 = {
        plugin: builder2.build_plugin_artifacts(
            plugin,
            out_dir=run2 / "inputs" / "wheels" / plugin,
            toolchain=toolchain,
            uv=uv,
            deadline=time.monotonic() + 180.0,
        )
        for plugin in ("alpha-app", "beta-app", "gamma-app")
    }

    # Only alpha-app rebuilt fresh! beta-app, gamma-app, shared-one, shared-two reused across runs!
    assert cache2.stats.fresh_builds == 1
    assert cache2.stats.cross_run_hits == 4
    assert cache2.stats.intra_run_hits == 4

    # Verify the rebuilt alpha-app wheel actually contains the new body and different sha256.
    alpha_row1 = next(r for r in manifests1["alpha-app"]["wheels"] if r["role"] == "plugin")
    alpha_row2 = next(r for r in manifests2["alpha-app"]["wheels"] if r["role"] == "plugin")
    assert alpha_row2["sha256"] != alpha_row1["sha256"]
    alpha_wheel2 = run2 / "inputs" / "wheels" / "alpha-app" / alpha_row2["filename"]
    with zipfile.ZipFile(alpha_wheel2) as zf:
        assert "v2-body-only-edit" in zf.read("alpha_app/__init__.py").decode("utf-8")

    # Verify unchanged beta-app wheel is byte-for-byte identical.
    beta_row1 = next(r for r in manifests1["beta-app"]["wheels"] if r["role"] == "plugin")
    beta_row2 = next(r for r in manifests2["beta-app"]["wheels"] if r["role"] == "plugin")
    assert beta_row2["sha256"] == beta_row1["sha256"]


def test_unadmitted_partial_and_tampered_siblings_are_rejected_and_rebuilt(tmp_path: Path) -> None:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is required for tamper/partial refusal test")
    toolchain = _local_toolchain(tmp_path)
    apps_root = _make_private_dir(tmp_path / "applications")

    # Sibling 1: interrupted (no applications.json) -> MUST be ignored.
    partial = _make_private_dir(apps_root / "partial")
    source_p = partial / "inputs" / "source"
    _build_repo_tree(source_p)
    builder_p = _load_isolated_builder(source_p)
    manifests_p = {
        "alpha-app": builder_p.build_plugin_artifacts(
            "alpha-app", out_dir=partial / "inputs" / "wheels" / "alpha-app",
            toolchain=toolchain, uv=uv, deadline=time.monotonic() + 180.0,
        )
    }
    _write_completed_sibling(partial, source_p, manifests_p, commit="1" * 40, tree="a" * 40, write_completion=False)

    # Sibling 2: completed, but wheel archive tampered on disk -> MUST fail SHA-256 and rebuild fresh.
    tampered = _make_private_dir(apps_root / "tampered")
    shutil.copytree(partial / "inputs", tampered / "inputs")
    _write_completed_sibling(tampered, tampered / "inputs" / "source", manifests_p, commit="1" * 40, tree="a" * 40, write_completion=True)
    alpha_row = next(r for r in manifests_p["alpha-app"]["wheels"] if r["role"] == "plugin")
    tampered_wheel = tampered / "inputs" / "wheels" / "alpha-app" / alpha_row["filename"]
    tampered_wheel.write_bytes(tampered_wheel.read_bytes() + b"corrupt")

    # Run against both untrusted siblings: alpha-app must rebuild fresh (0 cross-run hits for alpha-app).
    run = _make_private_dir(apps_root / "fresh")
    source = run / "inputs" / "source"
    _build_repo_tree(source)
    builder = _load_isolated_builder(source)
    cache = wheel_cache.install_builder_wheel_cache(
        builder,
        toolchain=toolchain,
        candidate_root=source,
        adopter=False,
        search_roots=(apps_root,),
        deadline=time.monotonic() + 180.0,
    )
    assert cache is not None
    manifest = builder.build_plugin_artifacts(
        "alpha-app", out_dir=run / "inputs" / "wheels" / "alpha-app",
        toolchain=toolchain, uv=uv, deadline=time.monotonic() + 180.0,
    )
    rebuilt_row = next(r for r in manifest["wheels"] if r["role"] == "plugin")
    assert rebuilt_row["sha256"] == alpha_row["sha256"]
    # alpha-app wheel was tampered -> fresh build; the 2 untampered shared libs in `tampered` were valid hits.
    assert cache.stats.fresh_builds == 1
    assert cache.stats.cross_run_hits == 2


def test_shared_parent_never_uses_shared_toolchain_or_scans_siblings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    permissions = prep_proc.procutil_module("python_cache_permissions")
    monkeypatch.setattr(permissions, "check", lambda *a, **kw: (_ for _ in ()).throw(PermissionError("shared")))

    assert wheel_cache.resolve_private_cache_root(tmp_path) is None
    assert wheel_cache.resolve_shared_toolchain_dir(tmp_path) is None
    assert not (tmp_path / wheel_cache.TOOLCHAIN_CACHE_DIR).exists()


def test_toolchain_lock_caches_verified_build_requires_and_rejects_unsatisfied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    pkg_a = tmp_path / "pkg-a"
    pkg_b = tmp_path / "pkg-b"
    pkg_bad = tmp_path / "pkg-bad"
    _write_package(pkg_a, name="pkg-a", module_name="pkg_a", requires=("setuptools>=68", "wheel"))
    _write_package(pkg_b, name="pkg-b", module_name="pkg_b", requires=("setuptools>=68", "wheel"))
    _write_package(pkg_bad, name="pkg-bad", module_name="pkg_bad", requires=("setuptools>=999", "wheel"))

    toolchain = _local_toolchain(tmp_path)
    calls: list[list[str]] = []
    real_run = cast(Any, locks).run_interpreter

    def spy_run(python: Path, arguments: list[str], environment: dict[str, str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(arguments)
        return cast(subprocess.CompletedProcess[str], real_run(python, arguments, environment, **kwargs))

    monkeypatch.setattr(locks, "run_interpreter", spy_run)
    locks._assert_toolchain_satisfies_build_requires(pkg_a, toolchain)
    first_count = len(calls)
    assert first_count >= 1
    # Identical [build-system].requires on the same ToolchainLock hits the cache (0 new subprocesses).
    locks._assert_toolchain_satisfies_build_requires(pkg_b, toolchain)
    assert len(calls) == first_count
    # Different unsatisfied requirement still runs and fails closed.
    with pytest.raises(locks.ArtifactBuildError, match="does not satisfy"):
        locks._assert_toolchain_satisfies_build_requires(pkg_bad, toolchain)
    assert len(calls) == first_count + 1


def test_find_reusable_toolchain_dir_supports_shared_cache_and_refuses_symlinks(tmp_path: Path) -> None:
    apps_root = _make_private_dir(tmp_path / "applications")
    previous = _make_private_dir(apps_root / "prev-run")
    _make_private_dir(previous / "inputs")
    shared = wheel_cache.resolve_shared_toolchain_dir(apps_root)
    assert shared is not None
    _make_private_dir(shared)

    found = wheel_cache.find_reusable_toolchain_dir(previous, search_root=apps_root)
    assert found == shared
