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
    ["--session-id", "abc-123", "get", "machine"],
    ["--session-id=abc-123", "get", "machine"],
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
    ["get", "--session-id", "abc-123", "worktree-dir"],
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


def test_version_honors_agent_home_and_standalone_app_footprint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import app_footprint, install_root

    sandbox = tmp_path / "sandbox-home"
    legacy_root = sandbox / ".agent-worktrees"
    legacy_root.mkdir(parents=True)
    (legacy_root / "deploy-manifest.json").write_text(
        json.dumps({"deployed_at": "2026-12-10T01:02:03Z", "plugin_source": "agent-home"}),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_HOME", str(sandbox))
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(app_footprint, "current", lambda: None)

    assert install_root.install_dir() == legacy_root.resolve()
    fn = entry.select_identity_read(["--version"])
    assert fn is not None and fn() == 0
    out = capsys.readouterr().out
    assert "deployed 2026-12-10T01:02:03Z  source agent-home" in out

    app_root = tmp_path / "app-footprint"
    app_root.mkdir(parents=True)
    (app_root / "deploy-manifest.json").write_text(
        json.dumps({"deployed_at": "2026-12-11T04:05:06Z", "plugin_source": "standalone-app"}),
        encoding="utf-8",
    )

    class _FakeApp:
        root = app_root

    monkeypatch.setattr(app_footprint, "current", lambda: _FakeApp())
    assert install_root.install_dir() == app_root
    fn2 = entry.select_identity_read(["--version"])
    assert fn2 is not None and fn2() == 0
    out2 = capsys.readouterr().out
    assert "deployed 2026-12-11T04:05:06Z  source standalone-app" in out2


def test_session_qualified_get_skips_main_dispatcher_in_fresh_process(tmp_path: Path) -> None:
    src = Path(__file__).resolve().parents[1] / "src"
    libs = Path(__file__).resolve().parents[3] / "libs"
    py_path = [str(src)]
    for lib in sorted(libs.iterdir()):
        candidate = lib / "src" if (lib / "src").is_dir() else lib
        if candidate.is_dir():
            py_path.append(str(candidate))
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(py_path),
        "AGENT_HOME": str(tmp_path / "home"),
    }
    env.pop("AGENT_WORKTREES_BIND_SESSION_ID", None)
    code = (
        "import sys; "
        "from agent_worktrees.identity_read_entry import select_identity_read; "
        "fn = select_identity_read(['get', 'worktree-dir', '--session-id', 'no-such-session']); "
        "assert fn is not None; "
        "fn(); "
        "forbidden = ('agent_worktrees.__main__', 'agent_worktrees.session_binding_cli', "
        "'agent_worktrees.status_updater_cli', 'agent_worktrees.worktree_creation'); "
        "loaded = [m for m in forbidden if m in sys.modules]; "
        "assert not loaded, f'loaded heavy modules: {loaded}'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        env=env, cwd=tmp_path, capture_output=True, text=True, timeout=20,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_get_worktree_anchor_and_session_resolution_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    from agent_worktrees import sessions, tracking, worktree_identity

    anchor = tmp_path / "anchor"
    anchor.mkdir()
    (anchor / ".git").mkdir()
    wt_root = tmp_path / "sample.worktrees"
    wt_path = wt_root / "wt-1234"
    wt_path.mkdir(parents=True)
    neutral_home = tmp_path / "neutral-home"
    neutral_home.mkdir()
    local = tmp_path / "state"
    local.mkdir()
    (local / "config.yaml").write_text(yaml.safe_dump({
        "repo_name": "sample",
        "machine": "test-host",
        "repos": {"sample": {"anchor": str(anchor), "worktree_root": str(wt_root)}},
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

    # 1. Linked worktree resolution
    monkeypatch.chdir(wt_path)
    monkeypatch.setattr(entry, "_resolve_project_lightweight", lambda exp: ("sample", anchor))
    monkeypatch.setattr(worktree_identity, "_infer_worktree_id_from_cwd", lambda config: "wt-1234")
    monkeypatch.setattr(
        worktree_identity, "_worktree_path_for_id", lambda config, wid, cwd: str(wt_path) if wid == "wt-1234" else "",
    )
    for key, expected in (
        ("worktree-id", "wt-1234"),
        ("worktree-dir", str(wt_path)),
        ("session-scope-id", "wt-1234"),
        ("worktree-state-dir", str(local / "worktrees" / "wt-1234")),
    ):
        fn = entry.select_identity_read(["get", key])
        assert fn is not None and fn() == 0
        assert capsys.readouterr().out.strip() == expected
    assert (local / "worktrees" / "wt-1234").is_dir()

    # 2. Anchor checkout resolution
    monkeypatch.chdir(anchor)
    monkeypatch.setattr(worktree_identity, "_infer_worktree_id_from_cwd", lambda config: None)
    monkeypatch.setattr(entry, "_cwd_inside_project", lambda a: True)
    fn_anchor_scope = entry.select_identity_read(["get", "session-scope-id"])
    assert fn_anchor_scope is not None and fn_anchor_scope() == 0
    assert capsys.readouterr().out.strip() == "anchor-sample"
    fn_anchor_state = entry.select_identity_read(["get", "worktree-state-dir"])
    assert fn_anchor_state is not None and fn_anchor_state() == 0
    assert capsys.readouterr().out.strip() == str(local / "worktrees" / tracking.ANCHOR_ID)
    assert (local / "worktrees" / tracking.ANCHOR_ID).is_dir()

    # 3. Session-based resolution from neutral HOME cwd via scoped binding env
    monkeypatch.chdir(neutral_home)
    monkeypatch.setattr(cfg, "_ACTIVE_PROJECT", None)
    monkeypatch.setattr(entry, "_cwd_inside_project", lambda a: False)
    monkeypatch.setenv("AGENT_WORKTREES_BIND_SESSION_ID", "sess-bound")
    monkeypatch.setenv("AGENT_WORKTREES_BIND_WORKTREE_ID", "wt-1234")
    monkeypatch.setenv("AGENT_WORKTREES_BIND_PROJECT", "sample")
    fn_bound = entry.select_identity_read(["get", "worktree-dir", "--session-id", "sess-bound"])
    assert fn_bound is not None and fn_bound() == 0
    assert capsys.readouterr().out.strip() == str(wt_path)

    (local / "worktrees" / "wt-1234.yaml").write_text(yaml.safe_dump({
        "worktree_id": "wt-1234", "branch": "worktree/wt-1234", "repo": "sample",
        "sessions": [{"session_id": "sess-resumed", "started_at": "t"}],
    }), encoding="utf-8")
    cfg.set_active_project("other")
    assert entry._activate_session_binding_lightweight("sess-unrelated") is None
    assert cfg.active_project() == "other"
    with monkeypatch.context() as scoped:
        scoped.setattr(sessions, "session_cwd", lambda _sid: pytest.fail("binding should resolve"))
        fn_switched = entry.select_identity_read(
            ["get", "worktree-id", "--session-id", "sess-resumed"],
        )
        assert fn_switched is not None and fn_switched() == 0
        assert capsys.readouterr().out.strip() == "wt-1234"
        assert cfg.active_project() == "sample"

    # Unresolved session from neutral HOME cwd fails worktree-state-dir with exit 1
    monkeypatch.delenv("AGENT_WORKTREES_BIND_SESSION_ID", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_BIND_WORKTREE_ID", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_BIND_PROJECT", raising=False)
    monkeypatch.setattr(cfg, "_ACTIVE_PROJECT", None)
    monkeypatch.setattr(sessions, "session_cwd", lambda sid: None)
    monkeypatch.setattr(tracking, "find_worktree_id_by_session", lambda sid: None)
    monkeypatch.setattr(entry, "_activate_project_for_path_lightweight", lambda p: cfg.set_active_project("sample"))
    fn_unresolved = entry.select_identity_read(["get", "worktree-state-dir", "--session-id", "sess-missing"])
    assert fn_unresolved is not None and fn_unresolved() == 1
    assert "Cannot resolve state directory for session" in capsys.readouterr().out


def test_real_project_resolution_and_cli_worktree_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    """Exercise un-monkeypatched _resolve_project_lightweight / _cwd_inside_project
    and real git worktree resolution, asserting output parity with context_cli.cmd_get
    across worktree, anchor, explicit --project, and discovery-fallback branches."""
    import argparse
    from agent_worktrees import __main__ as main_mod
    from agent_worktrees import context_cli, invocation_project, record_config, worktree_identity

    # conftest._assume_valid_claimant_worktree stubs worktree_identity._infer_worktree_id_from_cwd;
    # restore the real helper so both identity_read_entry and context_cli.cmd_get run unstubbed.
    monkeypatch.setattr(
        worktree_identity,
        "_infer_worktree_id_from_cwd",
        getattr(main_mod, "_infer_worktree_id_from_cwd"),
    )

    anchor = tmp_path / "anchor"
    anchor.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=anchor, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.test"], cwd=anchor, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=anchor, check=True, capture_output=True)
    (anchor / "README.md").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=anchor, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=anchor, check=True, capture_output=True)
    wt_root = tmp_path / "sample.worktrees"
    wt_root.mkdir()
    wt_path = wt_root / "wt-9999"
    subprocess.run(
        ["git", "worktree", "add", "-b", "worktree/wt-9999", str(wt_path)],
        cwd=anchor, check=True, capture_output=True,
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    local = tmp_path / "state"
    local.mkdir()
    (local / "config.yaml").write_text(yaml.safe_dump({
        "repo_name": "sample",
        "machine": "parity-host",
        "repos": {"sample": {"anchor": str(anchor), "worktree_root": str(wt_root)}},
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
    monkeypatch.setattr(invocation_project, "_anchor_for_project", lambda name: anchor if name == "sample" else None)
    monkeypatch.setattr(invocation_project, "_resolve_active_project", lambda explicit: ("sample", anchor))
    monkeypatch.setattr(record_config, "metadata_project", lambda cwd=None: None)
    monkeypatch.setattr(main_mod, "_cwd_is_inside_project", invocation_project._cwd_is_inside_project)

    # 1. Explicit --project from outside cwd exercises _resolve_project_lightweight + _cwd_inside_project
    monkeypatch.chdir(outside)
    fn_explicit = entry.select_identity_read(["--project", "sample", "get", "machine"])
    assert fn_explicit is not None and fn_explicit() == 0
    assert capsys.readouterr().out.strip() == "parity-host"
    assert Path.cwd().resolve() == anchor.resolve()

    # 2. Anchor checkout + discovery fallback (metadata_project -> None)
    monkeypatch.chdir(anchor)
    for key in ("project", "machine", "worktree-id", "worktree-dir", "session-scope-id", "worktree-state-dir"):
        monkeypatch.setattr(cfg, "_ACTIVE_PROJECT", None)
        fn = entry.select_identity_read(["get", key])
        assert fn is not None
        fast_rc = fn()
        fast_out = capsys.readouterr().out
        cfg.set_active_project("sample")
        full_rc = context_cli.cmd_get(argparse.Namespace(key=key, session_id=None))
        full_out = capsys.readouterr().out
        assert (fast_rc, fast_out) == (full_rc, full_out), f"anchor mismatch for {key}"

    # 3. Linked git worktree CLI parity against context_cli.cmd_get
    monkeypatch.chdir(wt_path)
    for key in ("project", "machine", "worktree-id", "worktree-dir", "session-scope-id", "worktree-state-dir"):
        monkeypatch.setattr(cfg, "_ACTIVE_PROJECT", None)
        fn = entry.select_identity_read(["get", key])
        assert fn is not None
        fast_rc = fn()
        fast_out = capsys.readouterr().out
        cfg.set_active_project("sample")
        full_rc = context_cli.cmd_get(argparse.Namespace(key=key, session_id=None))
        full_out = capsys.readouterr().out
        assert (fast_rc, fast_out) == (full_rc, full_out), f"worktree mismatch for {key}"
    # Confirm linked worktree actually resolved wt-9999 (not empty)
    monkeypatch.setattr(cfg, "_ACTIVE_PROJECT", None)
    fn_wid = entry.select_identity_read(["get", "worktree-id"])
    assert fn_wid is not None and fn_wid() == 0
    assert capsys.readouterr().out.strip() == "wt-9999"

