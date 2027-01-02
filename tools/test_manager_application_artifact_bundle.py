"""Verify that each Manager installer bundle can load its full-setup helper."""
import ast
import json
import os
import shutil
import subprocess
import sys
import zipfile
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


@pytest.mark.parametrize(("manifest", "bundle"), [
    ("plugins/agent-worktrees/packaged-assets.json", "project-manager-release"),
    ("worktree-manager/packaged-assets.json", "runtime-input-provider"),
    ("worktree-manager/packaged-assets.json", "runtime-source-tools"),
])
def test_packaged_source_installer_imports_without_checkout(
    manifest: str, bundle: str, tmp_path: Path,
) -> None:
    prefix = Path("scripts") / bundle
    for group in json.loads((ROOT / manifest).read_bytes())["groups"]:
        payload = Path(group["payloadDir"])
        if not payload.is_relative_to(prefix):
            continue
        for name in map(Path, group["files"]):
            if name.suffix == ".py":
                target = tmp_path / payload / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / group["canonicalDir"] / name, target)
    probe = """
import shutil
import sys
from pathlib import Path
bundle = Path(sys.argv[1])
engine = bundle / "libs" / "installer-engine"
sys.path.insert(0, str(engine))
import install_source
import installer_engine_short_slot
assert Path(install_source.__file__).samefile(engine / "install_source.py")
assert Path(installer_engine_short_slot.__file__).samefile(engine / "installer_engine_short_slot.py")
runtime = bundle.parent / "prepared" / "runtime"
runtime.mkdir(parents=True)
reference = engine / "runtime_application_artifacts.py"
shutil.copyfile(reference, runtime / reference.name)
owner = installer_engine_short_slot.artifact_owner(bundle.parent / "app", runtime.parent)
assert Path(owner.__file__).samefile(reference)
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", probe, str(tmp_path / prefix)], cwd=tmp_path,
        capture_output=True, text=True, timeout=30, check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr[-2000:]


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


def test_installer_materialization_does_not_repeat_application_artifact_owner() -> None:
    from materialize_installer_engine import derived_file_pairs

    artifact = "runtime_application_artifacts.py"
    targets = {destination for _, destination in derived_file_pairs(ROOT, ROOT)}
    assert not any(target.name == artifact for target in targets)
    for manifest, prefix in (
        ("plugins/agent-worktrees/packaged-assets.json", "project-manager-release"),
        ("worktree-manager/packaged-assets.json", "runtime-input-provider"),
        ("worktree-manager/packaged-assets.json", "runtime-source-tools"),
    ):
        groups = json.loads((ROOT / manifest).read_bytes())["groups"]
        copies = [f"{group['payloadDir']}/{name}" for group in groups for name in group["files"]
                  if Path(name).name == artifact and prefix in Path(group["payloadDir"]).parts]
        assert copies == [f"scripts/{prefix}/libs/installer-engine/{artifact}"]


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
from pkg.knowledge_composition import knowledge_overlay, local_marketplace_redirects
knowledge_overlay._compose_locked(Path({str(harness)!r}), Path({str(knowledge)!r}))
doc = json.loads(Path({str(settings_local)!r}).read_text(encoding="utf-8"))
assert doc["enabledPlugins"]["agent-dispatch@copilot-extensions"] is True
assert doc["extraKnownMarketplaces"]["copilot-extensions"] == {promoted_entry!r}
knowledge = Path({str(knowledge)!r})
settings = knowledge / ".github" / "copilot" / "settings.json"
settings.write_text(json.dumps({{
    "extraKnownMarketplaces": {{"example": {{"source": {{"source": "github", "repo": "example-org/example"}}}}}},
    "enabledPlugins": {{"tool@example": True}},
}}), encoding="utf-8")
knowledge_overlay._compose_locked(Path({str(harness)!r}), knowledge)
policy = knowledge / local_marketplace_redirects.POLICY_REL
policy.parent.mkdir(parents=True)
policy.write_text(json.dumps({{
    "schema_version": 1,
    "redirects": [{{
        "id": "example-local",
        "match": {{"source": "github", "repo": "example-org/example"}},
        "target": {{"local_source_id": "example-local"}},
    }}],
}}), encoding="utf-8")
marketplace = Path({str(tmp_path / "example-marketplace")!r})
manifest = marketplace / ".claude-plugin" / "marketplace.json"
manifest.parent.mkdir(parents=True)
manifest.write_text(json.dumps({{"name": "example", "plugins": [{{"name": "tool", "source": "./plugins/tool"}}]}}), encoding="utf-8")
def local_source(suite_root, source_id):
    assert suite_root == Path.home() / ".copilot-extensions"
    assert source_id == "example-local"
    return local_marketplace_redirects.LocalMarketplace(marketplace.resolve(), {{}}, "example")
local_marketplace_redirects.load_local_marketplace = local_source
summary = knowledge_overlay._compose_locked(
    Path({str(harness)!r}), knowledge,
    read_redirect_yaml=lambda path: json.loads(path.read_text(encoding="utf-8")),
)
assert summary["redirect_diagnostics"] == []
doc = json.loads(Path({str(settings_local)!r}).read_text(encoding="utf-8"))
assert doc["extraKnownMarketplaces"]["example"] == {{"source": {{"source": "directory", "path": str(marketplace.resolve())}}}}
assert doc["enabledPlugins"]["tool@example"] is True
policy_doc = json.loads(policy.read_text(encoding="utf-8"))
policy_doc["redirects"][0]["compose_to_paired_harness"] = False
policy.write_text(json.dumps(policy_doc), encoding="utf-8")
summary = knowledge_overlay._compose_locked(
    Path({str(harness)!r}), knowledge,
    read_redirect_yaml=lambda path: json.loads(path.read_text(encoding="utf-8")),
)
assert summary["excluded_marketplaces"] == ["example"]
assert summary["excluded_enabled_plugins"] == ["tool@example"]
doc = json.loads(Path({str(settings_local)!r}).read_text(encoding="utf-8"))
assert "example" not in doc["extraKnownMarketplaces"]
assert "tool@example" not in doc["enabledPlugins"]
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


def test_packaged_knowledge_composition_migrates_self_marketplace_isolated(tmp_path: Path) -> None:
    """Staged knowledge_composition assets rewrite self-repo remotes without agent_worktrees installed."""
    canonical, files = _knowledge_composition_group()
    pkg = tmp_path / "pkg" / "knowledge_composition"
    pkg.mkdir(parents=True)
    (tmp_path / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    for name in files:
        shutil.copyfile(canonical / name, pkg / name)

    harness = tmp_path / "harness"
    knowledge = tmp_path / "knowledge"
    harness.mkdir()
    git_env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
    for git_args in (
        ["init", "--quiet"],
        ["remote", "add", "origin", "https://github.com/example-org/my-harness.git"],
    ):
        subprocess.run(
            ["git", "-C", str(harness), *git_args],
            env=git_env,
            check=True,
            capture_output=True,
            text=True,
            timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    remote = {"my-harness": {"source": {"source": "github", "repo": "example-org/my-harness"}}}
    old_enabled = {"opt-in@my-harness": True}
    (harness / ".github" / "copilot").mkdir(parents=True)
    (knowledge / ".github" / "copilot").mkdir(parents=True)
    (knowledge / ".github" / "copilot" / "settings.json").write_text(
        json.dumps({"extraKnownMarketplaces": remote, "enabledPlugins": old_enabled}),
        encoding="utf-8",
    )
    (harness / ".github" / "copilot" / "settings.json").write_text(
        json.dumps({
            "extraKnownMarketplaces": {
                "my-harness-local": {
                    "source": {"source": "directory", "path": "./.ai", "manifestName": "my-harness"},
                },
            },
            "enabledPlugins": {"opt-in@my-harness-local": False},
        }),
        encoding="utf-8",
    )
    (harness / ".ai").mkdir(parents=True)
    (harness / ".ai" / "marketplace.json").write_text(
        json.dumps({
            "name": "my-harness",
            "plugins": [{"name": "opt-in", "source": "./plugins/opt-in"}],
        }),
        encoding="utf-8",
    )
    settings_local = harness / ".github" / "copilot" / "settings.local.json"
    receipt = "_agentWorktreesKnowledgePluginOverlay"
    settings_local.write_text(
        json.dumps({
            "extraKnownMarketplaces": remote,
            "enabledPlugins": old_enabled,
            receipt: {"version": 1, "marketplaces": remote, "enabledPlugins": old_enabled},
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
first = knowledge_overlay._compose_locked(Path({str(harness)!r}), Path({str(knowledge)!r}))
assert first["changed"] is True
doc = json.loads(Path({str(settings_local)!r}).read_text(encoding="utf-8"))
expected = {{"opt-in@my-harness-local": True}}
assert doc == {{
    "extraKnownMarketplaces": {{}},
    "enabledPlugins": expected,
    {receipt!r}: {{"version": 1, "marketplaces": {{}}, "enabledPlugins": expected}},
}}
second = knowledge_overlay._compose_locked(Path({str(harness)!r}), Path({str(knowledge)!r}))
assert second["changed"] is False
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", probe],
        cwd=tmp_path,
        env=git_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert result.returncode == 0, result.stderr[-1500:]


def test_packaged_assets_manifest_import_closure_across_all_groups() -> None:
    """Every manifest file exists and all module-level relative imports are packaged."""
    groups = json.loads((ROOT / "worktree-manager/packaged-assets.json").read_bytes())["groups"]
    by_payload: dict[str, tuple[str, str]] = {}
    missing_sources: list[str] = []
    for group in groups:
        cdir = str(group["canonicalDir"])
        pdir = str(group["payloadDir"])
        for rel in group["files"]:
            src = f"{cdir}/{rel}"
            dst = f"{pdir}/{rel}"
            by_payload[dst] = (src, pdir)
            if not (ROOT / src).is_file():
                missing_sources.append(src)
    assert missing_sources == [], (
        f"Missing canonical sources in packaged-assets.json: {missing_sources}"
    )

    missing_top_level: list[str] = []
    missing_strict_subtrees: list[str] = []
    strict_prefixes = (
        "scripts/runtime-source-tools/policy/configuration_layers/",
        "scripts/runtime-source-tools/policy/configuration_context/",
        "scripts/runtime-source-tools/knowledge_composition/",
        "scripts/runtime-input-provider/libs/agent-procutil/src/agent_procutil/",
        "scripts/runtime-source-tools/libs/agent-procutil/src/agent_procutil/",
    )

    def _collect_relative_imports(
        node: ast.AST, *, in_type_checking: bool = False,
    ) -> list[tuple[int, int, str | None, list[str]]]:
        found: list[tuple[int, int, str | None, list[str]]] = []
        if isinstance(node, ast.If):
            is_tc = "TYPE_CHECKING" in ast.unparse(node.test)
            for stmt in node.body:
                found.extend(
                    _collect_relative_imports(stmt, in_type_checking=in_type_checking or is_tc)
                )
            for stmt in node.orelse:
                found.extend(_collect_relative_imports(stmt, in_type_checking=in_type_checking))
            return found
        if not in_type_checking and isinstance(node, ast.ImportFrom) and node.level > 0:
            found.append((node.lineno, node.level, node.module, [a.name for a in node.names]))
        for child in ast.iter_child_nodes(node):
            found.extend(_collect_relative_imports(child, in_type_checking=in_type_checking))
        return found

    for dst, (src, _pdir) in sorted(by_payload.items()):
        if not dst.endswith(".py"):
            continue
        src_path = ROOT / src
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
        for stmt in tree.body:
            if isinstance(stmt, ast.ImportFrom) and stmt.level > 0:
                base_src = src_path.parent
                base_dst = Path(dst).parent
                for _ in range(stmt.level - 1):
                    base_src = base_src.parent
                    base_dst = base_dst.parent
                targets = (
                    [stmt.module.split(".")[0]]
                    if stmt.module
                    else [alias.name for alias in stmt.names]
                )
                for target in targets:
                    sf = base_src / f"{target}.py"
                    sp = base_src / target / "__init__.py"
                    df = (base_dst / f"{target}.py").as_posix()
                    dp = (base_dst / target / "__init__.py").as_posix()
                    if sf.is_file() and df not in by_payload:
                        missing_top_level.append(f"{dst}:{stmt.lineno} -> {df}")
                    elif sp.is_file() and dp not in by_payload:
                        missing_top_level.append(f"{dst}:{stmt.lineno} -> {dp}")
        if dst.startswith(strict_prefixes):
            for lineno, level, mod, names in _collect_relative_imports(tree):
                base_src = src_path.parent
                base_dst = Path(dst).parent
                for _ in range(level - 1):
                    base_src = base_src.parent
                    base_dst = base_dst.parent
                targets = [mod.split(".")[0]] if mod else names
                for target in targets:
                    sf = base_src / f"{target}.py"
                    sp = base_src / target / "__init__.py"
                    df = (base_dst / f"{target}.py").as_posix()
                    dp = (base_dst / target / "__init__.py").as_posix()
                    if sf.is_file() and df not in by_payload:
                        missing_strict_subtrees.append(f"{dst}:{lineno} -> {df}")
                    elif sp.is_file() and dp not in by_payload:
                        missing_strict_subtrees.append(f"{dst}:{lineno} -> {dp}")

    assert missing_top_level == [], f"Missing module-level relative imports: {missing_top_level}"
    assert missing_strict_subtrees == [], (
        f"Missing relative imports in strict packaged subtrees: {missing_strict_subtrees}"
    )


def test_built_worktree_manager_wheel_smoke_tests_onboarding_policy_index_and_vault(
    tmp_path: Path,
) -> None:
    """Materialize packaged-assets, build a real worktree-manager wheel, and smoke-test policy."""
    import yaml

    staged_repo = tmp_path / "repo"
    staged_wm = staged_repo / "worktree-manager"
    staged_wm.mkdir(parents=True)
    for name in ("pyproject.toml", "setup.py", "packaged-assets.json"):
        shutil.copyfile(ROOT / "worktree-manager" / name, staged_wm / name)
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", "tests", ".pytest_cache")
    shutil.copytree(ROOT / "worktree-manager" / "src", staged_wm / "src", ignore=ignore)
    shutil.copytree(
        ROOT / "libs" / "versioned-runtime",
        staged_repo / "libs" / "versioned-runtime",
        ignore=ignore,
    )
    shutil.copytree(
        ROOT / "fleet-manager" / "src" / "fleet_manager",
        staged_repo / "fleet-manager" / "src" / "fleet_manager",
        ignore=ignore,
    )
    import importlib

    toml_mod = importlib.import_module("tomllib" if sys.version_info >= (3, 11) else "tomli")
    wm_meta = toml_mod.loads((ROOT / "worktree-manager/pyproject.toml").read_text(encoding="utf-8"))
    for spec in wm_meta.get("tool", {}).get("uv", {}).get("sources", {}).values():
        rel_path = spec.get("path") if isinstance(spec, dict) else None
        if not isinstance(rel_path, str):
            continue
        src_lib = (ROOT / "worktree-manager" / rel_path).resolve()
        dst_lib = (staged_wm / rel_path).resolve()
        if src_lib.is_dir() and not dst_lib.exists():
            shutil.copytree(src_lib, dst_lib, ignore=ignore)
    groups = json.loads((ROOT / "worktree-manager/packaged-assets.json").read_bytes())["groups"]
    for group in groups:
        cdir = ROOT / str(group["canonicalDir"])
        pdir = staged_wm / str(group["payloadDir"])
        for rel in group["files"]:
            dst = pdir / str(rel)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(cdir / str(rel), dst)

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    build_code = (
        "import os; "
        "from setuptools import build_meta; "
        f"os.chdir({str(staged_wm)!r}); "
        f"name = build_meta.build_wheel({str(dist_dir)!r}); "
        "print(name)"
    )
    build = subprocess.run(
        [sys.executable, "-B", "-c", build_code],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    assert build.returncode == 0, build.stderr[-2000:]
    wheels = list(dist_dir.glob("copilot_extensions_worktree_manager-*.whl"))
    assert len(wheels) == 1, f"Expected 1 built wheel, found {wheels}"

    wheel_site = tmp_path / "wheel_site"
    with zipfile.ZipFile(wheels[0]) as archive:
        names = set(archive.namelist())
        policy_prefix = "worktree_manager/_runtime_assets/scripts/runtime-source-tools/policy/"
        for expected in (
            "configuration_layers/__init__.py",
            "configuration_layers/service_federation.py",
            "configuration_context/__init__.py",
            "configuration_context/footprint.py",
            "configuration_context/readiness.py",
            "configuration_context/runtime.py",
        ):
            assert policy_prefix + expected in names, f"Missing {expected} in built wheel"
        archive.extractall(wheel_site)

    assert yaml.__file__ is not None
    yaml_parent = str(Path(yaml.__file__).resolve().parents[1])
    root = tmp_path / "suite"
    anchor = tmp_path / "control"
    companion = tmp_path / "knowledge"
    anchor.mkdir()
    companion.mkdir()
    (anchor / ".agent-worktrees").mkdir()
    (anchor / ".agent-worktrees" / "config.yaml").write_text(
        "requires_external_state_root: true\n", encoding="utf-8",
    )
    (companion / ".agent-index").mkdir()
    (companion / ".agent-index" / "config.yaml").write_text(
        "indexer:\n  machine: fixture-host\n", encoding="utf-8",
    )
    (companion / ".agent-vault.json").write_text('{"enabled": true}', encoding="utf-8")

    env = {
        **os.environ,
        "AGENT_INDEX_MACHINE": "fixture-host",
        "AGENT_INDEX_CONFIG": str(tmp_path / "machine-index.yaml"),
        "AGENT_VAULT_CONFIG": str(tmp_path / "machine-vault.json"),
    }
    for app, expected_out in (("agent-index", "host"), ("agent-vault", "configured")):
        probe = (
            "import runpy, sys; "
            f"sys.path.insert(0, {yaml_parent!r}); "
            f"sys.path.insert(0, {str(wheel_site)!r}); "
            "runpy.run_module('worktree_manager.onboarding_policy', run_name='__main__')"
        )
        run = subprocess.run(
            [
                sys.executable, "-I", "-B", "-c", probe,
                app, str(root), "control", str(anchor), str(companion), "fixture-host",
            ],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert run.returncode == 0, f"{app} failed from built wheel:\n{run.stderr[-2000:]}"
        assert run.stdout.strip() == expected_out

