"""Compatibility misses select a verified release toolkit, never the candidate checkout."""
from __future__ import annotations

import json
import time
from pathlib import Path, PurePosixPath

import pytest

from test_promoted_footprint import _commit_all, _git, _init_repo, _pipeline_state
from worktree_manager import promoted_footprint, runtime_build_toolkit as toolkit
from worktree_manager import runtime_source_prepare as preparation, source_config
from worktree_manager.runtime_source import ResolvedSource, SourceAcquisitionError
from worktree_manager.runtime_source_config import RuntimeSource


_SIBLING = "services/index/_build_runtime_resource.py"
_OPTIONAL_SIBLING = "services/pr/_build_runtime_resource.py"


@pytest.mark.parametrize(("directory", "owners"), [
    ("runtime-source-tools", toolkit._BUILDERS),
    ("runtime-input-provider", toolkit.MANAGER_WHEEL_BUILDERS),
])
def test_installed_toolkit_retains_its_compatibility_inputs(
    directory: str, owners: tuple[str, ...],
) -> None:
    manager = Path(__file__).resolve().parents[1]
    declaration = json.loads((manager / "packaged-assets.json").read_text(encoding="utf-8"))
    prefix = PurePosixPath("scripts") / directory
    retained = {
        (PurePosixPath(group["payloadDir"]) / name).relative_to(prefix).as_posix()
        for group in declaration["groups"]
        if PurePosixPath(group["payloadDir"]).is_relative_to(prefix)
        for name in group["files"]
    }
    assert not set(owners) - retained


def _write(root: Path, relative: str, data: bytes) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def _release(root: Path, description: str) -> ResolvedSource:
    previous = _git(root, "rev-parse", "HEAD")
    # The release state changes at each promotion, even when the helper did not.
    _write(root, promoted_footprint.PIPELINE_STATE_PATH, json.dumps(
        _pipeline_state(dev_head=previous, main_before=previous),
    ).encode())
    commit = _commit_all(root, description)
    tree = _git(root, "rev-parse", "HEAD^{tree}")
    return ResolvedSource(RuntimeSource("main", str(root)), root, commit, tree, commit, commit)


def _authority(tmp_path: Path) -> tuple[Path, Path, ResolvedSource]:
    repo = tmp_path / "source"
    _init_repo(repo)
    _git(repo, "config", "core.autocrlf", "false")
    _commit_all(repo, "initial main")
    tools = tmp_path / "bundled"
    relative = "tools/prepare_runtime_source.py"
    for root in (repo, tools):
        _write(root, toolkit._HELPER, b"# first verified helper\n")
        _write(root, _SIBLING, b"# first verified selector\n")
        _write(root, relative, b"# preparation owner\n")
    return repo, tools / relative, _release(repo, "bridge")


@pytest.mark.parametrize("changed", [toolkit._HELPER, _SIBLING, _OPTIONAL_SIBLING])
@pytest.mark.parametrize("stage", ["suite", "manager"])
def test_update_preparation_misses_fast_path_and_uses_verified_release_toolkit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: str, stage: str,
) -> None:
    repo, bundled, bridge = _authority(tmp_path)
    monkeypatch.setattr(source_config, "DEFAULT_REPO", str(repo))
    with toolkit.release_preparer(bundled, bridge, tmp_path, deadline=time.monotonic() + 30) as selected:
        assert selected == bundled

    _write(repo, changed, b"# second independently admitted input\n")
    rotated = _release(repo, "rotation")
    # Read the selected object, not unrelated modifications to the checkout.
    _write(repo, changed, b"# unrelated working-tree edit\n")
    invoked: list[Path] = []

    def prepare(selected: Path, source: ResolvedSource, *args: object, **kwargs: object) -> Path:
        assert source is rotated and selected != bundled and selected.is_file()
        assert (selected.parents[1] / changed).read_bytes() == b"# second independently admitted input\n"
        invoked.append(selected)
        return tmp_path / "receipt"

    output = tmp_path / "output"
    names = ("agent-pull-requests-service",) if changed == _OPTIONAL_SIBLING else ("worktree-manager",)
    if changed == _OPTIONAL_SIBLING:
        with toolkit.release_preparer(bundled, rotated, tmp_path, deadline=time.monotonic() + 30) as selected:
            assert selected == bundled
    result: object
    if stage == "suite":
        monkeypatch.setattr(preparation, "_prepare_applications", prepare)
        result = preparation.prepare_applications(
            bundled, rotated, names, output, deadline=time.monotonic() + 60,
        )
    else:
        monkeypatch.setattr(preparation, "_prepare_footprint", prepare)
        result = preparation.prepare_footprint(
            bundled, rotated, output, applications=names, deadline=time.monotonic() + 60,
        )
    assert result == tmp_path / "receipt"
    assert len(invoked) == 1 and not invoked[0].exists()


@pytest.mark.parametrize("changed", [toolkit._HELPER, _SIBLING, _OPTIONAL_SIBLING])
@pytest.mark.parametrize("stage", ["suite", "manager"])
def test_rotation_does_not_admit_a_toolkit_from_the_candidate_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: str, stage: str,
) -> None:
    repo, bundled, _ = _authority(tmp_path)
    monkeypatch.setattr(source_config, "DEFAULT_REPO", str(repo))
    candidate = tmp_path / "other"
    _init_repo(candidate)
    _commit_all(candidate, "independent history")
    _write(candidate, changed, b"# not in the release authority\n")
    source = _release(candidate, "unverified candidate")
    output = tmp_path / "output"
    deadline = time.monotonic() + 60
    names = ("agent-pull-requests-service",) if changed == _OPTIONAL_SIBLING else ("worktree-manager",)
    with pytest.raises(SourceAcquisitionError):
        if stage == "suite":
            preparation.prepare_applications(bundled, source, names, output, deadline=deadline)
        else:
            preparation.prepare_footprint(bundled, source, output, applications=names, deadline=deadline)
    assert not output.exists()
