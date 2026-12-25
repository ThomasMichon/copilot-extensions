from __future__ import annotations

import base64
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest
from agent_index import _knowledge_overlay

PLUGIN = Path(__file__).resolve().parents[1]
SCRIPT = PLUGIN / "scripts" / "resolve_effective_config.py"


def _module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("effective_config", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _repo(path: Path, *, requires_external: bool = False) -> Path:
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    config = path / ".agent-worktrees" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(
        f"requires_external_state_root: {str(requires_external).lower()}\n",
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize("relative", ("", ".", "tools"))
def test_repository_probe_never_executes_checkout_local_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative: str) -> None:
    git = shutil.which("git")
    assert git is not None
    repo = _repo(tmp_path / "repo")
    marker = tmp_path / "checkout-git-executed"
    local = repo / relative if relative else repo
    local.mkdir(exist_ok=True)
    shadow = local / ("git.cmd" if os.name == "nt" else "git")
    shadow.write_text(
        f'@echo shadow>"{marker}"\r\n@exit /b 99\r\n' if os.name == "nt" else
        f'#!/bin/sh\nprintf shadow > "{marker}"\nexit 99\n',
        encoding="utf-8",
    )
    shadow.chmod(0o755)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("PATH", relative + os.pathsep + str(Path(git).parent))
    module = _module()
    assert module._git_root(repo) == repo
    assert not marker.exists()


def _write_active(path: Path) -> Path:
    config = path / ".agent-index" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(
        "indexers:\n"
        "  - machine: primary\n"
        "    ssh: primary\n"
        "  - machine: secondary\n"
        "    ssh: secondary\n"
        "indexer:\n"
        "  machine: primary\n"
        "  ssh: primary\n"
        "corpus:\n"
        "  sources:\n"
        "    - name: git:example\n"
        "      repo: example\n",
        encoding="utf-8",
    )
    return config


@pytest.mark.parametrize("state_policy", ["absent", "false", "invalid"])
def test_base_interpreter_resolves_explicit_host_overlay_without_runtime_packages(tmp_path: Path, state_policy: str) -> None:
    from agent_procutil import no_window_kwargs

    repo = _repo(tmp_path / "repo")
    policy = repo / ".agent-worktrees" / "config.yaml"
    if state_policy == "absent":
        policy.unlink()
    elif state_policy == "invalid":
        policy.write_text("requires_external_state_root: invalid\n", encoding="utf-8")
    overlay = repo / ".copilot-extensions" / "agent-index" / "config.yaml"
    overlay.parent.mkdir(parents=True)
    overlay.write_text("indexers:\n  - machine: fixture-host\n", encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    index = home / ".agent-index"
    index.mkdir()
    (index / "config.yaml").write_text("role: host\n", encoding="utf-8")
    environment = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith(("AGENT_", "WORKTREE_", "COPILOT_", "GIT_"))
        and key.upper() not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"}
    }
    environment.update(HOME=str(home), USERPROFILE=str(home))
    result = subprocess.run(
        [getattr(sys, "_base_executable", sys.executable), "-I", "-S", "-B", str(SCRIPT), "--cwd", str(repo)],
        cwd=repo, env=environment, capture_output=True, text=True, timeout=30, **no_window_kwargs(),
    )
    assert result.returncode == 0, result.stdout + result.stderr
    observed = json.loads(result.stdout)
    assert observed["opted_in"] is (state_policy != "invalid"), observed
    if state_policy == "invalid":
        assert observed["reason"] == "repository-config-invalid"
    else:
        assert observed["indexers"] == [{"machine": "fixture-host"}]
    assert not (home / ".agent-worktrees").exists()


def _deliver_configuration(monkeypatch: pytest.MonkeyPatch, repo: Path, knowledge: Path) -> None:
    local = repo.parent / "configuration-local"
    local.mkdir(exist_ok=True)
    monkeypatch.setenv("AGENT_CONFIGURATION_CONTEXT", json.dumps({
        "schema": "agent-worktrees.configuration", "version": 1,
        "context": {
            "repository_id": "declared-test-repository", "execution_machine": "declared-machine",
            "installation_cell": "declared-cell", "binding": "bound",
            "base_root": str(repo), "knowledge_root": str(knowledge),
        },
        "repository_machine_root": str(local),
    }))


@pytest.fixture(autouse=True)
def _clean_activation_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_INDEX_CONFIG_DATA_B64", raising=False)
    monkeypatch.delenv("AGENT_INDEX_REPO", raising=False)
    monkeypatch.delenv("AGENT_WORKTREES_COMMAND", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_CONFIGURATION_CONTEXT", raising=False)


@pytest.mark.parametrize("level", range(4))
def test_native_runtime_consumer_four_tiers_and_source_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: int, qualified_owner_reply: None,
) -> None:
    from agent_index import config as runtime

    repo = _repo(tmp_path / "repo")
    knowledge, home, local = (tmp_path / name for name in ("knowledge", "home", "local"))
    for root in (knowledge, home, local):
        root.mkdir()
    base = repo / runtime.REPO_CONFIG_RELPATH
    base.parent.mkdir(parents=True)
    base.write_text(
        "indexer: {machine: base}\ncorpus:\n  sources:\n"
        "    - {name: 'git:shared', repo: base}\n"
        "    - {name: 'git:base-only', repo: base-only}\n", encoding="utf-8",
    )
    canonical = repo / runtime.LEGACY_REPO_CONFIG_RELPATH
    canonical.parent.mkdir(parents=True)
    canonical.write_text("indexer: {machine: canonical}\n", encoding="utf-8")
    if level >= 1:
        path = knowledge / runtime.REPO_CONFIG_RELPATH
        path.parent.mkdir(parents=True)
        path.write_text(
            "indexer: {machine: knowledge}\ncorpus:\n  sources:\n"
            "    - {name: 'git:shared', repo: knowledge}\n", encoding="utf-8",
        )
    if level >= 2:
        (home / "config.yaml").write_text("indexer: {machine: machine}\n", encoding="utf-8")
    if level >= 3:
        path = local / runtime.REPO_CONFIG_RELPATH
        path.parent.mkdir(parents=True)
        path.write_text("indexers: [{machine: repository-machine}]\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_INDEX_HOME", str(home))
    monkeypatch.setenv("AGENT_INDEX_REPO", str(repo))
    monkeypatch.setenv("AGENT_CONFIGURATION_CONTEXT", json.dumps({
        "schema": "agent-worktrees.configuration", "version": 1,
        "context": {
            "repository_id": "repo-registered", "execution_machine": "machine-a",
            "installation_cell": "cell-a", "binding": "bound",
            "base_root": str(repo), "knowledge_root": str(knowledge),
        },
        "repository_machine_root": str(local),
    }))

    selected = runtime.read_indexers(repo)
    sources = runtime.read_corpus_sources()

    expected = ("canonical", "knowledge", "machine", "repository-machine")[level]
    assert selected[0]["machine"] == expected
    shared = next(source for source in sources if source["name"] == "git:shared")
    assert shared["repo"] == ("base" if level == 0 else "knowledge")
    assert shared["_repo_path"] == str(repo if level == 0 else knowledge)
    assert any(source["name"] == "git:base-only" for source in sources)


def test_native_runtime_consumer_invalid_projection_is_not_absence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from configuration_layers import ConfigurationError

    from agent_index import config as runtime

    monkeypatch.setenv("AGENT_CONFIGURATION_CONTEXT", json.dumps({
        "schema": "agent-worktrees.configuration", "version": 99, "context": {},
    }))
    with pytest.raises(ConfigurationError, match="invalid report"):
        runtime.read_indexers(tmp_path)


def test_native_standalone_unbound_index_never_bootstraps_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_index import config as runtime

    root = _repo(tmp_path / "repo")
    path = root / runtime.REPO_CONFIG_RELPATH
    path.parent.mkdir(parents=True)
    path.write_text("indexer: {machine: standalone}\n", encoding="utf-8")
    owner_root = tmp_path / "unprovisioned-owner"
    monkeypatch.setenv("AGENT_WORKTREES_HOME", str(owner_root))
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail(
        "an unready optional owner must not launch a bootstrap or command",
    ))

    assert runtime.read_indexers(root) == [{"machine": "standalone"}]
    assert not owner_root.exists()


@pytest.mark.parametrize(
    "value, expected", [("true", ("ready", True)), ("nope", ("invalid", False))],
)
def test_native_canonical_state_policy_is_not_hidden_by_legacy_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str, expected: tuple[str, bool],
) -> None:
    from agent_index import config as runtime

    root = _repo(tmp_path / "repo")
    path = root / ".copilot-extensions" / "agent-worktrees" / "config.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(f"requires_external_state_root: {value}\n", encoding="utf-8")
    assert runtime._requires_external(root) == expected
    assert _module()._requires_external(root) == expected


@pytest.mark.parametrize("foreign_cell", [False, True])
def test_native_projection_never_bypasses_installation_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, foreign_cell: bool) -> None:
    from agent_index import config as runtime

    root = _repo(tmp_path / "repo")
    _write_active(root)
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    _deliver_configuration(monkeypatch, root, knowledge)
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", '{"marketplaceId": "unqualified"}')
    if foreign_cell:
        monkeypatch.setattr(
            _knowledge_overlay, "_validate_index_owner_or_refuse",
            lambda *args: {"cellRoot": str(tmp_path / "other-cell"), "pluginRoot": str(tmp_path)},
        )
        with pytest.raises(ValueError, match="another installation cell"):
            runtime.read_indexers(root)
    else:
        with pytest.raises(RuntimeError, match="missing pluginRoot"):
            runtime.read_indexers(root)


@pytest.mark.parametrize("matching_cell", [True, False])
def test_native_implicit_index_cell_checked_before_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, matching_cell: bool, qualified_owner_reply: None,
) -> None:
    from agent_index import config as runtime

    base = _repo(tmp_path / "base")
    _write_active(base)
    own = tmp_path / "marketplaces" / "own-cell" / "plugins" / "agent-index"
    own.mkdir(parents=True)
    cell = own.parent.parent
    calls = []
    peer = _knowledge_overlay._load_peer_launch()

    def validate(owner: str, root: Path, pointer: str) -> dict[str, str]:
        calls.append((owner, root, pointer))
        return {"cellRoot": str(cell), "pluginRoot": str(own)}

    monkeypatch.setattr(peer, "validate_owner", validate)
    monkeypatch.setenv("AGENT_INDEX_HOME", str(own))
    monkeypatch.setenv("AGENT_CONFIGURATION_CONTEXT", json.dumps({
        "schema": "agent-worktrees.configuration", "version": 1,
        "context": {
            "repository_id": "declared-repository", "execution_machine": "declared-machine",
            "installation_cell": str(cell if matching_cell else tmp_path / "foreign-cell"),
            "binding": "unbound", "base_root": str(base),
        },
        "repository_machine_root": str(tmp_path / "local"),
    }))
    if matching_cell:
        assert runtime.read_indexers(base)[0]["machine"] == "primary"
    else:
        with pytest.raises(ValueError, match="another installation cell"):
            runtime.read_indexers(base)
    assert calls == [("agent-index", own, str(own / "install.json"))]


@pytest.fixture
def qualified_owner_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_index import configuration_layers

    monkeypatch.setattr(
        configuration_layers, "read_owner_context",
        lambda *args, **kwargs: json.loads(os.environ["AGENT_CONFIGURATION_CONTEXT"]),
    )


@pytest.mark.parametrize("peer", ["absent", "old", "refused"])
@pytest.mark.parametrize("delivered", [False, True])
def test_native_optional_namespaced_index_owner_compatibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, peer: str, delivered: bool,
) -> None:
    from configuration_layers import ConfigurationError

    from agent_index import config as runtime

    base = _repo(tmp_path / "base")
    _write_active(base)
    own = tmp_path / "marketplaces" / "cell" / "plugins" / "agent-index"
    own.mkdir(parents=True)
    cell = own.parent.parent
    boundary = _knowledge_overlay._load_peer_launch()
    monkeypatch.setenv("AGENT_INDEX_HOME", str(own))
    monkeypatch.setattr(boundary, "validate_owner", lambda *args: {
        "cellRoot": str(cell), "pluginRoot": str(own),
    })
    if peer != "absent":
        receipt = cell / "plugins" / "agent-worktrees" / "install.json"
        receipt.parent.mkdir()
        receipt.write_text("{}\n", encoding="utf-8")
    code = (
        "import sys; print('unrecognized arguments: --configuration', file=sys.stderr); sys.exit(2)"
        if peer == "old" else "import sys; sys.exit(1)"
    )
    monkeypatch.setattr(boundary, "launch_prefix", lambda *args: [sys.executable, "-c", code])
    monkeypatch.setattr(
        runtime, "_knowledge_root_for_repo", lambda *args: pytest.fail("second owner lookup"),
    )
    if delivered:
        monkeypatch.setenv("AGENT_CONFIGURATION_CONTEXT", json.dumps({
            "schema": "agent-worktrees.configuration", "version": 1,
            "context": {
                "repository_id": "declared-repository", "execution_machine": "declared-machine",
                "installation_cell": str(cell), "binding": "unbound", "base_root": str(base),
            },
            "repository_machine_root": str(tmp_path / "untrusted-exact"),
        }))
    if delivered or peer == "refused":
        with pytest.raises(ConfigurationError):
            runtime.read_indexers(base)
    else:
        assert runtime.read_indexers(base)[0]["machine"] == "primary"


def test_absent_config_is_inactive(tmp_path: Path) -> None:
    module = _module()
    repo = _repo(tmp_path / "repo")

    result = module.resolve(repo)

    assert result["opted_in"] is False
    assert result["reason"] == "repository-config-absent"


def test_bare_repository_is_config_absent_not_unavailable(tmp_path: Path) -> None:
    # A bare anchor checkout (e.g. an agent-worktrees anchor, which
    # deliberately has no attached work tree) must resolve like any other
    # repository lacking a local config -- "repository-config-absent" -- not
    # "repository-unavailable", which the companion provider treats as fatal
    # across every activation scope it resolves (see companion-provider.py).
    module = _module()
    bare = tmp_path / "bare-repo"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)

    result = module.resolve(bare)

    assert result["opted_in"] is False
    assert result["reason"] == "repository-config-absent"


def test_valid_repository_config_is_effective(tmp_path: Path) -> None:
    module = _module()
    repo = _repo(tmp_path / "repo")
    config = _write_active(repo)

    result = module.resolve(repo)

    assert result["opted_in"] is True
    assert result["source"] == "repository"
    assert Path(result["config"]) == config.resolve()
    assert [item["machine"] for item in result["indexers"]] == [
        "primary",
        "secondary",
    ]
    assert result["sources"] == [{"name": "git:example", "repo": "example"}]


def test_dependency_light_parser_accepts_supported_config_shape() -> None:
    module = _module()
    parsed = module._parse_simple_yaml(
        "indexers:\n"
        "  - machine: primary\n"
        "    ssh: primary\n"
        "corpus:\n"
        "  sources:\n"
        "    - name: github:example/repo\n"
        "      auth: { account: example }\n"
        "      include: '**/*.py'\n"
    )

    assert parsed["indexers"][0]["machine"] == "primary"
    assert parsed["corpus"]["sources"][0]["auth"] == {"account": "example"}
    assert parsed["corpus"]["sources"][0]["include"] == "**/*.py"


def test_corpus_only_config_is_an_explicit_opt_in(tmp_path: Path) -> None:
    module = _module()
    repo = _repo(tmp_path / "repo")
    config = repo / ".agent-index" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(
        "corpus:\n  sources:\n    - name: git:example\n",
        encoding="utf-8",
    )

    result = module.resolve(repo)

    assert result["opted_in"] is True
    assert result["indexers"] == []


def test_invalid_state_policy_is_not_bypassed_by_valid_local_preferences(
    tmp_path: Path,
) -> None:
    module = _module()
    repo = _repo(tmp_path / "repo")
    _write_active(repo)
    (repo / ".agent-worktrees" / "config.yaml").write_text(
        "requires_external_state_root: [\n",
        encoding="utf-8",
    )

    result = module.resolve(repo)

    assert result["opted_in"] is False
    assert result["reason"] == "repository-config-invalid"


@pytest.mark.parametrize(
    "content",
    [
        "{}\n",
        "indexers: []\n",
        "indexers: [\n  machine: host\n",
        "indexers:\n  - machine: first\n  - machine: FIRST\n",
        "indexers:\n  - machine: first\nindexer:\n  machine: other\n",
        "indexers:\n  - machine: first\nindexers:\n  - machine: second\n",
    ],
)
def test_invalid_repository_config_is_inactive(
    tmp_path: Path, content: str
) -> None:
    module = _module()
    repo = _repo(tmp_path / "repo")
    config = repo / ".agent-index" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(content, encoding="utf-8")

    result = module.resolve(repo)

    assert result["opted_in"] is False
    assert result["reason"] == "repository-config-invalid"


@pytest.mark.parametrize(
    "ssh",
    [
        "-oProxyCommand=echo-injected",
        "host with spaces",
        "host\talias",
        "host;command",
    ],
)
def test_unsafe_ssh_alias_is_inactive(tmp_path: Path, ssh: str) -> None:
    module = _module()
    repo = _repo(tmp_path / "repo")
    config = repo / ".copilot-extensions" / "agent-index" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(
        f"indexer:\n  machine: primary\n  ssh: {ssh!r}\n",
        encoding="utf-8",
    )

    result = module.resolve(repo)

    assert result["opted_in"] is False
    assert result["reason"] == "repository-config-invalid"


def test_present_unsafe_local_config_blocks_external_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _module()
    repo = _repo(tmp_path / "repo", requires_external=True)
    local = repo / ".agent-index" / "config.yaml"
    local.mkdir(parents=True)
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    _write_active(knowledge)
    monkeypatch.setattr(
        module, "_configuration_knowledge_root", lambda _root: ("ready", knowledge)
    )

    result = module.resolve(repo)

    assert result["opted_in"] is False
    assert result["reason"] == "repository-config-invalid"


def test_bound_external_state_config_is_effective(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qualified_owner_reply: None,
) -> None:
    module = _module()
    repo = _repo(tmp_path / "repo", requires_external=True)
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    config = _write_active(knowledge)
    monkeypatch.setattr(
        module, "_configuration_knowledge_root", lambda _root: ("ready", knowledge)
    )
    _deliver_configuration(monkeypatch, repo, knowledge)

    result = module.resolve(repo)

    assert result["opted_in"] is True
    assert result["source"] == "external-state-root"
    assert Path(result["config"]) == config.resolve()
    assert Path(result["repo_root"]) == repo.resolve()


@pytest.mark.parametrize("state", ["unavailable", "invalid"])
def test_required_external_state_resolution_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    module = _module()
    repo = _repo(tmp_path / "repo", requires_external=True)
    monkeypatch.setattr(
        module, "_configuration_knowledge_root", lambda _root: (state, None)
    )

    result = module.resolve(repo)

    assert result["opted_in"] is False
    assert result["reason"] == f"external-state-root-{state}"


def test_required_external_state_without_config_is_inactive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _module()
    repo = _repo(tmp_path / "repo", requires_external=True)
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    monkeypatch.setattr(
        module, "_configuration_knowledge_root", lambda _root: ("ready", knowledge)
    )

    result = module.resolve(repo)

    assert result["opted_in"] is False
    assert result["reason"] == "external-state-root-config-absent"


def test_external_state_root_falls_back_to_project_flag_for_bare_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A bare anchor checkout (agent-worktrees' own anchor, deliberately
    # work-tree-less) can't be discovered by cwd, but it IS a known,
    # registered project -- state-root must retry with an explicit
    # `--project` instead of giving up.
    module = _module()
    home = tmp_path / "home"
    (home / ".agent-worktrees").mkdir(parents=True)
    bare = tmp_path / "bare-anchor"
    bare.mkdir()
    (home / ".agent-worktrees" / "repos.yaml").write_text(
        "repos:\n"
        f"  example-anchor-repo:\n"
        f"    windows: {json.dumps(str(bare))}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(module.Path, "home", lambda: home)
    monkeypatch.setattr(module, "_platform_key", lambda: "windows")
    monkeypatch.setattr(module, "_worktrees_command", lambda: "agent-worktrees")
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if "--project" not in argv:
            return subprocess.CompletedProcess(
                argv, 1, stdout="", stderr="Could not resolve a project"
            )
        return subprocess.CompletedProcess(
            argv,
            0,
            stdout=json.dumps(
                {
                    "state_root": str(tmp_path / "knowledge"),
                    "source": "knowledge_repo",
                    "repo": "dotfiles",
                    "requires_external": True,
                    "bound": True,
                    "error": None,
                }
            ),
            stderr="",
        )

    (tmp_path / "knowledge").mkdir()
    monkeypatch.setattr(module.subprocess, "run", fake_run)

    state, path = module._external_state_root(bare)

    assert state == "ready"
    assert path == (tmp_path / "knowledge").resolve()
    assert len(calls) == 2
    assert "--project" in calls[1] and "example-anchor-repo" in calls[1]


def test_external_state_root_suppresses_console_for_resolved_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # `_worktrees_command` can resolve to the PATH `.cmd` binstub (shutil.which
    # prefers .cmd over .ps1 on Windows), which Windows must interpret through
    # a fresh cmd.exe -- CREATE_NO_WINDOW must be set so it never flashes on
    # every companion-provider probe.
    module = _module()
    monkeypatch.setattr(
        module, "_worktrees_command", lambda: r"C:\bin\agent-worktrees.CMD"
    )
    module._probe_support()  # Resolve native files before emulating the Windows launch branch.
    captured: dict[str, dict[str, object] | list[str]] = {}

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        captured.update(argv=argv, kwargs=kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout="{}", stderr="")

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    with monkeypatch.context() as native:
        native.setattr(module.os, "name", "nt")
        # Keep filesystem paths native while emulating the Windows launch branch.
        native.setattr(module, "Path", type(tmp_path))
        state, path = module._external_state_root(tmp_path)

    assert state == "invalid"  # {} has neither stateless nor requires_external key
    assert path is None
    captured_kwargs = captured["kwargs"]
    assert isinstance(captured_kwargs, dict)
    assert captured_kwargs.get("creationflags") == 0x08000000


class _FakePeerLaunch:
    """Stand-in for the vendored same-cell boundary in explicit-context tests."""

    class ContextRefused(RuntimeError):
        pass

    @staticmethod
    def launch_prefix(owner: str, own_root: Path, raw_context: str, peer: str) -> list[str]:
        return ["fake-python", "-I", "-X", "utf8", "fake-peer-launch.py", owner, str(own_root), raw_context, peer]

    @staticmethod
    def no_window_kwargs() -> dict[str, int]:
        return {}


def _fake_own(tmp_path: Path) -> dict[str, str]:
    cell = tmp_path / "cell"
    (cell / "plugins" / "agent-worktrees").mkdir(parents=True)
    plugin_root = cell / "plugins" / "agent-index"
    plugin_root.mkdir(parents=True)
    return {"cellRoot": str(cell), "pluginRoot": str(plugin_root)}


def test_external_state_root_same_cell_never_touches_ambient_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _module()
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", "explicit")
    monkeypatch.delenv("AGENT_WORKTREES_COMMAND", raising=False)
    own = _fake_own(tmp_path)
    monkeypatch.setattr(module, "_load_peer_launch", lambda: _FakePeerLaunch)
    monkeypatch.setattr(module, "_validate_index_owner_or_refuse", lambda _ctx: own)
    monkeypatch.setattr(
        "shutil.which", lambda _: pytest.fail("ambient PATH selected under explicit context")
    )
    seen = {}

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen["argv"] = argv
        assert "agent-worktrees" in argv
        assert "state-root" in argv and "--json" in argv
        return subprocess.CompletedProcess(
            argv, 0,
            stdout=json.dumps({
                "requires_external": True, "bound": True, "source": "knowledge_repo",
                "repo": "dotfiles", "state_root": str(tmp_path / "knowledge"), "error": None,
            }),
            stderr="",
        )

    (tmp_path / "knowledge").mkdir()
    monkeypatch.setattr(module.subprocess, "run", fake_run)

    state, path = module._external_state_root(tmp_path)

    assert state == "ready"
    assert path == (tmp_path / "knowledge").resolve()
    assert seen["argv"][0] == "fake-python"


def test_external_state_root_same_cell_refusal_is_not_swallowed_to_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An explicit context that fails to validate at the peer boundary (exit
    # 126) must propagate as a refusal, never silently degrade to
    # "unavailable" -- that would be indistinguishable from a genuinely
    # absent peer and could mask an isolation violation.
    module = _module()
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", "explicit")
    monkeypatch.delenv("AGENT_WORKTREES_COMMAND", raising=False)
    own = _fake_own(tmp_path)
    monkeypatch.setattr(module, "_load_peer_launch", lambda: _FakePeerLaunch)
    monkeypatch.setattr(module, "_validate_index_owner_or_refuse", lambda _ctx: own)
    monkeypatch.setattr(
        module.subprocess, "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 126, stdout="", stderr="peer launch refused",
        ),
    )

    with pytest.raises(_FakePeerLaunch.ContextRefused, match="peer launch refused"):
        module._external_state_root(tmp_path)


def test_readonly_legacy_state_root_refuses_before_raw_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    module = _module()
    monkeypatch.setenv("COPILOT_EXTENSIONS_READONLY_PROBE", "isolated-imports-v1")
    monkeypatch.setattr(
        module.subprocess, "run",
        lambda *args, **kwargs: pytest.fail("unqualified legacy command executed"),
    )
    readiness = module._readiness_support()
    with pytest.raises(readiness.ProbeContractError, match="no qualified probe provenance"):
        module._run_state_root("legacy-worktrees", dict(os.environ), cwd=tmp_path, project=None)


def test_readonly_index_resolver_refuses_before_import(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_index import configuration_layers
    from configuration_context.readiness import PROBE_CONTRACT, PROBE_ENV, ProbeContractError

    payload = tmp_path / "payload"
    resolver = payload / "scripts" / "versioned_runtime.py"
    resolver.parent.mkdir(parents=True)
    resolver.write_text("raise AssertionError('unqualified resolver imported')\n", encoding="utf-8")
    (payload / "plugin.json").write_text('{"name":"agent-index"}', encoding="utf-8")
    monkeypatch.setattr(configuration_layers, "__file__", str(payload / "src" / "agent_index" / "configuration_layers.py"))
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "non-retained"))
    monkeypatch.setenv(PROBE_ENV, PROBE_CONTRACT)
    with pytest.raises(ProbeContractError, match="unqualified"):
        configuration_layers._legacy_owner_prefix(
            lambda *args, **kwargs: pytest.fail("unqualified resolver selected"),
        )


@pytest.mark.parametrize("overridden", [False, True])
@pytest.mark.parametrize("delivered", [None, "legacy-registry", "foreign"])
def test_application_footprint_reads_sibling_worktrees_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, delivered: str | None, overridden: bool,
) -> None:
    from agent_index import config as cfg
    from agent_index import configuration_layers

    home = tmp_path / "home"
    apps = home / ".copilot-extensions" / "apps"
    slot = apps / "agent-index" / "versions" / "1.0.0"
    for module in (cfg, configuration_layers):
        installed = slot / ".venv" / "lib" / "agent_index" / Path(str(module.__file__)).name
        installed.parent.mkdir(parents=True, exist_ok=True)
        installed.touch()
        monkeypatch.setattr(module, "__file__", str(installed))
    bootstrap = slot / ".runtime-bootstrap"
    bootstrap.mkdir()
    for source in (PLUGIN / "scripts").glob("versioned_runtime*.py"):
        shutil.copy2(source, bootstrap / source.name)
    runtime = _knowledge_overlay._load_peer_launch()._load_primitive(
        bootstrap / "versioned_runtime.py", "_test_index_application_runtime",
    )
    pythons: dict[str, Path] = {}
    for name, peer in (("app", apps / "agent-worktrees"), ("legacy", home / ".agent-worktrees")):
        pythons[name] = peer / "versions" / "1.0.0" / "Scripts" / "python.exe"
        pythons[name].parent.mkdir(parents=True)
        pythons[name].touch()
        runtime.mark_complete(peer, "1.0.0")
        (peer / "current-version").write_text("1.0.0", encoding="utf-8")
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(sys, "prefix", str(slot / ".venv"))
    for key in (
        "AGENT_WORKTREES_HOME", "AGENT_HOME", cfg.INSTALLATION_CONTEXT_ENV,
        "COPILOT_EXTENSIONS_CONTEXT", "AGENT_CONFIGURATION_CONTEXT",
    ):
        monkeypatch.delenv(key, raising=False)
    if overridden:
        # Inherited legacy pins never redirect an application slot's registry.
        monkeypatch.setenv("AGENT_WORKTREES_HOME", str(home / ".agent-worktrees"))
        monkeypatch.setenv("AGENT_HOME", str(home))
    registry = home / ".copilot-extensions" / "registry"
    assert cfg._agent_worktrees_home() == registry
    repository = tmp_path / "repository"
    repository.mkdir()
    report = {"schema": "agent-worktrees.configuration", "version": 1, "context": {
        "repository_id": "selected-repository", "execution_machine": "worker",
        "installation_cell": str(registry), "binding": "unbound", "base_root": str(repository),
    }}
    if delivered is not None:
        # A session that started on the legacy footprint carries the legacy registry cell.
        inherited = json.loads(json.dumps(report))
        inherited["context"]["installation_cell"] = str(
            home / ".agent-worktrees" if delivered == "legacy-registry" else tmp_path / "foreign-cell"
        )
        monkeypatch.setenv("AGENT_CONFIGURATION_CONTEXT", json.dumps(inherited))
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        environment = kwargs["env"]
        assert isinstance(environment, dict)
        assert argv[0] == str(pythons["app"])
        assert "AGENT_HOME" not in environment
        assert "AGENT_WORKTREES_HOME" not in environment
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, json.dumps(report).encode(), b"")

    monkeypatch.setattr(subprocess, "run", run)

    def owner() -> object:
        return configuration_layers.owner_report(
            repository, state_policy=lambda root: ("ready", False),
        )

    if delivered == "foreign":
        with pytest.raises(ValueError, match="differs from the current owner"):
            owner()
    else:
        assert owner() == report
    assert len(calls) == 1


@pytest.mark.parametrize("typed", [False, True])
def test_readonly_same_cell_state_root_preserves_compatibility_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, typed: bool,
) -> None:
    module = _module()
    monkeypatch.setenv("COPILOT_EXTENSIONS_READONLY_PROBE", "isolated-imports-v1")
    readiness = module._readiness_support()
    monkeypatch.setattr(module, "_load_peer_launch", lambda: _FakePeerLaunch)
    monkeypatch.setattr(
        module.subprocess, "run",
        lambda argv, **kwargs: subprocess.CompletedProcess(
            argv, 126, stdout=json.dumps(readiness.REFUSAL) if typed else "",
            stderr="peer context refused",
        ),
    )
    expected = readiness.ProbeContractError if typed else _FakePeerLaunch.ContextRefused
    with pytest.raises(expected):
        module._run_state_root_same_cell(
            {"pluginRoot": str(tmp_path)}, "explicit", cwd=tmp_path, project=None,
        )


def test_worktrees_command_override_still_wins_over_explicit_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A test-only AGENT_WORKTREES_COMMAND override must still take priority,
    # matching _worktrees_command's own explicit-wins precedence.
    module = _module()
    monkeypatch.setenv("COPILOT_EXTENSIONS_CONTEXT", "explicit")
    monkeypatch.setenv("AGENT_WORKTREES_COMMAND", "agent-worktrees")
    monkeypatch.setattr(
        module, "_validate_index_owner_or_refuse",
        lambda _ctx: pytest.fail("same-cell path selected despite command override"),
    )

    def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            argv, 0,
            stdout=json.dumps({
                "requires_external": True, "bound": True, "source": "knowledge_repo",
                "repo": "dotfiles", "state_root": str(tmp_path / "knowledge"), "error": None,
            }),
            stderr="",
        )

    (tmp_path / "knowledge").mkdir()
    monkeypatch.setattr(module.subprocess, "run", fake_run)

    state, path = module._external_state_root(tmp_path)
    assert state == "ready"


def test_packaged_peer_launch_bytes_are_canonical() -> None:
    root = Path(__file__).resolve().parents[3]
    packaged = PLUGIN / "src" / "agent_index" / "_peer_launch.py"
    assert (root / "libs" / "peer-launch" / "peer_launch.py").read_bytes() == packaged.read_bytes()
    context_dir = root / "libs" / "installation-context"
    assert (
        (context_dir / "installation_context.py").read_bytes()
        == (PLUGIN / "src" / "agent_index" / "_installation_context.py").read_bytes()
    )
    for fragment in sorted(context_dir.glob("_installation_context_*.py")):
        if fragment.name == "_installation_context_worker.py":
            continue
        assert fragment.read_bytes() == (PLUGIN / "src" / "agent_index" / fragment.name).read_bytes()


def test_invalid_local_config_never_falls_through(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _module()
    repo = _repo(tmp_path / "repo", requires_external=True)
    local = repo / ".agent-index" / "config.yaml"
    local.parent.mkdir(parents=True)
    local.write_text("indexers: [\n", encoding="utf-8")
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    _write_active(knowledge)
    called = False

    def external(_root: Path) -> tuple[str, Path]:
        nonlocal called
        called = True
        return "ready", knowledge

    monkeypatch.setattr(module, "_configuration_knowledge_root", external)

    result = module.resolve(repo)

    assert result["opted_in"] is False
    assert result["reason"] == "repository-config-invalid"
    assert called is False


def test_agent_index_repo_override_selects_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _module()
    repo = _repo(tmp_path / "repo")
    config = _write_active(repo)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.setenv("AGENT_INDEX_REPO", str(repo))

    result = module.resolve(elsewhere)

    assert result["opted_in"] is True
    assert Path(result["config"]) == config.resolve()


def test_invalid_agent_index_repo_override_never_uses_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _module()
    repo = _repo(tmp_path / "repo")
    _write_active(repo)
    monkeypatch.setenv("AGENT_INDEX_REPO", str(tmp_path / "missing"))

    result = module.resolve(repo)

    assert result["opted_in"] is False
    assert result["reason"] == "repository-override-unavailable"


def test_valid_forwarded_config_preserves_remote_activation(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _module()
    raw = json.dumps({"indexers": [{"machine": "primary"}]}).encode("utf-8")
    monkeypatch.setenv(
        "AGENT_INDEX_CONFIG_DATA_B64",
        base64.urlsafe_b64encode(raw).decode("ascii"),
    )

    result = module.resolve()

    assert result["opted_in"] is True
    assert result["source"] == "forwarded"
    assert result["indexers"] == [{"machine": "primary"}]


def test_legacy_repository_config_falls_back_when_canonical_absent(
    tmp_path: Path,
) -> None:
    module = _module()
    repo = _repo(tmp_path / "repo")
    config = repo / ".copilot-extensions" / "agent-index" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("indexer:\n  machine: legacy\n", encoding="utf-8")

    result = module.resolve(repo)

    assert result["opted_in"] is True
    assert Path(result["config"]) == config.resolve()
    assert result["indexers"] == [{"machine": "legacy"}]


def test_shareable_base_merges_with_repo_local_overlay(
    tmp_path: Path,
) -> None:
    module = _module()
    repo = _repo(tmp_path / "repo")
    legacy = repo / ".copilot-extensions" / "agent-index" / "config.yaml"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("indexer:\n  machine: legacy\n", encoding="utf-8")
    config = _write_active(repo)

    result = module.resolve(repo)

    assert result["opted_in"] is True
    assert Path(result["config"]) == config.resolve()
    assert result["indexers"] == [{"machine": "legacy"}]
    assert result["sources"] == [{"name": "git:example", "repo": "example"}]


def test_repo_local_machine_overlay_wins_over_in_repo_for_duplicate_names(
    tmp_path: Path,
) -> None:
    module = _module()
    repo = _repo(tmp_path / "repo")
    config = repo / ".agent-index" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(
        "corpus:\n"
        "  sources:\n"
        "    - name: github:example-org/example-repo\n"
        "      trust_domain: harness\n",
        encoding="utf-8",
    )
    overlay = repo / ".copilot-extensions" / "agent-index" / "config.yaml"
    overlay.parent.mkdir(parents=True)
    overlay.write_text(
        "indexer:\n"
        "  machine: overlay-box\n"
        "  ssh: overlay-box\n"
        "corpus:\n"
        "  sources:\n"
        "    - name: github:example-org/example-repo\n"
        "      trust_domain: machine-local\n"
        "    - name: github:ThomasMichon/copilot-extensions\n"
        "      trust_domain: machine-local\n",
        encoding="utf-8",
    )

    result = module.resolve(repo)

    assert result["opted_in"] is True
    assert Path(result["config"]) == config.resolve()
    assert result["indexers"] == [{"machine": "overlay-box", "ssh": "overlay-box"}]
    assert result["sources"] == [
        {
            "name": "github:example-org/example-repo",
            "trust_domain": "machine-local",
        },
        {
            "name": "github:ThomasMichon/copilot-extensions",
            "trust_domain": "machine-local",
        },
    ]


def test_duplicate_source_name_uses_higher_precedence_machine_local_layer(
    tmp_path: Path,
) -> None:
    module = _module()
    repo = _repo(tmp_path / "repo")
    config = repo / ".agent-index" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(
        "corpus:\n"
        "  sources:\n"
        "    - name: git:dotfiles\n"
        "      repo: dotfiles\n"
        "      trust_domain: shareable\n",
        encoding="utf-8",
    )
    overlay = repo / ".copilot-extensions" / "agent-index" / "config.yaml"
    overlay.parent.mkdir(parents=True)
    overlay.write_text(
        "corpus:\n"
        "  sources:\n"
        "    - name: git:dotfiles\n"
        "      repo: override\n"
        "      trust_domain: overlay\n",
        encoding="utf-8",
    )

    result = module.resolve(repo)

    assert result["opted_in"] is True
    assert result["sources"] == [
        {"name": "git:dotfiles", "repo": "override", "trust_domain": "overlay"}
    ]


def test_knowledge_overlay_beats_in_repo_base_for_duplicate_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qualified_owner_reply: None,
) -> None:
    module = _module()
    repo = _repo(tmp_path / "repo", requires_external=True)
    config = repo / ".agent-index" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(
        "corpus:\n"
        "  sources:\n"
        "    - name: github:example-org/example-repo\n",
        encoding="utf-8",
    )
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    knowledge_config = knowledge / ".agent-index" / "config.yaml"
    knowledge_config.parent.mkdir(parents=True)
    knowledge_config.write_text(
        "corpus:\n"
        "  sources:\n"
        "    - name: github:example-org/example-repo\n"
        "      repo: knowledge-copy\n"
        "    - name: git:dotfiles\n"
        "      repo: dotfiles\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        module, "_configuration_knowledge_root", lambda _root: ("ready", knowledge)
    )
    _deliver_configuration(monkeypatch, repo, knowledge)

    result = module.resolve(repo)

    assert result["opted_in"] is True
    assert Path(result["config"]) == config.resolve()
    assert result["sources"] == [
        {"name": "github:example-org/example-repo", "repo": "knowledge-copy"},
        {"name": "git:dotfiles", "repo": "dotfiles"},
    ]


def test_knowledge_grafts_over_canonical_repository_namespace_for_duplicate_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qualified_owner_reply: None,
) -> None:
    module = _module()
    repo = _repo(tmp_path / "repo", requires_external=True)
    config = repo / ".agent-index" / "config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text(
        "corpus:\n"
        "  sources:\n"
        "    - name: git:dotfiles\n"
        "      repo: repo-base\n",
        encoding="utf-8",
    )
    overlay = repo / ".copilot-extensions" / "agent-index" / "config.yaml"
    overlay.parent.mkdir(parents=True)
    overlay.write_text(
        "corpus:\n"
        "  sources:\n"
        "    - name: git:dotfiles\n"
        "      repo: machine-local\n",
        encoding="utf-8",
    )
    knowledge = tmp_path / "knowledge"
    knowledge.mkdir()
    knowledge_config = knowledge / ".agent-index" / "config.yaml"
    knowledge_config.parent.mkdir(parents=True)
    knowledge_config.write_text(
        "corpus:\n"
        "  sources:\n"
        "    - name: git:dotfiles\n"
        "      repo: knowledge\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        module, "_configuration_knowledge_root", lambda _root: ("ready", knowledge)
    )
    _deliver_configuration(monkeypatch, repo, knowledge)

    result = module.resolve(repo)

    assert result["opted_in"] is True
    assert result["sources"] == [{"name": "git:dotfiles", "repo": "knowledge"}]


def test_marketplace_overlay_merges_on_top_of_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qualified_owner_reply: None,
) -> None:
    module = _module()
    repo = _repo(tmp_path / "repo")
    config = _write_active(repo)
    overlay = (
        repo
        / ".copilot-extensions"
        / "agent-index"
        / "marketplaces"
        / "example-marketplace"
        / "config.yaml"
    )
    overlay.parent.mkdir(parents=True)
    overlay.write_text(
        "indexers:\n"
        "  - machine: overlay\n"
        "    ssh: overlay\n"
        "indexer:\n"
        "  machine: overlay\n"
        "  ssh: overlay\n",
        encoding="utf-8",
    )
    monkeypatch.setenv(
        "COPILOT_EXTENSIONS_CONTEXT",
        json.dumps({"marketplaceId": "example-marketplace"}),
    )
    cell = tmp_path / "cell"
    monkeypatch.setattr(
        _knowledge_overlay, "_validate_index_owner_or_refuse",
        lambda *args: {"cellRoot": str(cell), "pluginRoot": str(cell / "plugins" / "agent-index")},
    )
    monkeypatch.setenv("AGENT_CONFIGURATION_CONTEXT", json.dumps({
        "schema": "agent-worktrees.configuration", "version": 1,
        "context": {
            "repository_id": "declared-repository", "execution_machine": "declared-machine",
            "installation_cell": str(cell), "binding": "unbound", "base_root": str(repo),
        },
        "repository_machine_root": str(tmp_path / "unconfigured-project"),
    }))

    result = module.resolve(repo)

    assert result["opted_in"] is True
    assert Path(result["config"]) == config.resolve()
    assert result["indexers"] == [{"machine": "overlay", "ssh": "overlay"}]
    assert result["sources"] == [{"name": "git:example", "repo": "example"}]


def test_invalid_forwarded_config_never_falls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = _module()
    repo = _repo(tmp_path / "repo")
    _write_active(repo)
    monkeypatch.setenv("AGENT_INDEX_CONFIG_DATA_B64", "not-base64")

    result = module.resolve(repo)

    assert result["opted_in"] is False
    assert result["reason"] == "forwarded-config-invalid"
