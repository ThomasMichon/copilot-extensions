"""Tests for tools/check-prose-only-plugins.py and dual-layout whole-repo materialization."""
from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

TOOLS = Path(__file__).resolve().parent
REPO = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import build_python_artifacts as bpa  # noqa: E402
import materialize_main as mm  # noqa: E402
import prepare_runtime_source as prs  # noqa: E402
import uv_editable_ref as uer  # noqa: E402


def _load_guard() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "check_prose_only_plugins_under_test",
        TOOLS / "check-prose-only-plugins.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_prose_only_guard_passes_on_current_repository() -> None:
    guard = _load_guard()
    assert guard.main(["--root", str(REPO), "--baseline", str(TOOLS / "prose-only-plugins-baseline.json")]) == 0


def test_prose_only_guard_rejects_new_pyproject_and_src(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    guard = _load_guard()
    (tmp_path / "plugins/existing/src/existing").mkdir(parents=True)
    (tmp_path / "plugins/existing/pyproject.toml").write_text('[project]\nname = "existing"\n', encoding="utf-8")
    baseline_path = tmp_path / "baseline.json"
    guard.write_baseline(baseline_path, {
        "plugins/existing/pyproject.toml": "pyproject",
        "plugins/existing/src": "src",
    })
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path)]) == 0

    # Adding a new pyproject.toml under plugins/ must fail immediately.
    (tmp_path / "plugins/foo").mkdir(parents=True)
    (tmp_path / "plugins/foo/pyproject.toml").write_text('[project]\nname = "foo"\n', encoding="utf-8")
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path)]) == 1
    assert "plugins/foo/pyproject.toml" in capsys.readouterr().err

    # Removing the pyproject.toml and adding a new plugins/bar/src/ must also fail.
    (tmp_path / "plugins/foo/pyproject.toml").unlink()
    (tmp_path / "plugins/bar/src/bar").mkdir(parents=True)
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path)]) == 1
    assert "plugins/bar/src" in capsys.readouterr().err


def test_prose_only_guard_detects_stale_baseline_and_shrinks_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    guard = _load_guard()
    (tmp_path / "plugins/legacy-a/src/a").mkdir(parents=True)
    (tmp_path / "plugins/legacy-a/pyproject.toml").write_text('[project]\nname = "a"\n', encoding="utf-8")
    baseline_path = tmp_path / "baseline.json"
    guard.write_baseline(baseline_path, {
        "plugins/legacy-a/pyproject.toml": "pyproject",
        "plugins/legacy-a/src": "src",
        "plugins/drained/pyproject.toml": "pyproject",
        "plugins/drained/src": "src",
    })

    # Stale baseline entries fail normal check to force shrinking the baseline.
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path)]) == 1
    err = capsys.readouterr().err
    assert "plugins/drained/pyproject.toml" in err
    assert "plugins/drained/src" in err

    # --refresh-baseline shrinks cleanly when no new unbaselined artifacts exist.
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--refresh-baseline"]) == 0
    refreshed = json.loads(baseline_path.read_text(encoding="utf-8"))
    assert refreshed == {
        "plugins/legacy-a/pyproject.toml": "pyproject",
        "plugins/legacy-a/src": "src",
    }
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path)]) == 0

    # --refresh-baseline refuses to add new unbaselined entries (strictly shrink-only!).
    (tmp_path / "plugins/sneaky/src").mkdir(parents=True)
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--refresh-baseline"]) == 1
    assert json.loads(baseline_path.read_text(encoding="utf-8")) == refreshed


def test_prose_only_guard_strict_mode_does_not_skip_tests_build_or_dist(tmp_path: Path) -> None:
    guard = _load_guard()
    (tmp_path / "plugins/prose-only/skills/demo").mkdir(parents=True)
    (tmp_path / "plugins/prose-only/skills/demo/SKILL.md").write_text("# Demo\n", encoding="utf-8")
    assert guard.main(["--root", str(tmp_path), "--strict"]) == 0

    # tests/, build/, and dist/ are NOT blindly skipped.
    (tmp_path / "plugins/prose-only/tests/fixture/src").mkdir(parents=True)
    assert guard.main(["--root", str(tmp_path), "--strict"]) == 1
    shutil.rmtree(tmp_path / "plugins/prose-only/tests")

    (tmp_path / "plugins/prose-only/build").mkdir(parents=True)
    (tmp_path / "plugins/prose-only/build/pyproject.toml").write_text("", encoding="utf-8")
    assert guard.main(["--root", str(tmp_path), "--strict"]) == 1
    shutil.rmtree(tmp_path / "plugins/prose-only/build")

    (tmp_path / "plugins/prose-only/src").mkdir(parents=True)
    assert guard.main(["--root", str(tmp_path), "--strict"]) == 1


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )


def test_prose_only_guard_enforces_base_to_head_shrink_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    guard = _load_guard()
    _git(tmp_path, "init")
    _git(tmp_path, "config", "user.email", "test@example.com")
    _git(tmp_path, "config", "user.name", "Test")

    (tmp_path / "plugins/legacy-a/src/a").mkdir(parents=True)
    (tmp_path / "plugins/legacy-a/src/a/__init__.py").write_text("X = 1\n", encoding="utf-8")
    (tmp_path / "plugins/legacy-a/pyproject.toml").write_text('[project]\nname = "a"\n', encoding="utf-8")
    (tmp_path / "plugins/legacy-b/src/b").mkdir(parents=True)
    (tmp_path / "plugins/legacy-b/src/b/__init__.py").write_text("Y = 1\n", encoding="utf-8")
    (tmp_path / "plugins/legacy-b/pyproject.toml").write_text('[project]\nname = "b"\n', encoding="utf-8")

    baseline_path = tmp_path / "tools/prose-only-plugins-baseline.json"
    baseline_path.parent.mkdir(parents=True)
    base_entries = {
        "plugins/legacy-a/pyproject.toml": "pyproject",
        "plugins/legacy-a/src": "src",
        "plugins/legacy-b/pyproject.toml": "pyproject",
        "plugins/legacy-b/src": "src",
    }
    guard.write_baseline(baseline_path, base_entries)
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-m", "base")
    _git(tmp_path, "branch", "base-ref")

    # Adding a new plugin AND adding it to the candidate baseline MUST FAIL against --base!
    (tmp_path / "plugins/new-pkg/src/new_pkg").mkdir(parents=True)
    (tmp_path / "plugins/new-pkg/src/new_pkg/__init__.py").write_text("Z = 1\n", encoding="utf-8")
    (tmp_path / "plugins/new-pkg/pyproject.toml").write_text('[project]\nname = "new"\n', encoding="utf-8")
    guard.write_baseline(baseline_path, {
        **base_entries,
        "plugins/new-pkg/pyproject.toml": "pyproject",
        "plugins/new-pkg/src": "src",
    })
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--base", "base-ref"]) == 1
    err = capsys.readouterr().err
    assert "shrink-only violation" in err
    assert "plugins/new-pkg/pyproject.toml" in err

    # Removing the new plugin and draining legacy-b (shrinking the baseline) PASSES!
    shutil.rmtree(tmp_path / "plugins/new-pkg")
    shutil.rmtree(tmp_path / "plugins/legacy-b")
    guard.write_baseline(baseline_path, {
        "plugins/legacy-a/pyproject.toml": "pyproject",
        "plugins/legacy-a/src": "src",
    })
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--base", "base-ref"]) == 0


@pytest.mark.parametrize("with_git", [False, True])
def test_prose_only_guard_detects_nested_manifests_and_src_inside_baselined_src(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], with_git: bool,
) -> None:
    guard = _load_guard()
    (tmp_path / "plugins/legacy/src/legacy").mkdir(parents=True)
    (tmp_path / "plugins/legacy/src/legacy/__init__.py").write_text("X = 1\n", encoding="utf-8")
    (tmp_path / "plugins/legacy/pyproject.toml").write_text('[project]\nname = "legacy"\n', encoding="utf-8")
    baseline_path = tmp_path / "baseline.json"
    guard.write_baseline(baseline_path, {
        "plugins/legacy/pyproject.toml": "pyproject",
        "plugins/legacy/src": "src",
    })
    if with_git:
        _git(tmp_path, "init")
        _git(tmp_path, "config", "user.email", "test@example.com")
        _git(tmp_path, "config", "user.name", "Test")
        _git(tmp_path, "add", ".")
        _git(tmp_path, "commit", "-m", "base")

    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 0

    # Adding a nested pyproject.toml inside a baselined src/ tree MUST fail!
    nested_manifest = tmp_path / "plugins/legacy/src/extra/pyproject.toml"
    nested_manifest.parent.mkdir(parents=True)
    nested_manifest.write_text('[project]\nname = "extra"\n', encoding="utf-8")
    if with_git:
        _git(tmp_path, "add", str(nested_manifest.relative_to(tmp_path)))
        tracked = guard._scan_git_tracked(tmp_path)
        assert tracked["plugins/legacy/src"] == "src"
        assert tracked["plugins/legacy/src/extra/pyproject.toml"] == "pyproject"
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 1
    assert "plugins/legacy/src/extra/pyproject.toml" in capsys.readouterr().err

    # Removing the nested manifest and adding a nested src/ inside baselined src/ MUST also fail!
    nested_manifest.unlink()
    nested_src_file = tmp_path / "plugins/legacy/src/extra/src/mod.py"
    nested_src_file.parent.mkdir(parents=True)
    nested_src_file.write_text("Y = 2\n", encoding="utf-8")
    if with_git:
        _git(tmp_path, "add", "-A")
        tracked_src = guard._scan_git_tracked(tmp_path)
        assert tracked_src["plugins/legacy/src"] == "src"
        assert tracked_src["plugins/legacy/src/extra/src"] == "src"
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 1
    assert "plugins/legacy/src/extra/src" in capsys.readouterr().err


@pytest.mark.parametrize("service_dir", ["services/pr", "services/pull-requests"])
@pytest.mark.parametrize("target_layout", ["apps/pull-requests", "plugins/agent-pull-requests"])
def test_paired_service_references_unified_across_validators_and_materializer(
    tmp_path: Path, service_dir: str, target_layout: str,
) -> None:
    repo = tmp_path / "repo"
    if target_layout.startswith("plugins/"):
        for lib_rel in ("libs/installer-engine", "libs/agent-procutil/src/agent_procutil"):
            shutil.copytree(
                REPO / lib_rel,
                repo / lib_rel,
                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "tests"),
            )
    shared = repo / "libs/zdd"
    (shared / "src/zdd").mkdir(parents=True)
    (shared / "src/zdd/__init__.py").write_text("Z = 1\n", encoding="utf-8")
    (shared / "pyproject.toml").write_text('[project]\nname = "agent-zdd"\nversion = "0.1.0"\n', encoding="utf-8")

    target = repo / target_layout
    (target / "src/agent_pull_requests").mkdir(parents=True)
    (target / "src/agent_pull_requests/__init__.py").write_text("PR = True\n", encoding="utf-8")
    (target / "pyproject.toml").write_text(
        '[project]\nname = "agent-pull-requests"\nversion = "0.2.0"\n'
        '[tool.uv.sources]\nagent-zdd = { path = "../../libs/zdd", editable = true }\n',
        encoding="utf-8",
    )
    if target_layout.startswith("plugins/"):
        (target / "scripts").mkdir(parents=True, exist_ok=True)
        (target / "scripts/install.ps1").write_text(
            ". (Join-Path $PSScriptRoot '..\\..\\..\\libs\\installer-engine\\installer-engine.ps1')\n",
            encoding="utf-8",
        )
        (target / "scripts/install.sh").write_text(
            '. "$SCRIPT_DIR/../../../libs/installer-engine/installer-engine.sh"\n',
            encoding="utf-8",
        )

    svc = repo / service_dir
    (svc / "src/pr_svc").mkdir(parents=True)
    (svc / "src/pr_svc/__init__.py").write_text("SVC = True\n", encoding="utf-8")
    (svc / "pyproject.toml").write_text(
        '[project]\nname = "agent-pull-requests-service"\nversion = "0.2.0"\n'
        f'[tool.uv.sources]\nagent-pull-requests = {{ path = "../../{target_layout}", editable = true }}\n',
        encoding="utf-8",
    )

    # 1. uv_editable_problems accepts paired service reference.
    assert uer.uv_editable_problems(service_dir, svc, repo=repo) == []

    # 2. build_python_artifacts.resolve_vendored_libs discovers the full closure.
    closure = dict(bpa.resolve_vendored_libs(svc, root=repo))
    expected_lib_name = Path(target_layout).name
    assert expected_lib_name in closure and closure[expected_lib_name] == target.resolve()
    assert "zdd" in closure and closure["zdd"] == shared.resolve()

    # 3. Full materialize() succeeds without SKIPs on paired service + app/plugin.
    dest = tmp_path / "snapshot"
    shutil.copytree(repo, dest)
    log = mm.materialize(dest, canonical_root=repo)
    assert not any(line.startswith("SKIP") for line in log), log
    assert (dest / service_dir / "libs" / expected_lib_name / "src/agent_pull_requests/__init__.py").is_file()
    assert (dest / service_dir / "libs/zdd/src/zdd/__init__.py").is_file()


def test_full_materialize_deduplicates_declared_apps_services_and_legacy_plugins(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    # Root pyproject.toml declaring apps/dispatch under [tool.copilot-extensions.python-projects].
    repo.mkdir(parents=True)
    (repo / "pyproject.toml").write_text(
        '[tool.copilot-extensions.python-projects]\n'
        'dispatch-app = "apps/dispatch"\n',
        encoding="utf-8",
    )
    shared = repo / "libs/zdd"
    (shared / "src/zdd").mkdir(parents=True)
    (shared / "src/zdd/__init__.py").write_text("SHARED = True\n", encoding="utf-8")
    (shared / "pyproject.toml").write_text('[project]\nname = "agent-zdd"\nversion = "0.1.0"\n', encoding="utf-8")

    app_dispatch = repo / "apps/dispatch"
    (app_dispatch / "src/agent_dispatch").mkdir(parents=True)
    (app_dispatch / "src/agent_dispatch/__init__.py").write_text("APP = True\n", encoding="utf-8")
    (app_dispatch / "pyproject.toml").write_text(
        '[project]\nname = "agent-dispatch"\nversion = "0.3.0"\n'
        '[tool.uv.sources]\nagent-zdd = { path = "../../libs/zdd", editable = true }\n',
        encoding="utf-8",
    )

    svc_dispatch = repo / "services/dispatch"
    (svc_dispatch / "src/dispatch_svc").mkdir(parents=True)
    (svc_dispatch / "src/dispatch_svc/__init__.py").write_text("SVC = True\n", encoding="utf-8")
    (svc_dispatch / "pyproject.toml").write_text(
        '[project]\nname = "agent-dispatch-service"\nversion = "0.3.0"\n'
        '[tool.uv.sources]\nagent-dispatch = { path = "../../apps/dispatch", editable = true }\n',
        encoding="utf-8",
    )

    legacy = repo / "plugins/agent-legacy"
    (legacy / "src/agent_legacy").mkdir(parents=True)
    (legacy / "src/agent_legacy/__init__.py").write_text("LEGACY = True\n", encoding="utf-8")
    (legacy / "pyproject.toml").write_text(
        '[project]\nname = "agent-legacy"\nversion = "0.1.0"\n'
        '[tool.uv.sources]\nagent-zdd = { path = "../../libs/zdd", editable = true }\n',
        encoding="utf-8",
    )

    dest = tmp_path / "snapshot"
    shutil.copytree(repo, dest)
    log = mm.materialize(dest, canonical_root=repo)
    assert not any(line.startswith("SKIP") for line in log), log
    # apps/dispatch must be materialized ONCE (no duplicate "already exists" SKIP or double OK).
    ok_app_zdd = [line for line in log if line.startswith("OK") and "apps" in line and "zdd" in line]
    assert len(ok_app_zdd) == 1, log
    assert (dest / "apps/dispatch/libs/zdd/src/zdd/__init__.py").is_file()
    assert (dest / "services/dispatch/libs/dispatch/src/agent_dispatch/__init__.py").is_file()
    assert (dest / "plugins/agent-legacy/libs/zdd/src/zdd/__init__.py").is_file()


def test_materialize_main_handles_apps_services_and_legacy_plugins_together(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    # Shared lib
    shared = repo / "libs/zdd"
    (shared / "src/zdd").mkdir(parents=True)
    (shared / "src/zdd/__init__.py").write_text("SHARED = True\n", encoding="utf-8")
    (shared / "pyproject.toml").write_text('[project]\nname = "agent-zdd"\nversion = "0.1.0"\n', encoding="utf-8")

    # New host app: apps/pull-requests
    app_pr = repo / "apps/pull-requests"
    (app_pr / "src/agent_pull_requests").mkdir(parents=True)
    (app_pr / "src/agent_pull_requests/__init__.py").write_text("APP = True\n", encoding="utf-8")
    (app_pr / "pyproject.toml").write_text(
        '[project]\nname = "agent-pull-requests"\nversion = "0.2.0"\n'
        '[tool.uv.sources]\nagent-zdd = { path = "../../libs/zdd", editable = true }\n',
        encoding="utf-8",
    )

    # New service directory: services/pull-requests referencing apps/pull-requests
    svc_pr = repo / "services/pull-requests"
    (svc_pr / "src/agent_pull_requests_service").mkdir(parents=True)
    (svc_pr / "src/agent_pull_requests_service/__init__.py").write_text("SVC = True\n", encoding="utf-8")
    (svc_pr / "pyproject.toml").write_text(
        '[project]\nname = "agent-pull-requests-service"\nversion = "0.2.0"\n'
        '[tool.uv.sources]\nagent-pull-requests = { path = "../../apps/pull-requests", editable = true }\n',
        encoding="utf-8",
    )

    # Legacy plugin: plugins/agent-legacy
    legacy = repo / "plugins/agent-legacy"
    (legacy / "src/agent_legacy").mkdir(parents=True)
    (legacy / "src/agent_legacy/__init__.py").write_text("LEGACY = True\n", encoding="utf-8")
    (legacy / "pyproject.toml").write_text(
        '[project]\nname = "agent-legacy"\nversion = "0.1.0"\n'
        '[tool.uv.sources]\nagent-zdd = { path = "../../libs/zdd", editable = true }\n',
        encoding="utf-8",
    )

    dest = tmp_path / "snapshot"
    shutil.copytree(repo, dest)
    log = mm.materialize_uv_editable_refs(dest, canonical_root=repo)
    assert log and not any(line.startswith("SKIP") for line in log), log

    assert (dest / "apps/pull-requests/libs/zdd/src/zdd/__init__.py").read_text(encoding="utf-8") == "SHARED = True\n"
    assert 'path = "libs/zdd"' in (dest / "apps/pull-requests/pyproject.toml").read_text(encoding="utf-8")
    assert (dest / "services/pull-requests/libs/pull-requests/src/agent_pull_requests/__init__.py").is_file()
    assert (dest / "services/pull-requests/libs/zdd/src/zdd/__init__.py").is_file()
    assert 'path = "libs/pull-requests"' in (dest / "services/pull-requests/pyproject.toml").read_text(encoding="utf-8")
    assert (dest / "plugins/agent-legacy/libs/zdd/src/zdd/__init__.py").is_file()

    # Retired directory pointers are detected across apps/, services/, and plugins/.
    for rel in (
        "apps/pull-requests/libs/old/VENDOR_POINTER.json",
        "services/pull-requests/libs/old/VENDOR_POINTER.json",
        "plugins/agent-legacy/libs/old/VENDOR_POINTER.json",
    ):
        marker = dest / rel
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("{}", encoding="utf-8")
    found_pointers = mm.find_retired_directory_pointers(dest)
    assert len(found_pointers) == 3

    # Dual-layout consumer lookup prefers apps/<domain> over legacy plugins/<name>.
    assert uer.resolve_dual_layout_consumer(repo, "agent-pull-requests") == app_pr
    assert uer.resolve_dual_layout_consumer(repo, "pull-requests") == app_pr
    assert uer.resolve_dual_layout_consumer(repo, "agent-legacy") == legacy

    # prepare_runtime_source._materialize also resolves apps/<domain> seamlessly.
    prepared = tmp_path / "prepared-pr"
    prs._materialize(repo, "agent-pull-requests", prepared)
    assert (prepared / "libs/zdd/src/zdd/__init__.py").is_file()
    assert 'path = "libs/zdd"' in (prepared / "pyproject.toml").read_text(encoding="utf-8")


def test_prose_only_guard_allows_promoted_materialized_canonical_libs_and_rejects_uncanonical(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    guard = _load_guard()
    # Canonical top-level lib: libs/agent-procutil
    canonical = tmp_path / "libs/agent-procutil"
    (canonical / "src/agent_procutil").mkdir(parents=True)
    (canonical / "src/agent_procutil/__init__.py").write_text("CANONICAL = 1\n", encoding="utf-8")
    (canonical / "pyproject.toml").write_text(
        '[project]\nname = "agent-procutil"\nversion = "0.1.0"\n', encoding="utf-8",
    )

    # Baselined legacy plugin: plugins/agent-dispatch
    plugin = tmp_path / "plugins/agent-dispatch"
    (plugin / "src/agent_dispatch").mkdir(parents=True)
    (plugin / "src/agent_dispatch/__init__.py").write_text("DISPATCH = 1\n", encoding="utf-8")
    (plugin / "pyproject.toml").write_text(
        '[project]\nname = "agent-dispatch"\nversion = "0.1.0"\n', encoding="utf-8",
    )
    baseline_path = tmp_path / "baseline.json"
    guard.write_baseline(baseline_path, {
        "plugins/agent-dispatch/pyproject.toml": "pyproject",
        "plugins/agent-dispatch/src": "src",
    })

    # Promoted main layout materializes canonical libs/agent-procutil into plugins/agent-dispatch/libs/agent-procutil.
    shutil.copytree(canonical, plugin / "libs/agent-procutil")
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 0
    # Strict mode still refuses everything under plugins/.
    assert guard.main(["--root", str(tmp_path), "--strict"]) == 1
    capsys.readouterr()

    # Drifted copy inside plugins/agent-dispatch/libs/agent-procutil/src MUST be rejected.
    (plugin / "libs/agent-procutil/src/agent_procutil/__init__.py").write_text(
        "DRIFTED = 2\n", encoding="utf-8",
    )
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 1
    assert "plugins/agent-dispatch/libs/agent-procutil/src" in capsys.readouterr().err
    shutil.rmtree(plugin / "libs/agent-procutil")
    shutil.copytree(canonical, plugin / "libs/agent-procutil")
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 0

    # Uncanonical plugins/agent-dispatch/libs/rogue/{pyproject.toml,src} MUST be rejected.
    rogue = plugin / "libs/rogue"
    (rogue / "src/rogue").mkdir(parents=True)
    (rogue / "src/rogue/__init__.py").write_text("ROGUE = True\n", encoding="utf-8")
    (rogue / "pyproject.toml").write_text('[project]\nname = "rogue"\nversion = "0.1.0"\n', encoding="utf-8")
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 1
    err = capsys.readouterr().err
    assert "plugins/agent-dispatch/libs/rogue/pyproject.toml" in err
    assert "plugins/agent-dispatch/libs/rogue/src" in err
    shutil.rmtree(rogue)

    # Canonical lib copied into a non-baselined plugin MUST still be rejected.
    shutil.copytree(canonical, tmp_path / "plugins/brand-new/libs/agent-procutil")
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 1
    err = capsys.readouterr().err
    assert "plugins/brand-new/libs/agent-procutil/pyproject.toml" in err
    assert "plugins/brand-new/libs/agent-procutil/src" in err


def test_prose_only_guard_allows_promoted_flat_module_canonical_lib_and_rejects_drift(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    guard = _load_guard()
    # Canonical flat-module library (real libs/installation-context shape: [tool.setuptools].py-modules, no src/).
    canonical = tmp_path / "libs/installation-context"
    shutil.copytree(
        REPO / "libs/installation-context",
        canonical,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".ruff_cache", "tests"),
    )
    assert not (canonical / "src").exists()

    # Baselined legacy plugin: plugins/agent-machines
    plugin = tmp_path / "plugins/agent-machines"
    (plugin / "src/agent_machines").mkdir(parents=True)
    (plugin / "src/agent_machines/__init__.py").write_text("MACHINES = 1\n", encoding="utf-8")
    (plugin / "pyproject.toml").write_text(
        '[project]\nname = "agent-machines"\nversion = "0.1.0"\n', encoding="utf-8",
    )
    baseline_path = tmp_path / "baseline.json"
    guard.write_baseline(baseline_path, {
        "plugins/agent-machines/pyproject.toml": "pyproject",
        "plugins/agent-machines/src": "src",
    })

    # Promoted copy of libs/installation-context into plugins/agent-machines/libs/installation-context PASSES.
    promoted = plugin / "libs/installation-context"
    shutil.copytree(canonical, promoted)
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 0
    # Strict mode still refuses every pyproject.toml under plugins/.
    assert guard.main(["--root", str(tmp_path), "--strict"]) == 1
    capsys.readouterr()

    # Drifting a declared flat module MUST be rejected.
    (promoted / "installation_context.py").write_text("# drifted\n", encoding="utf-8")
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 1
    assert "plugins/agent-machines/libs/installation-context/pyproject.toml" in capsys.readouterr().err
    shutil.copy2(canonical / "installation_context.py", promoted / "installation_context.py")
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 0

    # Drifting pyproject.toml MUST be rejected.
    (promoted / "pyproject.toml").write_text(
        (canonical / "pyproject.toml").read_text(encoding="utf-8") + "\n# drifted\n",
        encoding="utf-8",
    )
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 1
    assert "plugins/agent-machines/libs/installation-context/pyproject.toml" in capsys.readouterr().err
    shutil.copy2(canonical / "pyproject.toml", promoted / "pyproject.toml")
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 0

    # Deleting a declared flat module MUST be rejected.
    (promoted / "_installation_context_base.py").unlink()
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 1
    assert "plugins/agent-machines/libs/installation-context/pyproject.toml" in capsys.readouterr().err
    shutil.copy2(
        canonical / "_installation_context_base.py",
        promoted / "_installation_context_base.py",
    )

    # Sneaking an unexpected src/ directory into a flat-module copy MUST be rejected.
    (promoted / "src/sneaky").mkdir(parents=True)
    (promoted / "src/sneaky/__init__.py").write_text("SNEAKY = True\n", encoding="utf-8")
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 1
    err = capsys.readouterr().err
    assert "plugins/agent-machines/libs/installation-context/src" in err
    shutil.rmtree(promoted / "src")
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 0

    # Uncanonical flat-module lib under plugins/agent-machines/libs/rogue-flat MUST be rejected.
    rogue = plugin / "libs/rogue-flat"
    rogue.mkdir(parents=True)
    (rogue / "rogue_mod.py").write_text("ROGUE = True\n", encoding="utf-8")
    (rogue / "pyproject.toml").write_text(
        '[project]\nname = "rogue-flat"\nversion = "0.1.0"\n'
        '[tool.setuptools]\npy-modules = ["rogue_mod"]\n',
        encoding="utf-8",
    )
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 1
    assert "plugins/agent-machines/libs/rogue-flat/pyproject.toml" in capsys.readouterr().err


def test_prose_only_guard_src_layout_manifest_drift_rejected_and_materializer_rewrite_allowed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    guard = _load_guard()
    # Canonical sibling dependency: libs/agent-procutil
    procutil = tmp_path / "libs/agent-procutil"
    (procutil / "src/agent_procutil").mkdir(parents=True)
    (procutil / "src/agent_procutil/__init__.py").write_text("PROC = 1\n", encoding="utf-8")
    (procutil / "pyproject.toml").write_text(
        '[build-system]\nrequires = ["setuptools>=83.0.0"]\nbuild-backend = "setuptools.build_meta"\n'
        '[project]\nname = "agent-procutil"\nversion = "0.1.0"\n',
        encoding="utf-8",
    )

    # Canonical src-layout lib referencing ../agent-procutil with editable = true.
    canonical = tmp_path / "libs/ssh-manager"
    (canonical / "src/ssh_manager").mkdir(parents=True)
    (canonical / "src/ssh_manager/__init__.py").write_text("SSH = 1\n", encoding="utf-8")
    canonical_manifest = (
        '[build-system]\nrequires = ["setuptools>=83.0.0"]\nbuild-backend = "setuptools.build_meta"\n'
        '[project]\nname = "agent-ssh-manager"\nversion = "0.1.0"\n'
        'dependencies = ["agent-procutil"]\n'
        "[tool.uv.sources]\n"
        'agent-procutil = { path = "../agent-procutil", editable = true }\n'
    )
    (canonical / "pyproject.toml").write_text(canonical_manifest, encoding="utf-8")

    plugin = tmp_path / "plugins/agent-dispatch"
    (plugin / "src/agent_dispatch").mkdir(parents=True)
    (plugin / "src/agent_dispatch/__init__.py").write_text("DISPATCH = 1\n", encoding="utf-8")
    (plugin / "pyproject.toml").write_text(
        '[project]\nname = "agent-dispatch"\nversion = "0.1.0"\n', encoding="utf-8",
    )
    baseline_path = tmp_path / "baseline.json"
    guard.write_baseline(baseline_path, {
        "plugins/agent-dispatch/pyproject.toml": "pyproject",
        "plugins/agent-dispatch/src": "src",
    })

    promoted = plugin / "libs/ssh-manager"
    shutil.copytree(canonical, promoted)
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 0

    # Materialization-owned rewrite dropping editable = true on canonical sibling path MUST pass.
    (promoted / "pyproject.toml").write_text(
        canonical_manifest.replace(
            '{ path = "../agent-procutil", editable = true }',
            '{ path = "../agent-procutil" }',
        ),
        encoding="utf-8",
    )
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 0

    # Identical src/ bytes with changed [project].name MUST fail both manifest and src/.
    (promoted / "pyproject.toml").write_text(
        canonical_manifest.replace('name = "agent-ssh-manager"', 'name = "rogue-ssh-manager"'),
        encoding="utf-8",
    )
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 1
    err = capsys.readouterr().err
    assert "plugins/agent-dispatch/libs/ssh-manager/pyproject.toml" in err
    assert "plugins/agent-dispatch/libs/ssh-manager/src" in err

    # Identical src/ bytes with changed [build-system].build-backend MUST fail both manifest and src/.
    (promoted / "pyproject.toml").write_text(
        canonical_manifest.replace('build-backend = "setuptools.build_meta"', 'build-backend = "hatchling.build"'),
        encoding="utf-8",
    )
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 1
    err = capsys.readouterr().err
    assert "plugins/agent-dispatch/libs/ssh-manager/pyproject.toml" in err
    assert "plugins/agent-dispatch/libs/ssh-manager/src" in err

    # Rewriting [tool.uv.sources] to a different path MUST fail.
    (promoted / "pyproject.toml").write_text(
        canonical_manifest.replace(
            '{ path = "../agent-procutil", editable = true }',
            '{ path = "../rogue-lib" }',
        ),
        encoding="utf-8",
    )
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 1
    err = capsys.readouterr().err
    assert "plugins/agent-dispatch/libs/ssh-manager/pyproject.toml" in err
    assert "plugins/agent-dispatch/libs/ssh-manager/src" in err

    # Unrelated comment drift on a manifest with no materialization rewrite MUST fail.
    (promoted / "pyproject.toml").write_text(canonical_manifest + "\n# drifted\n", encoding="utf-8")
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 1
    err = capsys.readouterr().err
    assert "plugins/agent-dispatch/libs/ssh-manager/pyproject.toml" in err
    assert "plugins/agent-dispatch/libs/ssh-manager/src" in err


def test_prose_only_guard_packaged_asset_src_requires_complete_coverage_and_byte_parity(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    guard = _load_guard()
    canonical_dir = tmp_path / "libs/helper"
    canonical_dir.mkdir(parents=True)
    (canonical_dir / "helper.py").write_text("HELPER = 1\n", encoding="utf-8")
    (canonical_dir / "extra.py").write_text("EXTRA = 2\n", encoding="utf-8")

    plugin = tmp_path / "plugins/agent-worktrees"
    (plugin / "src/agent_worktrees").mkdir(parents=True)
    (plugin / "src/agent_worktrees/__init__.py").write_text("WT = 1\n", encoding="utf-8")
    (plugin / "pyproject.toml").write_text(
        '[project]\nname = "agent-worktrees"\nversion = "0.1.0"\n', encoding="utf-8",
    )
    manifest_doc = {
        "schema": "copilot-extensions.packaged-assets",
        "version": 2,
        "groups": [
            {
                "canonicalDir": "libs/helper",
                "payloadDir": "scripts/new-runtime/src/helper",
                "files": ["helper.py", "extra.py"],
            }
        ],
    }
    (plugin / "packaged-assets.json").write_text(json.dumps(manifest_doc, indent=2), encoding="utf-8")

    baseline_path = tmp_path / "baseline.json"
    guard.write_baseline(baseline_path, {
        "plugins/agent-worktrees/pyproject.toml": "pyproject",
        "plugins/agent-worktrees/src": "src",
    })

    # Complete declared-file coverage with exact byte parity PASSES.
    target_dir = plugin / "scripts/new-runtime/src/helper"
    target_dir.mkdir(parents=True)
    shutil.copy2(canonical_dir / "helper.py", target_dir / "helper.py")
    shutil.copy2(canonical_dir / "extra.py", target_dir / "extra.py")
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 0

    # Adding an unlisted sibling under scripts/new-runtime/src/ MUST be rejected!
    unlisted = plugin / "scripts/new-runtime/src/unlisted_runtime.py"
    unlisted.write_text("UNLISTED = True\n", encoding="utf-8")
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 1
    assert "plugins/agent-worktrees/scripts/new-runtime/src" in capsys.readouterr().err
    unlisted.unlink()
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 0

    # Drifting one declared file while another still matches MUST be rejected!
    (target_dir / "extra.py").write_text("EXTRA = 999\n", encoding="utf-8")
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 1
    assert "plugins/agent-worktrees/scripts/new-runtime/src" in capsys.readouterr().err
    shutil.copy2(canonical_dir / "extra.py", target_dir / "extra.py")
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 0


def test_materialize_main_materializes_installer_engine_for_undeclared_app(tmp_path: Path) -> None:
    """An undeclared app under apps/<name> (absent from root pyproject.toml) MUST still
    receive materialized installer-engine assets from materialize()."""
    repo = tmp_path / "repo"
    shutil.copytree(
        REPO / "libs/installer-engine",
        repo / "libs/installer-engine",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "tests"),
    )
    app = repo / "apps/undeclared-demo"
    (app / "src/undeclared_demo").mkdir(parents=True)
    (app / "src/undeclared_demo/__init__.py").write_text("DEMO = True\n", encoding="utf-8")
    (app / "pyproject.toml").write_text(
        '[project]\nname = "undeclared-demo"\nversion = "0.1.0"\n', encoding="utf-8",
    )
    (app / "scripts").mkdir(parents=True)
    (app / "scripts/install.ps1").write_text(
        ". (Join-Path $PSScriptRoot '..\\..\\..\\libs\\installer-engine\\installer-engine.ps1')\n",
        encoding="utf-8",
    )
    (app / "scripts/install.sh").write_text(
        '. "$SCRIPT_DIR/../../../libs/installer-engine/installer-engine.sh"\n',
        encoding="utf-8",
    )

    dest = tmp_path / "snapshot"
    shutil.copytree(repo, dest)
    log = mm.materialize(dest, canonical_root=repo)
    assert not any(line.startswith("SKIP") for line in log), log
    assert (dest / "apps/undeclared-demo/scripts/installer-engine.ps1").is_file()
    assert (dest / "apps/undeclared-demo/scripts/installer-engine.sh").is_file()
    assert "../../../libs/installer-engine" not in (
        dest / "apps/undeclared-demo/scripts/install.sh"
    ).read_text(encoding="utf-8")
    assert "..\\..\\..\\libs\\installer-engine" not in (
        dest / "apps/undeclared-demo/scripts/install.ps1"
    ).read_text(encoding="utf-8")


def test_prose_only_guard_rejects_self_referential_and_cyclic_packaged_asset_src(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    guard = _load_guard()
    plugin = tmp_path / "plugins/legacy"
    (plugin / "src/legacy").mkdir(parents=True)
    (plugin / "src/legacy/__init__.py").write_text("LEGACY = 1\n", encoding="utf-8")
    (plugin / "pyproject.toml").write_text(
        '[project]\nname = "legacy"\nversion = "0.1.0"\n', encoding="utf-8",
    )
    baseline_path = tmp_path / "baseline.json"
    guard.write_baseline(baseline_path, {
        "plugins/legacy/pyproject.toml": "pyproject",
        "plugins/legacy/src": "src",
    })

    # Case 1: Self-referential packaged-assets.json naming itself as canonicalDir MUST be rejected!
    new_rt_src = plugin / "scripts/new-runtime/src"
    new_rt_src.mkdir(parents=True)
    (new_rt_src / "new.py").write_text("SNEAKY = True\n", encoding="utf-8")
    (plugin / "packaged-assets.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.packaged-assets",
            "version": 2,
            "groups": [
                {
                    "canonicalDir": "plugins/legacy/scripts/new-runtime",
                    "payloadDir": "scripts/new-runtime",
                    "files": ["src/new.py"],
                }
            ],
        }),
        encoding="utf-8",
    )
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 1
    assert "plugins/legacy/scripts/new-runtime/src" in capsys.readouterr().err

    # Case 2: Cyclic A <-> B unbaselined plugin src/ references MUST BOTH be rejected!
    shutil.rmtree(plugin / "scripts/new-runtime")
    (plugin / "scripts/a/src").mkdir(parents=True)
    (plugin / "scripts/b/src").mkdir(parents=True)
    (plugin / "scripts/a/src/mod.py").write_text("CYCLE = 1\n", encoding="utf-8")
    (plugin / "scripts/b/src/mod.py").write_text("CYCLE = 1\n", encoding="utf-8")
    (plugin / "packaged-assets.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.packaged-assets",
            "version": 2,
            "groups": [
                {
                    "canonicalDir": "plugins/legacy/scripts/b",
                    "payloadDir": "scripts/a",
                    "files": ["src/mod.py"],
                },
                {
                    "canonicalDir": "plugins/legacy/scripts/a",
                    "payloadDir": "scripts/b",
                    "files": ["src/mod.py"],
                },
            ],
        }),
        encoding="utf-8",
    )
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 1
    err = capsys.readouterr().err
    assert "plugins/legacy/scripts/a/src" in err
    assert "plugins/legacy/scripts/b/src" in err

    # Case 3: Copying from an independently baselined plugin src/ tree (e.g. agent-bridge pattern) PASSES!
    shutil.rmtree(plugin / "scripts/a")
    shutil.rmtree(plugin / "scripts/b")
    (plugin / "scripts/mirror/src/legacy").mkdir(parents=True)
    shutil.copy2(plugin / "src/legacy/__init__.py", plugin / "scripts/mirror/src/legacy/__init__.py")
    (plugin / "packaged-assets.json").write_text(
        json.dumps({
            "schema": "copilot-extensions.packaged-assets",
            "version": 2,
            "groups": [
                {
                    "canonicalDir": "plugins/legacy/src/legacy",
                    "payloadDir": "scripts/mirror/src/legacy",
                    "files": ["__init__.py"],
                }
            ],
        }),
        encoding="utf-8",
    )
    assert guard.main(["--root", str(tmp_path), "--baseline", str(baseline_path), "--no-base"]) == 0


def test_prepare_runtime_source_skips_published_main_app_and_falls_back_to_raw_plugin(
    tmp_path: Path,
) -> None:
    """On a promoted main snapshot carrying BOTH a generated published `apps/agent-dispatch`
    (with `runtime-source.json`) AND raw `plugins/agent-dispatch`, prepare_runtime_source
    MUST skip the published app and materialize the raw plugin cleanly."""
    snapshot = tmp_path / "promoted-main"
    shutil.copytree(
        REPO / "libs/installer-engine",
        snapshot / "libs/installer-engine",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "tests"),
    )
    shutil.copytree(
        REPO / "libs/agent-procutil/src/agent_procutil",
        snapshot / "libs/agent-procutil/src/agent_procutil",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "tests"),
    )
    # Generated published application under apps/agent-dispatch (with reserved runtime-source.json).
    published_app = snapshot / "apps/agent-dispatch"
    (published_app / "src/agent_dispatch").mkdir(parents=True)
    (published_app / "src/agent_dispatch/__init__.py").write_text("PUBLISHED = True\n", encoding="utf-8")
    (published_app / "pyproject.toml").write_text(
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n', encoding="utf-8",
    )
    (published_app / "runtime-source.json").write_text('{"schema": 1}\n', encoding="utf-8")

    # Raw plugin consumer under plugins/agent-dispatch (no runtime-source.json).
    raw_plugin = snapshot / "plugins/agent-dispatch"
    (raw_plugin / "src/agent_dispatch").mkdir(parents=True)
    (raw_plugin / "src/agent_dispatch/__init__.py").write_text("RAW_PLUGIN = True\n", encoding="utf-8")
    (raw_plugin / "pyproject.toml").write_text(
        '[project]\nname = "agent-dispatch"\nversion = "1.0.0"\n', encoding="utf-8",
    )
    (raw_plugin / "scripts").mkdir(parents=True)
    (raw_plugin / "scripts/install.ps1").write_text(
        ". (Join-Path $PSScriptRoot '..\\..\\..\\libs\\installer-engine\\installer-engine.ps1')\n",
        encoding="utf-8",
    )
    (raw_plugin / "scripts/install.sh").write_text(
        '. "$SCRIPT_DIR/../../../libs/installer-engine/installer-engine.sh"\n',
        encoding="utf-8",
    )

    prepared = tmp_path / "prepared-dispatch"
    prs._materialize(snapshot, "agent-dispatch", prepared)
    assert "RAW_PLUGIN = True" in (prepared / "src/agent_dispatch/__init__.py").read_text(encoding="utf-8")
    assert not (prepared / "runtime-source.json").exists()







