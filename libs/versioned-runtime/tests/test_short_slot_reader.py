"""Published Python lookup preserves both physical slot layouts."""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest


@pytest.fixture
def runtime() -> Any:
    source = Path(__file__).resolve().parents[1] / "versioned_runtime.py"
    spec = importlib.util.spec_from_file_location("short_slot_test_runtime", source)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("kind", [
    "legacy-direct", "legacy-nested", "legacy-bundle", "short", "bad-marker", "collision",
    "missing-receipt", "mixed-incomplete",
])
def test_read_interpreter_without_enabling_short_slot_construction(
    tmp_path: Path, runtime: Any, kind: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    version = "1.2.3+source." + "a" * 40 + "." + "b" * 16
    helper = runtime._runtime_component("_short_runtime_slot")
    legacy = runtime.version_dir(tmp_path, version)
    slot = legacy if kind.startswith("legacy") else legacy.with_name(helper.short_runtime_name(version))
    prefix = slot if kind == "legacy-direct" else slot / ".venv"
    executable = prefix / runtime.SLOT_PYTHON_SUBPATHS[0]
    executable.parent.mkdir(parents=True)
    executable.touch()
    if not kind.startswith("legacy") and kind != "missing-receipt":
        (slot / helper.SHORT_RUNTIME_OWNERSHIP_FILE).write_text(json.dumps({
            "schema": "copilot-extensions.runtime-slot-ownership", "version": 1,
            "runtime": {"version": version, "root": str(slot)},
        }), encoding="utf-8")
    (slot / runtime.COMPLETE_MARKER).write_text(json.dumps({
        "version": "0.1" if kind in ("bad-marker", "mixed-incomplete") else version,
        "completed_at": "fixture", "pid": 42,
    }), encoding="utf-8")
    (tmp_path / runtime.CURRENT_VERSION_FILE).write_text(version + "\n", encoding="utf-8")
    if kind == "legacy-bundle":
        original = runtime._runtime_component

        def without_short_reader(name: str) -> Any:
            if name == "_short_runtime_slot":
                raise FileNotFoundError(name)
            return original(name)

        monkeypatch.setattr(runtime, "_runtime_component", without_short_reader)
    if kind in ("missing-receipt", "mixed-incomplete"):
        alternate = tmp_path / "versions" / "1.1.0"
        alternate_python = alternate / runtime.SLOT_PYTHON_SUBPATHS[0]
        alternate_python.parent.mkdir(parents=True)
        alternate_python.touch()
        (alternate / runtime.COMPLETE_MARKER).write_text(json.dumps({
            "version": "1.1.0", "completed_at": "fixture", "pid": 42,
        }), encoding="utf-8")
    if kind == "collision":
        legacy.mkdir()
        with pytest.raises(ValueError, match="conflicts"):
            runtime.resolve_python(tmp_path)
    elif kind == "missing-receipt":
        with pytest.raises(ValueError, match="ownership is unreadable"):
            runtime.resolve_python(tmp_path)
    else:
        assert runtime.resolve_python(tmp_path) == (None if kind in ("bad-marker", "mixed-incomplete") else executable)
    assert runtime.version_dir(tmp_path, version) == legacy
    if not kind.startswith("legacy"):
        assert slot.name not in runtime._gc_candidate_versions(tmp_path)


def test_retained_bundle_can_resolve_a_short_slot(tmp_path: Path, runtime: Any) -> None:
    root = Path(__file__).resolve().parents[3]
    script = root / "plugins/agent-worktrees/scripts/versioned_runtime.py"
    spec = importlib.util.spec_from_file_location("short_slot_retention_owner", script)
    assert spec and spec.loader
    owner = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(owner)
    keeper = tmp_path / "versions" / "1.0"
    keeper.mkdir(parents=True)
    context = script.parent / "installation-context/installation_context.py"
    owner.retain_runtime_helpers(keeper, complete=False, context_source=context)
    bootstrap = keeper / ".runtime-bootstrap"
    sibling = "_installation_slot_binding.py"
    assert (bootstrap / "installation-context" / sibling).read_bytes() == context.with_name(sibling).read_bytes()

    version = "2.0"
    helper = runtime._runtime_component("_short_runtime_slot")
    slot = keeper.parent / helper.short_runtime_name(version)
    executable = slot / ".venv" / runtime.SLOT_PYTHON_SUBPATHS[0]
    executable.parent.mkdir(parents=True)
    executable.touch()
    (slot / helper.SHORT_RUNTIME_OWNERSHIP_FILE).write_text(json.dumps({
        "schema": "copilot-extensions.runtime-slot-ownership", "version": 1,
        "runtime": {"version": version, "root": str(slot)},
    }), encoding="utf-8")
    (slot / runtime.COMPLETE_MARKER).write_text(json.dumps({
        "version": version, "completed_at": "fixture", "pid": 42,
    }), encoding="utf-8")
    (tmp_path / runtime.CURRENT_VERSION_FILE).write_text(version + "\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c",
         "import sys; from pathlib import Path; sys.path.insert(0,sys.argv[1]); "
         "import versioned_runtime as runtime; print(runtime.resolve_python(Path(sys.argv[2])))",
         str(bootstrap), str(tmp_path)],
        check=True, capture_output=True, text=True, timeout=15,
    )
    assert Path(result.stdout.strip()) == executable


@pytest.mark.parametrize(("selector", "prefix"), [("CURRENT_VERSION_FILE", "~s-"), ("LAST_KNOWN_GOOD_FILE", "~S-")])
def test_physical_slot_basename_is_not_a_legacy_selector(
    tmp_path: Path, runtime: Any, selector: str, prefix: str,
) -> None:
    name = prefix + "a" * 24
    for version in (name, "1.0"):
        slot = tmp_path / "versions" / version
        executable = slot / runtime.SLOT_PYTHON_SUBPATHS[0]
        executable.parent.mkdir(parents=True)
        executable.touch()
        (slot / runtime.COMPLETE_MARKER).write_text(json.dumps({
            "version": version, "completed_at": "fixture", "pid": 42,
        }), encoding="utf-8")
    (tmp_path / getattr(runtime, selector)).write_text(name + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="not a logical runtime selector"):
        runtime.resolve_python(tmp_path)
