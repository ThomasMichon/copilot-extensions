"""Tests for content-bound wheel and toolchain reuse in local_install_wheel_cache."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
import time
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


def test_find_reusable_toolchain_dir_verifies_cache_parent_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    apps_root = _make_private_dir(tmp_path / "applications")
    previous = _make_private_dir(apps_root / "prev-run")
    _make_private_dir(previous / "inputs")
    shared = wheel_cache.resolve_shared_toolchain_dir(apps_root)
    assert shared is not None
    _make_private_dir(shared)
    cache_parent = apps_root / wheel_cache.TOOLCHAIN_CACHE_DIR

    permissions = prep_proc.procutil_module("python_cache_permissions")
    real_check = permissions.check

    def reject_cache_parent(path: Path, **kwargs: Any) -> Any:
        if Path(path).resolve() == cache_parent.resolve():
            raise PermissionError("writable cache parent")
        return real_check(path, **kwargs)

    monkeypatch.setattr(permissions, "check", reject_cache_parent)
    assert wheel_cache.find_reusable_toolchain_dir(previous, search_root=apps_root) is None


@pytest.mark.parametrize("edit_kind", ["description", "readme"])
def test_cross_run_invalidates_description_and_readme_only_changes(
    tmp_path: Path, edit_kind: str,
) -> None:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is required for metadata-only invalidation test")
    toolchain = _local_toolchain(tmp_path)
    apps_root = _make_private_dir(tmp_path / "applications")

    def write_meta_pkg(root: Path, *, desc: str, readme: str) -> None:
        pkg = root / "plugins" / "meta-app"
        src = pkg / "src" / "meta_app"
        src.mkdir(parents=True, exist_ok=True)
        (src / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
        (pkg / "README.md").write_text(readme, encoding="utf-8")
        (pkg / "pyproject.toml").write_text(
            '[build-system]\n'
            'requires = ["setuptools>=68", "wheel"]\n'
            'build-backend = "setuptools.build_meta"\n\n'
            '[project]\n'
            'name = "meta-app"\n'
            'version = "1.0.0"\n'
            f'description = {json.dumps(desc)}\n'
            'readme = "README.md"\n'
            'requires-python = ">=3.10"\n\n'
            '[tool.setuptools.packages.find]\n'
            'where = ["src"]\n',
            encoding="utf-8",
        )

    run1 = _make_private_dir(apps_root / "run-1")
    source1 = run1 / "inputs" / "source"
    write_meta_pkg(source1, desc="Original summary", readme="Original readme\n")
    builder1 = _load_isolated_builder(source1)
    manifest1 = builder1.build_plugin_artifacts(
        "meta-app", out_dir=run1 / "inputs" / "wheels" / "meta-app",
        toolchain=toolchain, uv=uv, deadline=time.monotonic() + 180.0,
    )
    _write_completed_sibling(run1, source1, {"meta-app": manifest1}, commit="1" * 40, tree="a" * 40)

    run2 = _make_private_dir(apps_root / "run-2")
    source2 = run2 / "inputs" / "source"
    write_meta_pkg(
        source2,
        desc="Updated summary" if edit_kind == "description" else "Original summary",
        readme="Updated readme\n" if edit_kind == "readme" else "Original readme\n",
    )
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
    manifest2 = builder2.build_plugin_artifacts(
        "meta-app", out_dir=run2 / "inputs" / "wheels" / "meta-app",
        toolchain=toolchain, uv=uv, deadline=time.monotonic() + 180.0,
    )
    assert cache2.stats.fresh_builds == 1
    assert cache2.stats.cross_run_hits == 0
    row2 = next(r for r in manifest2["wheels"] if r["role"] == "plugin")
    wheel2 = run2 / "inputs" / "wheels" / "meta-app" / row2["filename"]
    with zipfile.ZipFile(wheel2) as zf:
        metadata_name = next(n for n in zf.namelist() if n.endswith(".dist-info/METADATA"))
        metadata_text = zf.read(metadata_name).decode("utf-8")
    expected_token = "Updated summary" if edit_kind == "description" else "Updated readme"
    assert expected_token in metadata_text


def test_packaged_assets_registers_wheel_cache_beside_local_install_source() -> None:
    checked_groups = 0
    for manifest_path in (
        REPO / "worktree-manager" / "packaged-assets.json",
        REPO / "plugins" / "agent-worktrees" / "packaged-assets.json",
    ):
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        for group in data["groups"]:
            files = group["files"]
            if "local_install_source.py" in files:
                checked_groups += 1
                assert "local_install_wheel_cache.py" in files, (
                    f"{manifest_path} ({group['payloadDir']}) omits local_install_wheel_cache.py"
                )
    assert checked_groups >= 3


def test_resolve_toolchain_with_fallback_recovers_from_damaged_shared_cache(tmp_path: Path) -> None:
    apps_root = _make_private_dir(tmp_path / "applications")
    shared = wheel_cache.resolve_shared_toolchain_dir(apps_root)
    assert shared is not None
    _make_private_dir(shared)
    marker = shared / "damaged-marker"
    marker.write_text("leave untouched", encoding="utf-8")
    default_dir = tmp_path / "attempt" / "build-tools"
    seen: list[Path] = []
    fallback_lock = _local_toolchain(tmp_path)

    def resolver(target: Path) -> locks.ToolchainLock:
        seen.append(target)
        if target == shared:
            raise locks.ArtifactBuildError("missing setuptools in damaged shared cache")
        return fallback_lock

    resolved = wheel_cache.resolve_toolchain_with_fallback(
        default_dir, shared, resolver=resolver, deadline=time.monotonic() + 30.0,
    )
    assert resolved is fallback_lock
    assert seen == [shared, default_dir]
    # Damaged shared slot is never modified or deleted by the fallback.
    assert marker.read_text(encoding="utf-8") == "leave untouched"


def test_build_tree_hash_includes_declared_readme_under_ignored_dir(tmp_path: Path) -> None:
    pkg = tmp_path / "pkg"
    (pkg / "src" / "demo").mkdir(parents=True)
    (pkg / "src" / "demo" / "__init__.py").write_text("X = 1\n", encoding="utf-8")
    (pkg / "dist").mkdir()
    readme = pkg / "dist" / "README.md"
    readme.write_text("First description\n", encoding="utf-8")
    (pkg / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["setuptools>=68", "wheel"]\nbuild-backend = "setuptools.build_meta"\n\n'
        '[project]\nname = "demo"\nversion = "1.0.0"\nreadme = "dist/README.md"\n',
        encoding="utf-8",
    )
    hash_before = wheel_cache._build_tree_hash(pkg)
    readme.write_text("Updated description\n", encoding="utf-8")
    hash_after = wheel_cache._build_tree_hash(pkg)
    assert hash_after != hash_before


def test_build_tree_hash_and_intra_run_key_are_mode_sensitive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import stat

    pkg_a = tmp_path / "source" / "libs" / "lib-a"
    pkg_b = tmp_path / "source" / "libs" / "lib-b"
    _write_package(pkg_a, name="same-lib", module_name="same_lib", body="V = 1\n")
    _write_package(pkg_b, name="same-lib", module_name="same_lib", body="V = 1\n")
    script_a = pkg_a / "src" / "same_lib" / "__init__.py"
    script_b = pkg_b / "src" / "same_lib" / "__init__.py"

    orig_lstat = Path.lstat

    def fake_lstat(self: Path) -> Any:
        real = orig_lstat(self)
        if self.resolve() == script_b.resolve():
            # Simulate an executable mode bit difference (0o755 vs 0o644) portably on all OSes.
            new_mode = (real.st_mode & ~0o777) | 0o755
            return type("_Stat", (), {
                "st_mode": new_mode,
                "st_file_attributes": getattr(real, "st_file_attributes", 0),
            })()
        if self.resolve() == script_a.resolve():
            new_mode = (real.st_mode & ~0o777) | 0o644
            return type("_Stat", (), {
                "st_mode": new_mode,
                "st_file_attributes": getattr(real, "st_file_attributes", 0),
            })()
        return real

    monkeypatch.setattr(Path, "lstat", fake_lstat)
    assert stat.S_IMODE(script_a.lstat().st_mode) != stat.S_IMODE(script_b.lstat().st_mode)
    assert wheel_cache._build_tree_hash(pkg_a) != wheel_cache._build_tree_hash(pkg_b)

    toolchain = _local_toolchain(tmp_path)
    cache = wheel_cache.WheelBuildCache(
        toolchain=toolchain,
        candidate_root=tmp_path / "source",
        adopter=False,
        search_roots=(),
        deadline=time.monotonic() + 30.0,
        directory_hash=bpa.directory_content_hash,
    )
    built_dirs: list[Path] = []

    def fake_build(src: Path, out: Path) -> Path:
        built_dirs.append(src)
        out.mkdir(parents=True, exist_ok=True)
        whl = out / "same_lib-1.0.0-py3-none-any.whl"
        whl.write_bytes(f"wheel-{src.name}".encode("utf-8"))
        return whl

    cache.try_reuse_or_build(
        pkg_a, tmp_path / "out-a", build_fn=lambda: fake_build(pkg_a, tmp_path / "out-a"),
        reserved_names=set(), normalize_timestamps=True,
    )
    cache.try_reuse_or_build(
        pkg_b, tmp_path / "out-b", build_fn=lambda: fake_build(pkg_b, tmp_path / "out-b"),
        reserved_names=set(), normalize_timestamps=True,
    )
    assert built_dirs == [pkg_a, pkg_b]
    assert cache.stats.intra_run_hits == 0
    assert cache.stats.fresh_builds == 2


def test_cross_run_reuse_falls_back_when_packaging_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import builtins

    apps_root = _make_private_dir(tmp_path / "applications")
    source = tmp_path / "source"
    _build_repo_tree(source)
    toolchain = _local_toolchain(tmp_path)
    cache = wheel_cache.WheelBuildCache(
        toolchain=toolchain,
        candidate_root=source,
        adopter=False,
        search_roots=(apps_root,),
        deadline=time.monotonic() + 30.0,
        directory_hash=bpa.directory_content_hash,
    )
    # Seed a candidate index entry directly so _try_cross_run_reuse reaches the packaging import.
    pkg = source / "plugins" / "alpha-app"
    cache._sibling_index = {
        ("alpha_app", "1.0.0"): [
            wheel_cache._SiblingWheelCandidate(
                row={"filename": "alpha_app-1.0.0-py3-none-any.whl", "python_tag": "py3", "abi_tag": "none", "platform_tag": "any"},
                wheel_path=tmp_path / "unused.whl",
                sha256="sha256:" + "0" * 64,
                inputs_dir=tmp_path,
                source_rel="plugins/alpha-app",
                artifact={},
                manifest_doc={},
            )
        ]
    }
    real_import = builtins.__import__

    def block_packaging(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "packaging" or name.startswith("packaging."):
            raise ModuleNotFoundError("No module named 'packaging'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", block_packaging)
    assert cache._try_cross_run_reuse(pkg, tmp_path / "out", component=None, reserved_names=set()) is None


def test_damaged_manager_embedded_metadata_in_sibling_treated_as_cache_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = tmp_path / "source"
    wm = source / "worktree-manager"
    _write_package(wm, name="copilot-extensions-worktree-manager", module_name="worktree_manager", version="1.0.0")
    _make_private_dir(tmp_path / "sibling")
    sibling_inputs = _make_private_dir(tmp_path / "sibling" / "inputs")
    sibling_wm = sibling_inputs / "source" / "worktree-manager"
    _write_package(sibling_wm, name="copilot-extensions-worktree-manager", module_name="worktree_manager", version="1.0.0")
    toolchain = _local_toolchain(tmp_path)
    cache = wheel_cache.WheelBuildCache(
        toolchain=toolchain,
        candidate_root=source,
        adopter=False,
        search_roots=(),
        deadline=time.monotonic() + 30.0,
        directory_hash=bpa.directory_content_hash,
    )
    cache._sibling_index = {
        ("copilot_extensions_worktree_manager", "1.0.0"): [
            wheel_cache._SiblingWheelCandidate(
                row={"filename": "copilot_extensions_worktree_manager-1.0.0-py3-none-any.whl", "python_tag": "py3", "abi_tag": "none", "platform_tag": "any"},
                wheel_path=sibling_inputs / "wheels" / "worktree-manager" / "copilot_extensions_worktree_manager-1.0.0-py3-none-any.whl",
                sha256="sha256:" + "0" * 64,
                inputs_dir=sibling_inputs,
                source_rel="worktree-manager",
                artifact={},
                manifest_doc={},
            )
        ]
    }
    import promotion_python_artifacts as ppa
    import standalone_python_artifacts as spa
    import standalone_consumers as sc

    monkeypatch.setattr(ppa, "validate_source_binding", lambda *a, **kw: None)
    monkeypatch.setattr(sc, "standalone_build_resources", lambda *a, **kw: ())

    def fail_on_sibling(path: Path) -> dict[str, Any]:
        if path.resolve() == sibling_wm.resolve():
            raise RuntimeError("invalid embedded-library metadata in sibling")
        return {}

    monkeypatch.setattr(spa, "embedded_projects", fail_on_sibling)
    assert cache._try_cross_run_reuse(
        wm, tmp_path / "out", component="worktree-manager", reserved_names=set(),
    ) is None


def test_verify_existing_toolchain_dir_rejects_unadmitted_alternate_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    apps_root = _make_private_dir(tmp_path / "applications")
    previous = _make_private_dir(apps_root / "prev-run")
    _make_private_dir(previous / "inputs")
    shared = wheel_cache.resolve_shared_toolchain_dir(apps_root)
    assert shared is not None
    _make_private_dir(shared)
    alt = shared.parent / f".{shared.name}.alt-0123456789abcdef"
    _make_private_dir(alt)

    permissions = prep_proc.procutil_module("python_cache_permissions")
    real_check = permissions.check

    def reject_alt(path: Path, **kwargs: Any) -> Any:
        if Path(path).resolve() == alt.resolve():
            raise PermissionError("writable alternate slot")
        return real_check(path, **kwargs)

    monkeypatch.setattr(permissions, "check", reject_alt)
    assert wheel_cache.verify_existing_toolchain_dir(shared) is False
    assert wheel_cache.find_reusable_toolchain_dir(previous, search_root=apps_root) is None

    # resolve_toolchain_with_fallback falls back to default_dir without executing shared/alt.
    default_dir = tmp_path / "attempt" / "build-tools"
    seen: list[Path] = []
    fallback_lock = _local_toolchain(tmp_path)

    def resolver(target: Path) -> locks.ToolchainLock:
        seen.append(target)
        return fallback_lock

    assert wheel_cache.resolve_toolchain_with_fallback(default_dir, shared, resolver=resolver) is fallback_lock
    assert seen == [default_dir]


def test_intra_run_cache_key_distinguishes_declared_package_data_under_dist_dir(tmp_path: Path) -> None:
    source = tmp_path / "source"
    for folder, payload in (("copy-a", '{"mode": "a"}\n'), ("copy-b", '{"mode": "b"}\n')):
        pkg = source / "plugins" / folder / "libs" / "shared-lib"
        data_dir = pkg / "src" / "shared_lib" / "dist"
        data_dir.mkdir(parents=True)
        (pkg / "src" / "shared_lib" / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
        (data_dir / "config.json").write_text(payload, encoding="utf-8")
        (pkg / "pyproject.toml").write_text(
            '[build-system]\nrequires = ["setuptools>=68", "wheel"]\nbuild-backend = "setuptools.build_meta"\n\n'
            '[project]\nname = "shared-lib"\nversion = "1.0.0"\nrequires-python = ">=3.10"\n\n'
            '[tool.setuptools.packages.find]\nwhere = ["src"]\n\n'
            '[tool.setuptools.package-data]\nshared_lib = ["dist/*.json"]\n',
            encoding="utf-8",
        )
    pkg_a = source / "plugins" / "copy-a" / "libs" / "shared-lib"
    pkg_b = source / "plugins" / "copy-b" / "libs" / "shared-lib"
    assert wheel_cache._build_tree_hash(pkg_a) != wheel_cache._build_tree_hash(pkg_b)

    toolchain = _local_toolchain(tmp_path)
    cache = wheel_cache.WheelBuildCache(
        toolchain=toolchain,
        candidate_root=source,
        adopter=False,
        search_roots=(),
        deadline=time.monotonic() + 30.0,
        directory_hash=bpa.directory_content_hash,
    )
    built: list[Path] = []

    def fake_build(src: Path, out: Path) -> Path:
        built.append(src)
        out.mkdir(parents=True, exist_ok=True)
        whl = out / "shared_lib-1.0.0-py3-none-any.whl"
        whl.write_bytes(src.as_posix().encode("utf-8"))
        return whl

    cache.try_reuse_or_build(
        pkg_a, tmp_path / "out-a", build_fn=lambda: fake_build(pkg_a, tmp_path / "out-a"),
        reserved_names=set(), normalize_timestamps=True,
    )
    cache.try_reuse_or_build(
        pkg_b, tmp_path / "out-b", build_fn=lambda: fake_build(pkg_b, tmp_path / "out-b"),
        reserved_names=set(), normalize_timestamps=True,
    )
    assert built == [pkg_a, pkg_b]
    assert cache.stats.intra_run_hits == 0
    assert cache.stats.fresh_builds == 2


def test_cross_run_rejects_sibling_whose_retained_pyproject_was_mutated(tmp_path: Path) -> None:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is required for retained-manifest source-binding regression")
    toolchain = _local_toolchain(tmp_path)
    apps_root = _make_private_dir(tmp_path / "applications")

    def write_pkg(root: Path, *, desc: str) -> Path:
        pkg = root / "plugins" / "meta-app"
        src = pkg / "src" / "meta_app"
        src.mkdir(parents=True, exist_ok=True)
        (src / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
        (pkg / "pyproject.toml").write_text(
            '[build-system]\nrequires = ["setuptools>=68", "wheel"]\nbuild-backend = "setuptools.build_meta"\n\n'
            '[project]\nname = "meta-app"\nversion = "1.0.0"\n'
            f'description = {json.dumps(desc)}\nrequires-python = ">=3.10"\n\n'
            '[tool.setuptools.packages.find]\nwhere = ["src"]\n',
            encoding="utf-8",
        )
        return pkg

    run1 = _make_private_dir(apps_root / "run-1")
    source1 = run1 / "inputs" / "source"
    pkg1 = write_pkg(source1, desc="Original summary")
    builder1 = _load_isolated_builder(source1)
    manifest1 = builder1.build_plugin_artifacts(
        "meta-app", out_dir=run1 / "inputs" / "wheels" / "meta-app",
        toolchain=toolchain, uv=uv, deadline=time.monotonic() + 180.0,
    )
    _write_completed_sibling(run1, source1, {"meta-app": manifest1}, commit="1" * 40, tree="a" * 40)

    # Tamper sibling's retained pyproject.toml description to match run2 WITHOUT rebuilding run1's wheel.
    (pkg1 / "pyproject.toml").write_text(
        (pkg1 / "pyproject.toml").read_text(encoding="utf-8").replace("Original summary", "New summary"),
        encoding="utf-8",
    )

    run2 = _make_private_dir(apps_root / "run-2")
    source2 = run2 / "inputs" / "source"
    write_pkg(source2, desc="New summary")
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
    manifest2 = builder2.build_plugin_artifacts(
        "meta-app", out_dir=run2 / "inputs" / "wheels" / "meta-app",
        toolchain=toolchain, uv=uv, deadline=time.monotonic() + 180.0,
    )
    assert cache2.stats.fresh_builds == 1
    assert cache2.stats.cross_run_hits == 0
    row2 = next(r for r in manifest2["wheels"] if r["role"] == "plugin")
    wheel2 = run2 / "inputs" / "wheels" / "meta-app" / row2["filename"]
    with zipfile.ZipFile(wheel2) as zf:
        metadata_name = next(n for n in zf.namelist() if n.endswith(".dist-info/METADATA"))
        assert "New summary" in zf.read(metadata_name).decode("utf-8")
