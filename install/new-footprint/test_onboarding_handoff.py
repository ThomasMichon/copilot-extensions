"""Cold capability checks must use the incoming executor, not the bootstrap kit."""
from pathlib import Path
import subprocess
from unittest.mock import patch

import pytest

import onboard


def test_fresh_clone_resolves_remote_branch_and_refuses_ambiguous_tag(tmp_path: Path) -> None:
    from worktree_manager.bootstrap_harness import _git

    source, clone = tmp_path / "source", tmp_path / "clone"
    source.mkdir()
    _git(source, "init", "-q", "-b", "main")
    _git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "commit", "-q", "--allow-empty", "-m", "baseline")
    _git(source, "checkout", "-qb", "topic")
    _git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
         "commit", "-q", "--allow-empty", "-m", "topic")
    tip = _git(source, "rev-parse", "HEAD")
    _git(source, "checkout", "-q", "main")
    _git(tmp_path, "clone", "-q", "--no-checkout", str(source), str(clone))
    assert onboard.resolve_commit(clone, "topic") == tip
    _git(clone, "tag", "topic", "HEAD")
    with pytest.raises(ValueError, match="Ambiguous"):
        onboard.resolve_commit(clone, "topic")
    assert onboard.resolve_commit(clone, "refs/heads/topic") == tip
    assert onboard.resolve_commit(clone, "refs/tags/topic") == _git(source, "rev-parse", "HEAD")


def test_select_each_harness_independently(tmp_path: Path) -> None:
    anchors = {name: tmp_path / name for name in ("default", "other", "bound")}
    choices = [("explicit", "example/one"), ("portable", "example/two"), ("local", "retained")]
    with patch("worktree_manager.bootstrap_harness._git", return_value=""), patch(
        "worktree_manager.bootstrap_pairing.select", side_effect=choices,
    ) as select:
        result = onboard.selected_companions(tmp_path, "default", anchors, "example/one", tmp_path)
    assert result == {"default": "example/one", "other": "example/two"}
    assert [(call.args[0].parent.name, call.args[2]) for call in select.call_args_list] == [
        ("default", "example/one"), ("other", None), ("bound", None),
    ]


@pytest.mark.parametrize("exit_code", [0, 1])
def test_probe_uses_incoming_environment(tmp_path: Path, exit_code: int) -> None:
    python = tmp_path / "executor" / "python"
    env = {"UV_OFFLINE": "1"}
    with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], exit_code)) as run:
        if exit_code:
            with pytest.raises(RuntimeError, match="no app slots staged"):
                onboard.require_onboarding(python, env)
        else:
            onboard.require_onboarding(python, env)
        assert run.call_args.args[0][:3] == [str(python), "-I", "-B"]
        assert run.call_args.kwargs["env"] == env
        assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("remote", [
    "https://github.com/example/knowledge",
    "https://dev.azure.com/example/project/_git/knowledge",
])
def test_selected_repository_needs_no_visibility_api(tmp_path: Path, remote: str) -> None:
    (tmp_path / "registry").mkdir()
    argv = ["onboard", "--root", str(tmp_path), "--workspace", str(tmp_path),
            "--srcroot", str(tmp_path), "--knowledge-repo", remote]
    with patch("sys.argv", argv), \
            patch("worktree_manager.bootstrap_harness.refresh_registrations", return_value=tmp_path), \
            patch("worktree_manager.registered_suite.registrations", return_value=("h", {"h": tmp_path})), \
            patch.object(onboard, "selected_companions", return_value={"h": remote}), \
            patch.object(subprocess, "run", side_effect=AssertionError("unexpected provider lookup")), \
            patch("worktree_manager.runtime_source_repository.read", side_effect=LookupError("source selection")), \
            pytest.raises(LookupError, match="source selection"):
        onboard.main()


def test_onboard_refuses_raw_source_commit_before_release_preparation(tmp_path: Path) -> None:
    from worktree_manager import promoted_footprint
    from worktree_manager.bootstrap_harness import _git

    source = tmp_path / "source-repo"
    source.mkdir()
    _git(source, "init", "-q", "-b", "main")
    _git(source, "config", "user.name", "Fixture")
    _git(source, "config", "user.email", "fixture@example.invalid")
    (source / ".changefiles").mkdir()
    (source / ".changefiles" / "raw.json").write_text("{}", encoding="utf-8")
    _git(source, "add", "-A")
    _git(source, "commit", "-q", "-m", "unpromoted dev tree")

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    root = tmp_path / "root"
    root.mkdir()
    argv = ["onboard", "--root", str(root), "--workspace", str(workspace), "--srcroot", str(tmp_path)]

    def fake_clone(_cwd: Path, *args: str) -> str:
        if args and args[0] == "clone":
            return _git(workspace, "clone", "--no-checkout", "--no-recurse-submodules", "--", str(source), args[-1])
        return _git(_cwd, *args)

    with patch("sys.argv", argv), \
            patch("worktree_manager.runtime_source_repository.read", return_value={
                "repository": "https://github.com/example/suite.git",
                "repository_kind": "remote",
                "reference": "main",
            }), \
            patch("worktree_manager.bootstrap_harness._git", side_effect=fake_clone), \
            pytest.raises(promoted_footprint.PromotedFootprintError, match="raw source footprint"):
        onboard.main()


def test_onboard_registered_checkout_restores_github_origin(tmp_path: Path) -> None:
    import json
    from worktree_manager import harness_state, promoted_footprint
    from worktree_manager.bootstrap_harness import _git

    source = tmp_path / "registered-promoted"
    source.mkdir()
    _git(source, "init", "-q", "-b", "main")
    _git(source, "config", "user.name", "Fixture")
    _git(source, "config", "user.email", "fixture@example.invalid")
    _git(source, "remote", "add", "origin", "https://github.com/example/suite.git")
    _git(source, "commit", "-q", "--allow-empty", "-m", "main before")
    before_sha = _git(source, "rev-parse", "HEAD")
    state_file = source / promoted_footprint.PIPELINE_STATE_PATH
    state_file.parent.mkdir(parents=True)
    dev_head = "a" * 40
    state_file.write_text(
        json.dumps({
            "schema": promoted_footprint.PIPELINE_STATE_SCHEMA,
            "version": 1,
            "paused": False,
            "pause_reason": None,
            "last_promotion": {
                "dev_head": dev_head,
                "main_before": before_sha,
                "release_id": dev_head,
                "tag": f"promote-dev-{dev_head}",
            },
        }),
        encoding="utf-8",
    )
    _git(source, "add", "-A")
    _git(source, "commit", "-q", "-m", "promoted main")

    root = tmp_path / "root"
    registry = root / "registry"
    registry.mkdir(parents=True)
    platform_key = harness_state._exact_platform_key()
    (registry / "repos.yaml").write_text(
        json.dumps({"repos": {"suite-promoted": {"class": "reference", platform_key: str(source)}}}),
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    argv = ["onboard", "--root", str(root), "--workspace", str(workspace), "--srcroot", str(tmp_path)]

    with patch("sys.argv", argv), \
            patch("worktree_manager.bootstrap_harness.refresh_registrations", return_value=None), \
            patch("worktree_manager.runtime_source_repository.read", return_value={
                "repository": "suite-promoted",
                "repository_kind": "registered",
                "reference": "main",
            }), \
            patch("bootstrap_manager_release.prepare", side_effect=RuntimeError("stop-after-clone")), \
            pytest.raises(RuntimeError, match="stop-after-clone"):
        onboard.main()

    assert _git(workspace / "source", "remote", "get-url", "origin") == "https://github.com/example/suite"


def test_onboard_registered_detached_checkout_uses_validated_commit_not_main(tmp_path: Path) -> None:
    import json
    from worktree_manager import harness_state, promoted_footprint
    from worktree_manager.bootstrap_harness import _git

    source = tmp_path / "registered-detached"
    source.mkdir()
    _git(source, "init", "-q", "-b", "main")
    _git(source, "config", "user.name", "Fixture")
    _git(source, "config", "user.email", "fixture@example.invalid")
    _git(source, "remote", "add", "origin", "https://github.com/example/suite.git")
    _git(source, "commit", "-q", "--allow-empty", "-m", "main before")
    before_sha = _git(source, "rev-parse", "HEAD")
    state_file = source / promoted_footprint.PIPELINE_STATE_PATH
    state_file.parent.mkdir(parents=True)
    dev_head = "a" * 40
    state_file.write_text(
        json.dumps({
            "schema": promoted_footprint.PIPELINE_STATE_SCHEMA,
            "version": 1,
            "paused": False,
            "pause_reason": None,
            "last_promotion": {
                "dev_head": dev_head,
                "main_before": before_sha,
                "release_id": dev_head,
                "tag": f"promote-dev-{dev_head}",
            },
        }),
        encoding="utf-8",
    )
    _git(source, "add", "-A")
    _git(source, "commit", "-q", "-m", "promoted commit A")
    promoted_a = _git(source, "rev-parse", "HEAD")
    # Advance local main to an unpromoted commit B, then detach HEAD back to promoted commit A.
    (source / "extra.txt").write_text("unpromoted main tip\n", encoding="utf-8")
    _git(source, "add", "-A")
    _git(source, "commit", "-q", "-m", "unpromoted main tip B")
    _git(source, "checkout", "-q", "--detach", promoted_a)

    root = tmp_path / "root"
    registry = root / "registry"
    registry.mkdir(parents=True)
    platform_key = harness_state._exact_platform_key()
    (registry / "repos.yaml").write_text(
        json.dumps({"repos": {"suite-detached": {"class": "reference", platform_key: str(source)}}}),
        encoding="utf-8",
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    argv = ["onboard", "--root", str(root), "--workspace", str(workspace), "--srcroot", str(tmp_path)]
    captured: list[str] = []

    def capture_prepare(_checkout: Path, commit: str, *_args: object) -> Path:
        captured.append(commit)
        raise RuntimeError("stop-after-select")

    with patch("sys.argv", argv), \
            patch("worktree_manager.bootstrap_harness.refresh_registrations", return_value=None), \
            patch("worktree_manager.runtime_source_repository.read", return_value={
                "repository": "suite-detached",
                "repository_kind": "registered",
                "requested_reference": None,
                "reference": "main",
            }), \
            patch("bootstrap_manager_release.prepare", side_effect=capture_prepare), \
            pytest.raises(RuntimeError, match="stop-after-select"):
        onboard.main()

    assert captured == [promoted_a]
    assert _git(workspace / "source", "remote", "get-url", "origin") == "https://github.com/example/suite"


def _make_local_promoted(
    folder: Path, *, commit: str = "a" * 40, gen_id: str = "gen-001",
) -> Path:
    import json

    gen = folder / "generations" / gen_id
    (gen / "apps" / "worktree-manager").mkdir(parents=True, exist_ok=True)
    (gen / "wheels").mkdir(parents=True, exist_ok=True)
    gen_manifest = {
        "schema": "copilot-extensions.promoted-footprint",
        "version": 1,
        "kind": "local-promotion",
        "source_commit": commit,
        "source_tree": "b" * 40,
        "apps": ["worktree-manager"],
        "wheels_dir": "wheels",
    }
    (gen / "promoted-footprint.json").write_text(json.dumps(gen_manifest), encoding="utf-8")
    root_manifest = {
        **gen_manifest,
        "generation_dir": f"generations/{gen_id}",
        "wheels_dir": f"generations/{gen_id}/wheels",
    }
    (folder / "promoted-footprint.json").write_text(json.dumps(root_manifest), encoding="utf-8")
    return folder


@pytest.mark.parametrize("mode", ["cli", "env", "config", "registered"])
def test_onboard_local_promoted_footprint_skips_git_and_hands_off_local_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    import json
    from worktree_manager import harness_state, promoted_footprint

    commit = "a" * 40
    local_dir = _make_local_promoted(tmp_path / "local-promoted", commit=commit)
    root = tmp_path / "root"
    root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    argv = ["onboard", "--root", str(root), "--workspace", str(workspace), "--srcroot", str(tmp_path)]

    if mode == "cli":
        argv.extend(["--promoted-footprint", str(local_dir)])
    elif mode == "env":
        monkeypatch.setenv(promoted_footprint.OVERRIDE_ENV, str(local_dir))
    elif mode == "config":
        (root / promoted_footprint.OVERRIDE_FILE_NAME).write_text(
            json.dumps({
                "schema": promoted_footprint.OVERRIDE_SCHEMA,
                "version": promoted_footprint.OVERRIDE_VERSION,
                "path": str(local_dir),
            }),
            encoding="utf-8",
        )
    elif mode == "registered":
        registry = root / "registry"
        registry.mkdir(parents=True)
        platform_key = harness_state._exact_platform_key()
        (registry / "repos.yaml").write_text(
            json.dumps({"repos": {"suite-local": {"class": "reference", platform_key: str(local_dir)}}}),
            encoding="utf-8",
        )

    fake_footprint = workspace / "fake-footprint"
    (fake_footprint / "apps" / "worktree-manager").mkdir(parents=True)
    (fake_footprint / "footprint.json").write_text(
        json.dumps({"apps": [{"name": "worktree-manager", "version": "1.0.0"}]}),
        encoding="utf-8",
    )
    prepare_calls: list[tuple[Path, str | None]] = []
    handoff_cmds: list[list[str]] = []

    def fake_prepare_local(
        folder: Path, _out: Path, _uv: Path, _deadline: float, *, expected_commit: str | None = None,
    ) -> Path:
        prepare_calls.append((folder, expected_commit))
        return fake_footprint

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if "worktree_manager.harness_onboarding" in cmd:
            handoff_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    selection = {
        "repository": "suite-local" if mode == "registered" else "https://github.com/example/suite.git",
        "repository_kind": "registered" if mode == "registered" else "remote",
        "requested_reference": None,
        "reference": "main",
    }
    with patch("sys.argv", argv), \
            patch("worktree_manager.bootstrap_harness.refresh_registrations", return_value=tmp_path if mode == "cli" else None), \
            patch("worktree_manager.registered_suite.registrations", return_value=("h", {"h": tmp_path})), \
            patch.object(onboard, "selected_companions", return_value={}), \
            patch("worktree_manager.runtime_source_repository.read", return_value=selection), \
            patch("worktree_manager.bootstrap_harness._git", side_effect=AssertionError("unexpected git call")), \
            patch("bootstrap_manager_release.prepare", side_effect=AssertionError("unexpected remote prepare")), \
            patch("bootstrap_manager_release.prepare_local", side_effect=fake_prepare_local), \
            patch.object(onboard, "require_onboarding"), \
            patch("shutil.which", return_value="/usr/bin/uv"), \
            patch.object(subprocess, "run", side_effect=fake_run):
        if mode == "cli":
            (root / "registry").mkdir(exist_ok=True)
        onboard.main()

    assert prepare_calls == [(local_dir / "generations" / "gen-001", commit)]
    if mode == "cli":
        assert len(handoff_cmds) == 1
        assert "--local-promoted-footprint" in handoff_cmds[0]
        assert str(local_dir / "generations" / "gen-001") in handoff_cmds[0]
        assert "--source-checkout" not in handoff_cmds[0]
        assert commit in handoff_cmds[0]


def test_onboard_probe_rejects_older_manager_without_local_promoted_flag_before_staging(
    tmp_path: Path,
) -> None:
    python = tmp_path / "executor" / "python"
    env = {"UV_OFFLINE": "1"}
    responses = [
        subprocess.CompletedProcess([], 0),
        subprocess.CompletedProcess([], 0, stdout="usage: harness_onboarding --source-checkout PATH\n"),
    ]
    with patch.object(subprocess, "run", side_effect=responses) as run:
        with pytest.raises(RuntimeError, match="--local-promoted-footprint.*no app slots staged"):
            onboard.require_onboarding(python, env, local_promoted=True)
    assert run.call_count == 2
    assert run.call_args_list[1].args[0] == [
        str(python), "-I", "-B", "-m", "worktree_manager.harness_onboarding", "--help",
    ]


def test_onboard_holds_one_leased_generation_when_selector_advances_before_handoff(
    tmp_path: Path,
) -> None:
    import json

    commit_a, commit_b = "a" * 40, "b" * 40
    local_dir = _make_local_promoted(tmp_path / "local-promoted", commit=commit_a, gen_id="gen-a")
    gen_a = local_dir / "generations" / "gen-a"
    root = tmp_path / "root"
    (root / "registry").mkdir(parents=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    fake_footprint = workspace / "fake-footprint"
    (fake_footprint / "apps" / "worktree-manager").mkdir(parents=True)
    (fake_footprint / "footprint.json").write_text(
        json.dumps({"apps": [{"name": "worktree-manager", "version": "1.0.0"}]}),
        encoding="utf-8",
    )
    handoff_cmds: list[list[str]] = []

    def fake_prepare_local(
        folder: Path, _out: Path, _uv: Path, _deadline: float, *, expected_commit: str | None = None,
    ) -> Path:
        assert folder == gen_a and expected_commit == commit_a
        # Advance the root selector to gen-b after Manager preparation finishes.
        _make_local_promoted(local_dir, commit=commit_b, gen_id="gen-b")
        return fake_footprint

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if "worktree_manager.harness_onboarding" in cmd:
            handoff_cmds.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    argv = [
        "onboard", "--root", str(root), "--workspace", str(workspace),
        "--srcroot", str(tmp_path), "--promoted-footprint", str(local_dir),
    ]
    with patch("sys.argv", argv), \
            patch("worktree_manager.bootstrap_harness.refresh_registrations", return_value=tmp_path), \
            patch("worktree_manager.registered_suite.registrations", return_value=("h", {"h": tmp_path})), \
            patch.object(onboard, "selected_companions", return_value={}), \
            patch("bootstrap_manager_release.prepare_local", side_effect=fake_prepare_local), \
            patch.object(onboard, "require_onboarding") as req, \
            patch("shutil.which", return_value="/usr/bin/uv"), \
            patch.object(subprocess, "run", side_effect=fake_run):
        onboard.main()

    assert req.call_args.kwargs == {"local_promoted": True}
    assert len(handoff_cmds) == 1
    assert handoff_cmds[0][handoff_cmds[0].index("--local-promoted-footprint") + 1] == str(gen_a)
    assert handoff_cmds[0][handoff_cmds[0].index("--source-commit") + 1] == commit_a


def test_onboard_promoted_override_fails_closed_on_raw_source(tmp_path: Path) -> None:
    from worktree_manager import promoted_footprint

    raw = tmp_path / "raw-source"
    (raw / ".changefiles").mkdir(parents=True)
    root = tmp_path / "root"
    root.mkdir()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    argv = [
        "onboard", "--root", str(root), "--workspace", str(workspace),
        "--srcroot", str(tmp_path), "--promoted-footprint", str(raw),
    ]
    with patch("sys.argv", argv), \
            patch("worktree_manager.bootstrap_harness._git", side_effect=AssertionError("unexpected git call")), \
            pytest.raises(promoted_footprint.PromotedFootprintError, match="raw source footprint"):
        onboard.main()


def test_apply_bootstrap_toolchain_persists_feed_proxy_and_anchor_toolchain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    home = tmp_path / "home"
    home.mkdir()
    root = tmp_path / "root"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    appdata = home / "AppData" / "Roaming"
    xdg = home / ".config"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    monkeypatch.setenv("PROGRAMDATA", str(tmp_path / "programdata"))
    monkeypatch.setenv("XDG_CONFIG_DIRS", str(tmp_path / "etc-xdg"))
    for key in ("UV_DEFAULT_INDEX", "UV_INDEX_URL", "PIP_INDEX_URL", "PIP_CONFIG_FILE",
                "UV_PYTHON_INSTALL_MIRROR", "UV_INSTALLER_GITHUB_BASE_URL", "npm_config_registry",
                "NPM_CONFIG_REGISTRY", "UV_CONFIG_FILE", "UV_NO_CONFIG", "VIRTUAL_ENV",
                "COPILOT_EXTENSIONS_TOOLCHAIN_CONFIG"):
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key, raising=False)

    feed = "https://packages.example.invalid/pypi/simple/"
    applied = onboard.apply_bootstrap_toolchain(
        root=root, workspace=workspace, feed_proxy=feed, toolchain_path=None,
    )
    assert applied is True
    assert os.environ["UV_DEFAULT_INDEX"] == feed
    assert os.environ["PIP_INDEX_URL"] == feed
    retained = root / "toolchain.conf"
    assert retained.is_file()
    assert f"python_index_url={feed}" in retained.read_text(encoding="ascii")
    uv_toml = (appdata if os.name == "nt" else xdg) / "uv" / "uv.toml"
    assert uv_toml.is_file()
    assert f'url = "{feed}"' in uv_toml.read_text(encoding="utf-8")

    # Combining feed_proxy and toolchain_path preserves non-index fields (e.g., python_install_mirror).
    mirror = "https://packages.example.invalid/python/"
    anchor = tmp_path / "anchor"
    (anchor / ".copilot-extensions").mkdir(parents=True)
    tc_file = anchor / ".copilot-extensions" / "toolchain.conf"
    tc_file.write_text(
        f"schema=1\npython_index_url={feed}\npython_install_mirror={mirror}\n",
        encoding="ascii",
    )
    assert onboard.apply_bootstrap_toolchain(
        root=root, workspace=workspace, feed_proxy=feed, toolchain_path=str(tc_file),
    ) is True
    assert os.environ["UV_PYTHON_INSTALL_MIRROR"] == mirror
    assert f"python_install_mirror={mirror}" in retained.read_text(encoding="ascii")
    assert f'python-install-mirror = "{mirror}"' in uv_toml.read_text(encoding="utf-8")

    # Trial cleanup accepts retained toolchain.conf and its .toolchain.conf.lock sidecar.
    import json
    import tempfile
    import driver

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    trial_root = tmp_path / "ce-bootstrap-trial-toolchain"
    trial_root.mkdir()
    (trial_root / ".bootstrap-trial.json").write_text(json.dumps(str(trial_root)), encoding="utf-8")
    (trial_root / "toolchain.conf").write_text(f"schema=1\npython_index_url={feed}\n", encoding="ascii")
    (trial_root / ".toolchain.conf.lock").write_bytes(b"")
    with patch("sys.argv", ["driver", "--root", str(trial_root), "--srcroot", str(tmp_path), "--clear-trial"]):
        driver.main()
    assert not trial_root.exists()

    # driver.py rejects a conflicting uv.toml index BEFORE running uv/seasoned_uv.py.
    uv_toml.write_text(
        '[[index]]\nurl = "https://other.example.invalid/simple/"\ndefault = true\n',
        encoding="utf-8",
    )
    with patch("sys.argv", ["driver", "--root", str(root), "--srcroot", str(tmp_path), "--feed-proxy", feed]), \
            patch("shutil.which", return_value="/usr/bin/uv"), \
            patch.object(driver, "run", side_effect=AssertionError("uv should not run on conflicting uv.toml")), \
            pytest.raises(ValueError, match="conflict.*toolchain configuration"):
        driver.main()


