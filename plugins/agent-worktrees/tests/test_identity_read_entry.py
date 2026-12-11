"""Lazy early-entry tests for read-only ``--version`` and ``get`` queries (#11801)."""

from __future__ import annotations

import builtins
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from agent_worktrees import config as cfg
from agent_worktrees import identity_read_entry as entry
from agent_worktrees import repos


@pytest.mark.parametrize("argv", [
    [],
    ["--version", "--source"],
    ["--version", "--check"],
    ["-V", "--source"],
    ["--help"],
    ["get"],
    ["get", "--help"],
    ["get", "machine", "extra"],
    ["get", "machine", "--unknown"],
    ["get", "machine", "--project"],
    ["--project", "", "get", "machine"],
    ["--project", "a", "--project", "b", "get", "machine"],
    ["get", "machine", "--session-id"],
    ["get", "machine", "--session-id", "a", "--session-id", "b"],
    ["list", "--json"],
])
def test_unselected_forms_decline_without_imports_or_cwd(
    monkeypatch: pytest.MonkeyPatch, argv: list[str],
) -> None:
    def forbidden(*args: object, **kwargs: object) -> object:
        raise AssertionError("selector performed an effect")

    with monkeypatch.context() as guarded:
        guarded.setattr(builtins, "open", forbidden)
        guarded.setattr(Path, "cwd", forbidden)
        guarded.setattr(builtins, "__import__", forbidden)
        assert entry.select_identity_read(argv) is None


@pytest.mark.parametrize("argv", [
    ["--version"],
    ["-V"],
    ["agent-worktrees", "--version"],
    ["get", "machine"],
    ["get", "project"],
    ["-p", "sample", "get", "machine"],
    ["--project", "sample", "get", "session-scope-id"],
    ["--project=sample", "get", "worktree-id"],
    ["get", "worktree-dir", "--session-id", "abc-123"],
    ["get", "worktree-dir", "--session-id=abc-123"],
    ["agent-worktrees", "get", "keys"],
])
def test_supported_forms_select_without_eager_effects(
    monkeypatch: pytest.MonkeyPatch, argv: list[str],
) -> None:
    with monkeypatch.context() as guarded:
        guarded.setattr(Path, "cwd", lambda: pytest.fail("eager cwd read"))
        guarded.setattr(builtins, "__import__", lambda *a, **k: pytest.fail("eager import"))
        selected = entry.select_identity_read(argv)
    assert callable(selected)


def test_version_fast_path_skips_lifecycle_modules() -> None:
    src = Path(__file__).resolve().parents[1] / "src"
    libs = Path(__file__).resolve().parents[3] / "libs"
    py_path = [str(src)]
    for lib in sorted(libs.iterdir()):
        candidate = lib / "src" if (lib / "src").is_dir() else lib
        if candidate.is_dir():
            py_path.append(str(candidate))
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(py_path)}
    code = (
        "import sys; sys.argv = ['agent-worktrees', '--version']; "
        "from agent_worktrees.identity_read_entry import select_identity_read; "
        "fn = select_identity_read(sys.argv[1:]); assert fn is not None; "
        "rc = fn(); assert rc == 0; "
        "forbidden = ('agent_worktrees.__main__', 'agent_worktrees.worktree_creation', "
        "'agent_worktrees.handoff_cutover', 'agent_worktrees.prune', 'agent_worktrees.pr_ops', "
        "'agent_worktrees.worktree_status_audit'); "
        "loaded = [m for m in forbidden if m in sys.modules]; "
        "assert not loaded, f'loaded heavy modules: {loaded}'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env, capture_output=True, text=True, timeout=20,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout.startswith("agent-worktrees ")


def test_get_project_and_machine_skip_heavy_lifecycle_modules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    anchor = tmp_path / "anchor"
    anchor.mkdir()
    (anchor / ".git").mkdir()
    local = tmp_path / "state"
    local.mkdir()
    (local / "config.yaml").write_text(yaml.safe_dump({
        "repo_name": "sample",
        "machine": "test-host",
        "repos": {"sample": {"anchor": str(anchor)}},
    }), encoding="utf-8")
    registry = repos.ReposRegistry(repos={
        "sample": repos.RepoEntry(
            name="sample",
            remote="https://example.test/owner/sample.git",
            paths={p: str(anchor) for p in ("windows", "linux", "wsl")},
        ),
    })
    monkeypatch.setattr(repos, "read_registry", lambda **kwargs: registry)
    monkeypatch.setattr(cfg, "project_dir", lambda project=None: local)
    monkeypatch.setattr(cfg, "global_config_path", lambda: tmp_path / "missing.yaml")
    monkeypatch.setattr(cfg, "_load_inrepo_config", lambda *a, **k: {})
    monkeypatch.setattr(cfg, "_ACTIVE_PROJECT", None)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.chdir(anchor)

    selected = entry.select_identity_read(["get", "project"])
    assert selected is not None
    assert selected() == 0
    assert capsys.readouterr().out.strip() == "sample"

    selected_unknown = entry.select_identity_read(["get", "no-such-key"])
    assert selected_unknown is not None
    assert selected_unknown() == 1
    captured = capsys.readouterr()
    assert "Unknown key" in (captured.out + captured.err)


def test_get_keys_and_capabilities_emit_expected_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    anchor = tmp_path / "anchor"
    anchor.mkdir()
    (anchor / ".git").mkdir()
    local = tmp_path / "state"
    local.mkdir()
    (local / "config.yaml").write_text(yaml.safe_dump({
        "repo_name": "sample",
        "machine": "test-host",
        "repos": {"sample": {"anchor": str(anchor)}},
    }), encoding="utf-8")
    registry = repos.ReposRegistry(repos={
        "sample": repos.RepoEntry(
            name="sample",
            remote="https://example.test/owner/sample.git",
            paths={p: str(anchor) for p in ("windows", "linux", "wsl")},
        ),
    })
    monkeypatch.setattr(repos, "read_registry", lambda **kwargs: registry)
    monkeypatch.setattr(cfg, "project_dir", lambda project=None: local)
    monkeypatch.setattr(cfg, "global_config_path", lambda: tmp_path / "missing.yaml")
    monkeypatch.setattr(cfg, "_load_inrepo_config", lambda *a, **k: {})
    monkeypatch.setattr(cfg, "_ACTIVE_PROJECT", None)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.chdir(anchor)

    selected = entry.select_identity_read(["get", "keys"])
    assert selected is not None and selected() == 0
    out = capsys.readouterr().out
    assert "session-scope-id" in out and "worktree-id" in out

    selected_cap = entry.select_identity_read(["get", "finalize-retention"])
    assert selected_cap is not None and selected_cap() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema"] == "agent-worktrees.finalize-retention"
