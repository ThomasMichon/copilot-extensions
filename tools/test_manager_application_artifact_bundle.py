"""Verify that each Manager installer bundle can load its full-setup helper."""
import json
from pathlib import Path
import shutil
import subprocess
import sys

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
