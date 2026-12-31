"""Regression tests for tools/check-bridge-release-footprint.py."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "check_bridge_release_footprint", ROOT / "tools" / "check-bridge-release-footprint.py"
)
assert _SPEC is not None and _SPEC.loader is not None
guard = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(guard)

BRIDGE = guard.BRIDGE


def _fixture(tmp_path: Path) -> Path:
    excluded = {f"{BRIDGE}/{name}": "dev-only" for name in guard.DEV_ONLY}
    policy = tmp_path / guard.scope_io.POLICY_PATH
    policy.parent.mkdir(parents=True)
    policy.write_text(json.dumps({
        "schema": "copilot-extensions.promotion-release-scope/v1",
        "release_roots": ["plugins", "libs", "tools"], "excluded": excluded,
    }), encoding="utf-8")
    plugin = tmp_path / BRIDGE
    (plugin / "src").mkdir(parents=True)
    (plugin / "src" / "main.py").write_text("x" * 10, encoding="utf-8")
    (plugin / "tests").mkdir()
    (plugin / "tests" / "test_main.py").write_text("y" * 1000, encoding="utf-8")
    (plugin / "pyproject.toml").write_text("[project]\nname = 'b'\n", encoding="utf-8")
    (plugin / "plugin.json").write_text(json.dumps({"skills": "src/"}), encoding="utf-8")
    return tmp_path


def test_bare_directory_declaration_is_a_runtime_reference() -> None:
    manifest = json.loads((ROOT / BRIDGE / "plugin.json").read_text(encoding="utf-8"))
    assert "skills/" in json.dumps(manifest)
    assert f"{BRIDGE}/skills" in guard.manifest_references(ROOT)


def test_problems_enforces_the_byte_budget(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    budget = guard.RELEASED_BYTE_BUDGET
    assert guard.problems(root, {f"{BRIDGE}/src/main.py": budget - 1}) == []
    over = guard.problems(root, {f"{BRIDGE}/src/main.py": budget - 1, f"{BRIDGE}/x": 1})
    assert over == [f"released {BRIDGE} is {budget} bytes; budget is {budget}"]


def test_problems_requires_dev_only_trees_to_stay_excluded(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    policy = root / guard.scope_io.POLICY_PATH
    data = json.loads(policy.read_text(encoding="utf-8"))
    del data["excluded"][f"{BRIDGE}/tests"]
    policy.write_text(json.dumps(data), encoding="utf-8")
    assert f"{BRIDGE}/tests must stay excluded from Main" in guard.problems(root, {})


def test_composed_sizes_count_generated_copies_but_not_excluded_bytes(tmp_path: Path) -> None:
    root = _fixture(tmp_path)

    def compose(dest: Path) -> list[str]:
        assert not (dest / BRIDGE / "tests").exists()
        (dest / BRIDGE / "scripts").mkdir()
        (dest / BRIDGE / "scripts" / "installer.py").write_text("z" * 100, encoding="utf-8")
        (dest / BRIDGE / "tests" / "generated").mkdir(parents=True)
        (dest / BRIDGE / "tests" / "generated" / "copy.py").write_text("w" * 5000, encoding="utf-8")
        return ["OK generated"]

    tracked = [f"{BRIDGE}/src/main.py", f"{BRIDGE}/tests/test_main.py", f"{BRIDGE}/pyproject.toml"]
    sizes, _refs = guard.compose_bridge(root, tracked, compose)
    assert sizes[f"{BRIDGE}/scripts/installer.py"] == 100
    assert sizes[f"{BRIDGE}/src/main.py"] == 10
    assert not any("/tests/" in path for path in sizes)


def test_composed_sizes_refuse_a_skipped_materialization(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    try:
        guard.compose_bridge(root, [f"{BRIDGE}/src/main.py"], lambda _dest: ["SKIP missing asset"])
    except RuntimeError as error:
        assert "missing asset" in str(error)
    else:
        raise AssertionError("a SKIP must not produce a size")


def _exclude(root: Path, path: str) -> None:
    policy = root / guard.scope_io.POLICY_PATH
    data = json.loads(policy.read_text(encoding="utf-8"))
    data["excluded"][path] = "dev-only"
    policy.write_text(json.dumps(data), encoding="utf-8")


def test_excluded_generated_asset_destination_is_reported(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    assets = "src/agent_bridge/receiving_assets/mux"
    (root / BRIDGE / "launch-wrapper-assets.json").write_text(
        json.dumps({"payloadDir": assets}), encoding="utf-8")
    _exclude(root, f"{BRIDGE}/{assets}")

    def compose(dest: Path) -> list[str]:
        (dest / BRIDGE / assets).mkdir(parents=True)
        (dest / BRIDGE / assets / "launch.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        return ["OK generated"]

    tracked = [f"{BRIDGE}/{name}" for name in (
        "src/main.py", "pyproject.toml", "plugin.json", "launch-wrapper-assets.json")]
    assert f"{BRIDGE}/{assets}" not in guard.manifest_references(root)
    sizes, refs = guard.compose_bridge(root, tracked, compose)
    assert f"Bridge runtime path is not released: {BRIDGE}/{assets}" in guard.problems(root, sizes, refs)


def test_excluded_vendored_dependency_is_reported(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    (root / "libs" / "zdd").mkdir(parents=True)
    (root / BRIDGE / "pyproject.toml").write_text(
        "[tool.uv.sources]\nzdd = { path = \"../../libs/zdd\" }\n", encoding="utf-8")
    _exclude(root, f"{BRIDGE}/libs/zdd")

    def compose(dest: Path) -> list[str]:
        (dest / BRIDGE / "libs" / "zdd").mkdir(parents=True)
        (dest / BRIDGE / "libs" / "zdd" / "zdd.py").write_text("x", encoding="utf-8")
        (dest / BRIDGE / "pyproject.toml").write_text(
            "[tool.uv.sources]\nzdd = { path = \"libs/zdd\" }\n", encoding="utf-8")
        return ["OK vendored"]

    tracked = [f"{BRIDGE}/{name}" for name in ("src/main.py", "pyproject.toml", "plugin.json")]
    assert guard.problems(root, {}) == []
    sizes, refs = guard.compose_bridge(root, tracked, compose)
    assert f"Bridge runtime path is not released: {BRIDGE}/libs/zdd" in guard.problems(root, sizes, refs)


def test_excluded_individual_asset_file_is_reported(tmp_path: Path) -> None:
    root = _fixture(tmp_path)
    assets = "src/agent_bridge/receiving_assets/mux"
    (root / "worktree-manager" / "bin").mkdir(parents=True)
    (root / "worktree-manager" / "bin" / "pane-wrapper.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (root / BRIDGE / "launch-wrapper-assets.json").write_text(json.dumps({
        "canonicalDir": "worktree-manager/bin", "payloadDir": assets, "files": ["pane-wrapper.sh"],
    }), encoding="utf-8")
    wrapper = f"{BRIDGE}/{assets}/pane-wrapper.sh"
    _exclude(root, wrapper)

    def compose(dest: Path) -> list[str]:
        (dest / BRIDGE / assets).mkdir(parents=True)
        (dest / BRIDGE / assets / "pane-wrapper.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        return ["OK generated"]

    tracked = [f"{BRIDGE}/{name}" for name in (
        "src/main.py", "pyproject.toml", "plugin.json", "launch-wrapper-assets.json")]
    assert "worktree-manager/bin/pane-wrapper.sh" in guard.manifest_references(root)
    sizes, refs = guard.compose_bridge(root, tracked, compose)
    assert f"Bridge runtime path is not released: {wrapper}" in guard.problems(root, sizes, refs)


def test_pr_gate_includes_manifest_asset_sources_and_runs_conservatively() -> None:
    for source in (
        "plugins/agent-worktrees/src/agent_worktrees/mux_prerequisite.py",
        "plugins/agent-remote-driver/bin/list-sessions.mjs",
        "docs/patterns/entity-relationship-model.md",
    ):
        assert guard.needed(ROOT, "pull_request", [source]), source
    assert not guard.needed(ROOT, "pull_request", ["docs/README.md", "plugins/other/x.py"])
    assert guard.needed(ROOT, "pull_request", None)
    assert guard.needed(ROOT, "push", [])
