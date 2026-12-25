from __future__ import annotations

from pathlib import Path
import sys
import types
from typing import Any

import application_sources as sources
import build_python_artifacts as artifacts
import pytest


@pytest.mark.parametrize("adopter", [False, True])
def test_only_the_suite_agent_containers_project_builds_containers_runtime_inputs(
    adopter: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tmp_path / "agent-containers"
    project.mkdir()
    (project / "pyproject.toml").write_text('[project]\nname = "agent-containers"\n', encoding="utf-8")
    monkeypatch.setattr(sources, "artifact_project", lambda _repo, _name: (project, {"name": "agent-containers"}))
    monkeypatch.setattr(artifacts, "resolve_vendored_libs", lambda _directory: [])
    monkeypatch.setattr(artifacts, "build_source_artifacts", lambda **_options: {"built": True})
    inputs: list[Path] = []
    resources = types.ModuleType("plugin_runtime_resources")
    resources.build_inputs = lambda directory, *, root: inputs.append(directory)  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "plugin_runtime_resources", resources)

    def build() -> dict[str, Any]:
        return artifacts.build_plugin_artifacts("agent-containers", out_dir=tmp_path / "out")

    if adopter:
        with sources.adopter_sources():
            assert build() == {"built": True}
        assert inputs == []
    else:
        assert build() == {"built": True}
        assert inputs == [project]
