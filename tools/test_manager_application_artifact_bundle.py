"""Verify that each Manager installer bundle can load its full-setup helper."""
import ast
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
MATERIALIZER = "materialize_source_applications.py"


def _materializer_groups() -> list[tuple[str, str]]:
    """Every packaged tool group that ships the application materializer."""
    return [
        (manifest, group["payloadDir"])
        for manifest in ("worktree-manager/packaged-assets.json", "plugins/agent-worktrees/packaged-assets.json")
        for group in json.loads((ROOT / manifest).read_bytes())["groups"]
        if MATERIALIZER in group["files"]
    ]


@pytest.mark.parametrize(("manifest", "payload"), _materializer_groups())
def test_packaged_materializer_imports_from_its_own_group(manifest: str, payload: str, tmp_path: Path) -> None:
    group, = (g for g in json.loads((ROOT / manifest).read_bytes())["groups"] if g["payloadDir"] == payload)
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in group["files"]:
        if name.endswith(".py"):
            shutil.copyfile(ROOT / group["canonicalDir"] / name, tools / name)
    probe = f"""
import sys
sys.path.insert(0, {str(ROOT / "libs/installer-engine")!r})
sys.path.insert(0, {str(tools)!r})
import materialize_source_applications
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", probe], cwd=tmp_path, capture_output=True, text=True, timeout=60,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr[-1500:]


def test_packaged_source_tools_ship_the_trusted_runtime_resource_inputs() -> None:
    import plugin_runtime_resources as resources

    groups = json.loads((ROOT / "worktree-manager/packaged-assets.json").read_bytes())["groups"]
    shipped = {f"{g['payloadDir']}/{name}" for g in groups for name in g["files"]}
    builders = [g for g in groups if {"plugin_runtime_resources.py", "promote_release.py"} <= set(g["files"])]
    assert builders
    for builder in builders:
        # The packaged tools resolve their trusted inputs relative to the parent of their tools directory.
        root = builder["payloadDir"].rpartition("/")[0]
        wanted = {f"{root}/libs/versioned-runtime/standalone_build.py"} | {
            f"{root}/plugins/{name}/setup.py"
            for name in (*resources.APPLICATIONS, resources.CONSUMER.name)
        }
        assert wanted <= shipped, sorted(wanted - shipped)


@pytest.mark.parametrize("provider", ["runtime-input-provider", "runtime-source-tools"])
def test_packaged_artifact_loader(provider: str, tmp_path: Path) -> None:
    groups = json.loads((ROOT / "worktree-manager/packaged-assets.json").read_bytes())["groups"]
    group, = (g for g in groups if provider in Path(g["payloadDir"]).parts
              and any(Path(name).name == "runtime_application_install.py" for name in g["files"]))
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    installer, = (Path(name) for name in group["files"] if Path(name).name == "runtime_application_install.py")
    for name in map(Path, group["files"]):
        if name.parent == installer.parent and name.suffix == ".py":
            shutil.copyfile(ROOT / group["canonicalDir"] / name, runtime / name.name)
    probe = """
import sys
from pathlib import Path
slot = Path.cwd()
runtime = slot / 'runtime'
sys.path.insert(0, str(runtime))
import runtime_application_install
helper = runtime_application_install._artifacts(slot)
assert Path(helper.__file__).samefile(runtime / 'runtime_application_artifacts.py')
assert Path(sys.modules['installer_dependency_config'].__file__).samefile(runtime / 'installer_dependency_config.py')
"""
    subprocess.run(
        [sys.executable, "-I", "-B", "-c", probe], cwd=tmp_path, check=True, timeout=30,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _knowledge_composition_group() -> tuple[Path, list[str]]:
    groups = json.loads((ROOT / "worktree-manager/packaged-assets.json").read_bytes())["groups"]
    group, = (
        g for g in groups
        if g["payloadDir"] == "scripts/runtime-source-tools/knowledge_composition"
    )
    canonical = ROOT / str(group["canonicalDir"])
    files = [str(name) for name in group["files"]]
    return canonical, files


def test_packaged_knowledge_composition_sibling_imports_are_self_contained() -> None:
    """Every sibling import inside packaged knowledge_composition assets must be packaged."""
    canonical, files = _knowledge_composition_group()
    packaged = set(files)
    allowed_external = set(sys.stdlib_module_names) | {"plugin_resolve"}
    missing: list[str] = []
    disallowed: list[str] = []

    for filename in files:
        if not filename.endswith(".py"):
            continue
        source = canonical / filename
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level > 0:
                    targets = (
                        [node.module.split(".")[0]]
                        if node.module
                        else [alias.name for alias in node.names]
                    )
                    for target in targets:
                        if f"{target}.py" not in packaged:
                            missing.append(f"{filename}:{node.lineno} -> {target}.py")
                elif node.module:
                    top = node.module.split(".")[0]
                    if top not in allowed_external:
                        disallowed.append(f"{filename}:{node.lineno} -> {node.module}")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top not in allowed_external:
                        disallowed.append(f"{filename}:{node.lineno} -> {alias.name}")

    assert missing == [], f"Unpackaged sibling imports in knowledge_composition: {missing}"
    assert disallowed == [], (
        f"Unpackaged/disallowed external imports in knowledge_composition: {disallowed}"
    )


def test_packaged_knowledge_composition_executes_isolated_with_ledger(tmp_path: Path) -> None:
    """Staged knowledge_composition assets run _compose_locked without agent_worktrees installed."""
    canonical, files = _knowledge_composition_group()
    pkg = tmp_path / "pkg" / "knowledge_composition"
    pkg.mkdir(parents=True)
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    for name in files:
        shutil.copyfile(canonical / name, pkg / name)

    fake_home = tmp_path / "home"
    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    (harness / ".github" / "copilot").mkdir(parents=True)
    (knowledge / ".github" / "copilot").mkdir(parents=True)
    (harness / ".github" / "copilot" / "settings.json").write_text(
        json.dumps({"enabledPlugins": {"agent-bridge@copilot-extensions": True}}),
        encoding="utf-8",
    )
    # Include a different copilot-extensions directory marketplace in knowledge so composition
    # would collide unless promoted_footprint_ledger.is_ledger_owned_marketplace recognizes
    # the harness entry as ledger-owned.
    knowledge_mp = {"source": {"source": "directory", "path": str(tmp_path / "knowledge-mp")}}
    (knowledge / ".github" / "copilot" / "settings.json").write_text(
        json.dumps({
            "extraKnownMarketplaces": {"copilot-extensions": knowledge_mp},
            "enabledPlugins": {"agent-dispatch@copilot-extensions": True},
        }),
        encoding="utf-8",
    )
    settings_local = harness / ".github" / "copilot" / "settings.local.json"
    promoted_entry = {"source": {"source": "directory", "path": str(tmp_path / "marketplace")}}
    settings_local.write_text(
        json.dumps({"extraKnownMarketplaces": {"copilot-extensions": promoted_entry}}),
        encoding="utf-8",
    )
    ledger_file = (
        fake_home / ".copilot-extensions" / "agent-worktrees" / "promoted-footprint-overlays.json"
    )
    ledger_file.parent.mkdir(parents=True)
    key = str(settings_local.resolve())
    if sys.platform == "win32":
        key = key.lower()
    ledger_file.write_text(
        json.dumps({
            "schema": "copilot-extensions.promoted-footprint-overlays",
            "version": 1,
            "entries": {
                key: {"marketplace": "copilot-extensions", "value": promoted_entry},
            },
        }),
        encoding="utf-8",
    )

    plugin_resolve_src = ROOT / "libs" / "plugin-resolve" / "src"
    probe = f"""
import json, sys
from pathlib import Path
sys.path.insert(0, {str(plugin_resolve_src)!r})
sys.path.insert(0, {str(tmp_path)!r})
from pkg.knowledge_composition import knowledge_overlay
knowledge_overlay._compose_locked(Path({str(harness)!r}), Path({str(knowledge)!r}))
doc = json.loads(Path({str(settings_local)!r}).read_text(encoding="utf-8"))
assert doc["enabledPlugins"]["agent-dispatch@copilot-extensions"] is True
assert doc["extraKnownMarketplaces"]["copilot-extensions"] == {promoted_entry!r}
"""
    env = {**os.environ, "HOME": str(fake_home), "USERPROFILE": str(fake_home)}
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", probe],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr[-1500:]

