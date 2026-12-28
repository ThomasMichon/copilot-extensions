"""Smoke tests for the agent-logger scaffold."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from platform import system as _platform_system

import pytest
import yaml

from agent_logger import __version__
from agent_logger.__main__ import main as cli_main
from agent_logger.config import (
    DEFAULTS,
    RepositoryConfigError,
    find_repo_config,
    load_config,
)
from agent_logger.repo_trust import _normalize_git_remote
from agent_logger.segmenter import prepare_log
from agent_logger.segmenter.platform import detect_machine, sanitize_path_component

from .conftest import git_test_env as _git_test_env
from .conftest import init_git_repo as _init_git_repo


def test_version_matches_build_info() -> None:
    """``_build_info.__version__`` must track ``pyproject.toml`` (version triplet)."""
    pyproject = (Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(
        encoding="utf-8"
    )
    match = re.search(r'^version\s*=\s*"([^"]+)"', pyproject, re.MULTILINE)
    assert match, "version not found in pyproject.toml"
    assert __version__ == match.group(1)


def test_runtime_is_reconciled_on_every_machine() -> None:
    plugin_root = Path(__file__).resolve().parents[1]
    manifest = json.loads((plugin_root / "plugin.json").read_text(encoding="utf-8"))
    install_ps1 = (plugin_root / "scripts" / "install.ps1").read_text(
        encoding="utf-8"
    )
    install_sh = (plugin_root / "scripts" / "install.sh").read_text(
        encoding="utf-8"
    )

    assert manifest["runtimeScope"] == "universal"
    assert "[System.IO.FileShare]::None" in install_ps1
    assert "Timed out waiting for the agent-logger install lock" in install_ps1
    assert "$lockContended" in install_ps1
    assert "$script:SkipPackageInstall" in install_ps1
    assert "$script:SkipStamp" in install_ps1
    assert "Refusing stale agent-logger" in install_ps1
    assert "'stamped-version' = $SrcVersion" in install_ps1
    assert "[IO.File]::Replace($tmp, $path, [NullString]::Value)" in install_ps1
    assert "[IO.File]::Move($tmp, $path)" in install_ps1
    assert "Move-Item -LiteralPath $tmp -Destination $path -Force" not in install_ps1
    assert (
        "$Action -in @('install', 'update', 'provision', 'stamp')" in install_ps1
    )
    assert "$lockContended -and $Action" not in install_ps1
    assert "ConvertTo-AgentLoggerVersionKey" in install_ps1
    assert ".install-complete.json" in install_ps1
    assert 'flock -w 300 8' in install_sh
    assert "__install_lock_contended" in install_sh
    assert "SKIP_PACKAGE_INSTALL" in install_sh
    assert "__version_cmp" in install_sh
    assert "SKIP_STAMP" in install_sh
    assert "printf '%s' -1" in install_sh
    assert "refusing stale agent-logger" in install_sh
    assert "left_major" in install_sh
    assert 'elif [[ -f "$INSTALL_DIR/deploy-manifest.json" ]]' in install_sh
    assert 'mv -f "$version_tmp" "${INSTALL_DIR}/stamped-version"' in install_sh
    assert '"$ACTION" =~ ^(install|update|provision|stamp)$' in install_sh
    assert (
        '"$__install_lock_contended" = 1 && "$ACTION" =~ ^(install|update|provision)'
        not in install_sh
    )
    assert 'VENV="$INSTALL_DIR/versions/$__current"' in install_sh
    assert (
        'if [[ "$SKIP_PACKAGE_INSTALL" = 0 ]]; then _write_runtime_manifest || exit 1; fi'
        in install_sh
    )
    assert ".install-complete.json" in install_sh


def test_posix_legacy_manifest_uses_the_canonical_lifecycle_writer() -> None:
    installer = (Path(__file__).resolve().parents[1] / "scripts/install.sh").read_text(encoding="utf-8")
    writer = installer.split("_write_runtime_manifest() {", 1)[1].split("\n}", 1)[0]
    assert '"$SCRIPT_DIR/command_binding.py"' in writer
    assert "--publish-legacy --write-manifest" in writer
    assert '--source-payload-root "$source_path"' in writer
    assert '--project-root "$__publication_project"' in writer
    assert "Command ownership validation refused Logger deploy-manifest publication." in writer


def test_log_writer_is_a_read_only_renderer() -> None:
    plugin_root = Path(__file__).resolve().parents[1]
    agent = (plugin_root / "agents" / "session-log-writer.agent.md").read_text(
        encoding="utf-8"
    )
    log_skill = (plugin_root / "skills" / "log-session" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    backlog_skill = (
        plugin_root / "runbooks" / "process-backlog" / "RUNBOOK.md"
    ).read_text(encoding="utf-8")
    backlog_manifest = (
        plugin_root / "runbooks" / "process-backlog" / "references" / "manifest.json"
    ).read_text(encoding="utf-8")

    assert "Remain read-only." in agent
    assert "agent-logger:artifact" in agent
    assert "action: create|append" in agent
    assert "boundary: <16 lowercase hex characters>" in agent
    assert "base_sha256: <64 lowercase hex characters; append only>" in agent
    assert '"status": "rendered"' in agent
    assert '"target_log_path": "<prep.log_path>"' in log_skill
    assert "`create` -- the path must equal `target_log_path`" in log_skill
    assert "`append` -- the target must exist" in log_skill
    assert "Recompute its SHA-256 immediately before" in log_skill
    assert '"return": "json"' in backlog_skill
    assert json.loads(backlog_manifest)["return"] == "json"
    assert "Reject non-`.md` targets" in backlog_skill
    assert "recompute SHA-256" in backlog_skill


def test_config_defaults_and_home(tmp_path: Path) -> None:
    cfg = load_config(home=tmp_path)
    assert cfg.home == tmp_path
    # Unset paths resolve under the home dir.
    assert cfg.store_dir == tmp_path / "session-digests"
    assert cfg.sync_path == tmp_path / "sessions"
    assert cfg.sync_target == "local"
    assert cfg.voice_pack == "none"
    assert cfg.note_marker == DEFAULTS["log"]["note_marker"]


def test_config_user_override(tmp_path: Path) -> None:
    (tmp_path / "config.yaml").write_text(
        "sync:\n  target: onedrive\nlog:\n  voice_pack: custom\n",
        encoding="utf-8",
    )
    cfg = load_config(home=tmp_path)
    assert cfg.sync_target == "onedrive"
    assert cfg.voice_pack == "custom"


@pytest.mark.parametrize("level", range(4))
def test_native_organization_four_tiers_and_source_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: Any, qualified_owner_reply: Any,
) -> None:
    from agent_logger import repo_trust

    base, knowledge, home, local = (
        tmp_path / name for name in ("base", "knowledge", "home", "project-local")
    )
    for path in (base, knowledge, home, local):
        path.mkdir()
    (base / ".git").mkdir()
    (base / ".agent-logger.yaml").write_text("log:\n  note_marker: base\n", encoding="utf-8")
    (knowledge / ".agent-logger.yaml").write_text(
        "log:\n  note_marker: knowledge\n  root: knowledge-logs\n"
        if level >= 1 else "{}\n", encoding="utf-8",
    )
    if level >= 2:
        (home / "config.yaml").write_text("log:\n  note_marker: machine\n", encoding="utf-8")
    if level >= 3:
        (local / ".agent-logger.yaml").write_text(
            "log:\n  note_marker: repository-machine\n", encoding="utf-8",
        )
    monkeypatch.setattr(repo_trust, "repo_config_is_trusted", lambda root: True)
    monkeypatch.setenv("AGENT_CONFIGURATION_CONTEXT", json.dumps({
        "schema": "agent-worktrees.configuration", "version": 1,
        "context": {
            "repository_id": "repo-registered", "execution_machine": "machine-a",
            "installation_cell": "cell-a", "binding": "bound",
            "base_root": str(base), "knowledge_root": str(knowledge),
        },
        "repository_machine_root": str(local),
    }))
    monkeypatch.chdir(base)

    result = load_config(home=home)

    assert result.note_marker == ("base", "knowledge", "machine", "repository-machine")[level]
    assert result.configuration_provenance["/log/note_marker"]["id"] == (
        "repository", "knowledge", "machine", "repository-machine",
    )[level]
    if level >= 1:
        assert result.log_root == knowledge / "knowledge-logs"
        assert result.configuration_provenance["/log/root"]["source"]["root"] == str(knowledge)


def test_native_present_optional_binding_owner_refusal_fails_consumer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from configuration_layers import ConfigurationError

    from agent_logger import configuration_layers

    if os.name != "nt":
        pytest.skip("Windows-native command-prefix control")
    base = tmp_path / "base"
    (base / ".git").mkdir(parents=True)
    (base / ".agent-logger.yaml").write_text("log: {}\n", encoding="utf-8")
    command = tmp_path / "owner.cmd"
    command.write_text("@echo off\r\nexit /b 1\r\n", encoding="utf-8")
    monkeypatch.delenv("AGENT_CONFIGURATION_CONTEXT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(configuration_layers, "_legacy_owner_prefix", lambda: [str(command)])
    monkeypatch.chdir(base)

    with pytest.raises(ConfigurationError, match="refused"):
        load_config(home=tmp_path / "home")


@pytest.mark.no_autotrust
def test_native_standalone_unbound_logger_never_bootstraps_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "base"
    (root / ".git").mkdir(parents=True)
    (root / ".agent-logger.yaml").write_text("log:\n  note_marker: standalone\n", encoding="utf-8")
    owner_home = tmp_path / "unprovisioned-owner"
    monkeypatch.setenv("AGENT_HOME", str(owner_home))
    monkeypatch.setenv("AGENT_LOGGER_TRUST_REPO_CONFIG", str(root))
    monkeypatch.delenv("AGENT_CONFIGURATION_CONTEXT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail(
        "an unready optional owner must not launch a bootstrap or command",
    ))

    result = load_config(home=tmp_path / "home", repo_start=root)

    assert result.note_marker == "standalone"
    assert result.configuration_provenance == {}
    assert not owner_home.exists()


def test_native_bound_organization_path_escape_is_not_hidden_by_machine_preference(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qualified_owner_reply: Any,
) -> None:
    from agent_logger import repo_trust

    base, knowledge, home, local = (
        tmp_path / name for name in ("base", "knowledge", "home", "local")
    )
    for root in (base, knowledge, home, local):
        root.mkdir()
    (base / ".git").mkdir()
    (base / ".agent-logger.yaml").write_text("log: {}\n", encoding="utf-8")
    (knowledge / ".agent-logger.yaml").write_text("log:\n  root: ../escape\n", encoding="utf-8")
    (home / "config.yaml").write_text(f"log:\n  root: {home}\n", encoding="utf-8")
    monkeypatch.setattr(repo_trust, "repo_config_is_trusted", lambda root: True)
    monkeypatch.setenv("AGENT_CONFIGURATION_CONTEXT", json.dumps({
        "schema": "agent-worktrees.configuration", "version": 1,
        "context": {
            "repository_id": "declared-repository", "execution_machine": "declared-machine",
            "installation_cell": "declared-cell", "binding": "bound",
            "base_root": str(base), "knowledge_root": str(knowledge),
        },
        "repository_machine_root": str(local),
    }))
    monkeypatch.chdir(base)

    with pytest.raises(RepositoryConfigError, match="must not escape"):
        load_config(home=home)


def test_native_bound_knowledge_organization_without_base_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qualified_owner_reply: Any,
) -> None:
    from agent_logger import repo_trust

    base, knowledge, local = (tmp_path / name for name in ("base", "knowledge", "local"))
    for root in (base, knowledge, local):
        root.mkdir()
    (base / ".git").mkdir()
    (knowledge / ".agent-logger.yaml").write_text(
        "log:\n  note_marker: knowledge-only\n", encoding="utf-8",
    )
    monkeypatch.setattr(repo_trust, "repo_config_is_trusted", lambda root: True)
    monkeypatch.setenv("AGENT_CONFIGURATION_CONTEXT", json.dumps({
        "schema": "agent-worktrees.configuration", "version": 1,
        "context": {
            "repository_id": "declared-repository", "execution_machine": "declared-machine",
            "installation_cell": "declared-cell", "binding": "bound",
            "base_root": str(base), "knowledge_root": str(knowledge),
        },
        "repository_machine_root": str(local),
    }))
    monkeypatch.chdir(base)

    result = load_config(home=tmp_path / "home")
    assert result.note_marker == "knowledge-only"
    assert result.configuration_provenance["/log/note_marker"]["origin"] == "knowledge"


@pytest.mark.parametrize("matching_cell", [True, False])
def test_native_implicit_logger_cell_checked_before_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, matching_cell: Any, qualified_owner_reply: Any,
) -> Any:
    from agent_logger import configuration_layers

    base = tmp_path / "base"
    (base / ".git").mkdir(parents=True)
    (base / ".agent-logger.yaml").write_text("log:\n  note_marker: scoped\n", encoding="utf-8")
    own = tmp_path / "marketplaces" / "own-cell" / "plugins" / "agent-logger"
    own.mkdir(parents=True)
    cell = own.parent.parent
    calls = []

    def validate(owner: Any, root: Any, pointer: Any) -> Any:
        calls.append((owner, root, pointer))
        return {"cellRoot": str(cell), "pluginRoot": str(own)}

    monkeypatch.setattr(configuration_layers._peer_launch, "validate_owner", validate)
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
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
        assert load_config(home=own, repo_start=base).note_marker == "scoped"
    else:
        with pytest.raises(ValueError, match="another installation cell"):
            load_config(home=own, repo_start=base)
    assert calls == [("agent-logger", own, str(own / "install.json"))]


@pytest.fixture
def qualified_owner_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    """Organization tests supply their qualified owner transport independently."""
    from agent_logger import configuration_layers

    monkeypatch.setattr(
        configuration_layers, "read_owner_context",
        lambda *args, **kwargs: json.loads(os.environ["AGENT_CONFIGURATION_CONTEXT"]),
    )


@pytest.mark.parametrize("peer", ["absent", "old", "refused"])
@pytest.mark.parametrize("delivered", [False, True])
def test_native_optional_namespaced_logger_owner_compatibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, peer: Any, delivered: Any,
) -> None:
    from configuration_layers import ConfigurationError

    from agent_logger import configuration_layers

    base = tmp_path / "base"
    (base / ".git").mkdir(parents=True)
    (base / ".agent-logger.yaml").write_text("log:\n  note_marker: native\n", encoding="utf-8")
    own = tmp_path / "marketplaces" / "cell" / "plugins" / "agent-logger"
    own.mkdir(parents=True)
    cell = own.parent.parent
    monkeypatch.delenv("COPILOT_EXTENSIONS_CONTEXT", raising=False)
    monkeypatch.delenv("AGENT_CONFIGURATION_CONTEXT", raising=False)
    monkeypatch.setattr(configuration_layers._peer_launch, "validate_owner", lambda *args: {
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
    monkeypatch.setattr(
        configuration_layers._peer_launch, "launch_prefix",
        lambda *args: [sys.executable, "-c", code],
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
            load_config(home=own, repo_start=base)
    else:
        assert load_config(home=own, repo_start=base).note_marker == "native"


def test_repo_config_overrides_log_layout_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(
        "sync:\n  target: onedrive\nlog:\n  path_template: global/{title}.md\n",
        encoding="utf-8",
    )

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "src").mkdir()
    (repo / ".agent-logger.yaml").write_text(
        "\n".join(
            [
                "schema_version: 1",
                "log:",
                "  root: .",
                "  path_template: logs/{year}/{month}.{day} {title}.md",
                "  template: |",
                "    # {title}",
                "",
                "    **Date:** {date}",
                "  narration_style: Use brief section introductions.",
                "  exemplars:",
                "    - docs/example.md",
                "  closing_remark: End with one concise takeaway.",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(repo / "src")

    cfg = load_config(home=home)

    assert cfg.repo_config_path == repo / ".agent-logger.yaml"
    assert find_repo_config() == repo / ".agent-logger.yaml"
    assert cfg.sync_target == "onedrive"
    assert cfg.log_root == repo
    assert cfg.log_path_template == "global/{title}.md"
    assert cfg.log_template is not None
    assert "**Date:** {date}" in cfg.log_template
    assert cfg.narration_style == "Use brief section introductions."
    assert cfg.exemplars == ["docs/example.md"]
    assert cfg.closing_remark == "End with one concise takeaway."


def test_repo_config_sync_local_path_overrides_machine_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """schema v3's one deliberate relaxation: ``sync.local_path`` is honored
    from repo-local config -- the canonical facility-wide sync destination,
    the same absolute value for every machine, closing the exact drift that
    motivated it (a machine with no local sync config at all, or one with a
    stale/wrong path)."""
    home = tmp_path / "home"
    home.mkdir()
    # No config.yaml at all here -- exactly the "never configured" case this
    # field exists to fix.

    # A native absolute path (not a hardcoded POSIX literal): the repo
    # config's local_path must pass this host's own absoluteness check
    # (see config.py's _validate_native_absolute_path), so it has to be
    # built from tmp_path the same way the next test does.
    native_path = str(tmp_path / "mnt" / "nas" / "Lake" / "Copilot" / "sessions")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".agent-logger.yaml").write_text(
        f"schema_version: 3\nsync:\n  local_path: {native_path}\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)

    cfg = load_config(home=home)

    assert cfg.sync_path == Path(native_path)
    # Everything else stays machine-local/default -- only the path moved.
    assert cfg.sync_target == "local"


def test_repo_config_sync_local_path_does_not_affect_other_sync_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The relaxation is scoped to exactly one field -- machine identity,
    the active target choice, and everything else stay machine-local."""
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(
        "sync:\n  target: onedrive\nmachine:\n  name: my-machine\n",
        encoding="utf-8",
    )

    native_path = str(tmp_path / "nas" / "Lake" / "Copilot" / "sessions")
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".agent-logger.yaml").write_text(
        f"schema_version: 3\nsync:\n  local_path: {native_path}\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)

    cfg = load_config(home=home)

    assert cfg.sync_target == "onedrive"  # untouched by the repo config
    assert cfg.sync_path == Path(native_path)


def _foreign_absolute_path() -> str:
    """An absolute path in the OTHER platform's syntax, foreign to this one."""
    if _platform_system() == "Windows":
        return "/mnt/nas/Lake/Copilot/sessions"  # POSIX: no Windows drive letter
    return r"C:\nas\sessions"  # Windows: no POSIX leading "/"


def test_repo_config_foreign_local_path_tolerated_when_target_is_not_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A facility-shared sync.local_path written for the rest of a
    mixed-platform fleet -- "the same absolute value for every machine" --
    has no single string that's a native absolute path on every platform. A
    machine whose own resolved target isn't "local" never consumes this
    value at all, so a foreign-platform value here must not crash the whole
    config load -- and must not leak into Config.sync_path either, since
    other consumers (chronicle corpus root, cold-store resolution, origin
    backfill) read that property regardless of the active sync target."""
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("sync:\n  target: ssh\n", encoding="utf-8")

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".agent-logger.yaml").write_text(
        f"schema_version: 3\nsync:\n  local_path: {_foreign_absolute_path()}\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)

    cfg = load_config(home=home)
    assert cfg.sync_target == "ssh"
    # Stripped, not leaked: falls back to the default <home>/sessions, never
    # the raw foreign-platform string a consumer could misread as relative.
    assert cfg.sync_path == home / "sessions"


def test_repo_config_foreign_local_path_tolerates_null_local_target_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A home config's targets.local can be an explicit null mapping (no
    override at all) -- the pre-merge snapshot must handle that the same
    way Config.sync_path itself always has, not crash with AttributeError."""
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text(
        "sync:\n  target: ssh\n  targets:\n    local: null\n",
        encoding="utf-8",
    )

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".agent-logger.yaml").write_text(
        f"schema_version: 3\nsync:\n  local_path: {_foreign_absolute_path()}\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)

    cfg = load_config(home=home)
    assert cfg.sync_target == "ssh"
    assert cfg.sync_path == home / "sessions"


def test_repo_config_foreign_local_path_restores_machine_local_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A foreign repo override must not discard a machine-local
    sync.targets.local.path a Windows host configured for its own non-local
    consumers (e.g. a cold-store corpus root) -- it must fall back to that
    preceding value, not the global <home>/sessions default."""
    home = tmp_path / "home"
    home.mkdir()
    machine_local_path = tmp_path / "machine-local-corpus"
    (home / "config.yaml").write_text(
        f"sync:\n  target: ssh\n  targets:\n    local:\n      path: '{machine_local_path}'\n",
        encoding="utf-8",
    )

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".agent-logger.yaml").write_text(
        f"schema_version: 3\nsync:\n  local_path: {_foreign_absolute_path()}\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)

    cfg = load_config(home=home)
    assert cfg.sync_target == "ssh"
    assert cfg.sync_path == machine_local_path


def test_repo_config_foreign_local_path_raises_when_target_is_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same foreign-platform value must still raise when this machine's
    own resolved target genuinely is "local" -- the hazard
    (Config.sync_path later doing Path(configured), silently resolving a
    foreign value as relative to the current working directory) is real in
    that case, so the deferred native check must still fire."""
    home = tmp_path / "home"
    home.mkdir()
    # No home config.yaml override here -> the default target is "local".

    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".agent-logger.yaml").write_text(
        f"schema_version: 3\nsync:\n  local_path: {_foreign_absolute_path()}\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)

    with pytest.raises(
        RepositoryConfigError, match=r"sync\.local_path must be an absolute path"
    ):
        load_config(home=home)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("schema_version: 0\nlog: {}\n", "schema_version must be >= 1"),
        ("schema_version: nope\nlog: {}\n", "schema_version must be an integer"),
        ("schema_version: 1\nlog:\n  root: ../logs\n", "must not escape"),
        (
            'schema_version: 1\nlog:\n  path_template: "{repository}/{title}.md"\n',
            r"unsupported placeholder \{repository\}",
        ),
        (
            "schema_version: 1\nlog:\n  template: ['not markdown']\n",
            "log.template must be a non-empty string",
        ),
        (
            "schema_version: 1\nlog:\n  voice_pack: surprise\n",
            r"unsupported field\(s\): voice_pack",
        ),
        (
            "schema_version: 1\nlog:\n  closing_remark: [not, text]\n",
            "log.closing_remark must be null or a non-empty string",
        ),
        (
            "schema_version: 1\nlog:\n  exemplars: [valid, '']\n",
            "log.exemplars must be null",
        ),
        (
            "schema_version: 1\nsync:\n  target: ssh\nlog: {}\n",
            r"sync contains unsupported field\(s\): target",
        ),
        (
            "schema_version: 1\nsync:\n  local_path: relative/path\nlog: {}\n",
            "sync.local_path must be an absolute path",
        ),
        (
            # A bare filesystem root, in THIS host's own native syntax --
            # "/" is only a native-absolute bare root on POSIX (on Windows
            # it isn't native-absolute at all, see the foreign-path case
            # below); "C:\\" is Windows' own equivalent bare drive root.
            "schema_version: 1\nsync:\n  local_path: "
            + ("/" if _platform_system() != "Windows" else "'C:\\'")
            + "\nlog: {}\n",
            "must not be a bare filesystem root",
        ),
        (
            "schema_version: 1\nsync:\n  local_path: '~/nas'\nlog: {}\n",
            "must not use '~'",
        ),
        (
            # A path absolute in the OTHER platform's syntax -- foreign to
            # *this* host regardless of which host runs the suite (see
            # _foreign_absolute_path() and config.py's
            # _validate_native_absolute_path: "a foreign-platform path must
            # never silently resolve relative").
            "schema_version: 1\nsync:\n  local_path: '"
            + _foreign_absolute_path()
            + "'\nlog: {}\n",
            "sync.local_path must be an absolute path",
        ),
    ],
)
def test_repo_config_validation_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str, message: str
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".agent-logger.yaml").write_text(body, encoding="utf-8")
    monkeypatch.chdir(repo)

    with pytest.raises(RepositoryConfigError, match=message):
        load_config(home=tmp_path / "home")


def test_repo_config_forward_compatible_future_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A repo config from a NEWER schema than this build supports is read
    tolerantly: unknown top-level and unknown log fields are ignored (rolling
    updates), while known log fields are still honored."""
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".agent-logger.yaml").write_text(
        "\n".join(
            [
                "schema_version: 99",
                "future_top_block:",
                "  anything: 1",
                "log:",
                "  note_marker: 'NOTE:'",
                "  future_log_field: whatever",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)

    cfg = load_config(home=tmp_path / "home")
    assert cfg.repo_config_path == repo / ".agent-logger.yaml"
    assert cfg.note_marker == "NOTE:"  # known field honored despite unknowns


def test_non_logging_config_ignores_invalid_repo_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".agent-logger.yaml").write_text(
        "schema_version: 1\nlog:\n  root: ../outside\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)

    cfg = load_config(home=tmp_path / "home", include_repo=False)

    assert cfg.repo_config_path is None
    assert cfg.sync_target == "local"


def test_missing_explicit_repo_config_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "missing.yaml"
    monkeypatch.setenv("AGENT_LOGGER_REPO_CONFIG", str(missing))

    with pytest.raises(RepositoryConfigError, match="does not name a file"):
        load_config(home=tmp_path / "home")


@pytest.mark.no_autotrust
def test_explicit_repo_config_env_still_requires_trust(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AGENT_LOGGER_REPO_CONFIG names a *file*, not a trust decision -- an
    untrusted (unregistered) checkout must not be able to bypass the gate
    just because something points this variable at its own repo-local
    file."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, remote="https://example.test/example-owner/demo.git", branch="main")
    config_file = repo / ".agent-logger.yaml"
    config_file.write_text("log:\n  path_template: logs/{title}.md\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_WORKTREES_REPOS_YAML", str(tmp_path / "no-such-registry.yaml"))
    monkeypatch.setenv("AGENT_LOGGER_REPO_CONFIG", str(config_file))

    assert find_repo_config() is None


@pytest.mark.no_autotrust
def test_explicit_repo_config_env_rejects_non_git_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit path with NO git root at all -- e.g. one resolved from an
    agent-worktrees ``reference``-class registration, which is not
    guaranteed to be a git checkout -- must not be unconditionally trusted
    just because there's no git context to evaluate. Falling back to
    "no git root means trusted" would let a non-git reference path (a
    read-only mirror, never an operator-reviewed checkout) bypass the gate
    entirely."""
    plain_dir = tmp_path / "not-a-git-repo"
    plain_dir.mkdir()
    config_file = plain_dir / ".agent-logger.yaml"
    config_file.write_text("log:\n  path_template: logs/{title}.md\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_LOGGER_REPO_CONFIG", str(config_file))

    assert find_repo_config() is None


@pytest.mark.no_autotrust
def test_explicit_repo_config_env_honors_override_for_non_git_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same non-git directory IS honored once the operator explicitly
    confirms it via AGENT_LOGGER_TRUST_REPO_CONFIG -- the override applies
    regardless of whether the path is a git checkout at all."""
    plain_dir = tmp_path / "not-a-git-repo"
    plain_dir.mkdir()
    config_file = plain_dir / ".agent-logger.yaml"
    config_file.write_text("log:\n  path_template: logs/{title}.md\n", encoding="utf-8")
    monkeypatch.setenv("AGENT_LOGGER_REPO_CONFIG", str(config_file))
    monkeypatch.setenv("AGENT_LOGGER_TRUST_REPO_CONFIG", str(plain_dir.resolve()))

    assert find_repo_config() == config_file


@pytest.mark.no_autotrust
def test_explicit_repo_config_env_rejects_symlinked_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AGENT_LOGGER_REPO_CONFIG naming a path under a symlinked ancestor
    directory (e.g. install.sh/install.ps1's config-repo discovery pointing
    at a .config/agent-logger.yaml alias whose .config is a symlink) must
    be rejected -- the leaf-only is_symlink() check misses this, exactly
    like normal discovery's own has_symlink_ancestor guard exists for."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, remote="https://example.test/example-owner/demo.git", branch="main")
    outside_dir = tmp_path / "outside-config"
    outside_dir.mkdir()
    (outside_dir / "agent-logger.yaml").write_text(
        "log:\n  path_template: logs/{title}.md\n", encoding="utf-8"
    )
    (repo / ".config").symlink_to(outside_dir)

    registry = tmp_path / "repos.yaml"
    registry.write_text(
        yaml.safe_dump(
            {
                "repos": {
                    "demo": {
                        "remote": "https://example.test/example-owner/demo.git",
                        "default_branch": "main",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_WORKTREES_REPOS_YAML", str(registry))
    monkeypatch.setenv(
        "AGENT_LOGGER_REPO_CONFIG", str(repo / ".config" / "agent-logger.yaml")
    )

    assert find_repo_config() is None


@pytest.mark.no_autotrust
def test_explicit_repo_config_env_rejects_symlinked_non_git_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AGENT_LOGGER_REPO_CONFIG naming a file whose containing directory is
    ITSELF reached through a symlink, with no git root found anywhere (the
    agent-worktrees `reference`-class registration case), must be rejected
    -- even with an explicit trust override matching the resolved target.
    has_symlink_ancestor() only walks components BETWEEN a root and a
    candidate; it never inspects the root's OWN ancestry, so without an
    independent check here a symlinked fallback root would pass unexamined
    and still load the file at the far end of that link."""
    real_dir = tmp_path / "real-target"
    real_dir.mkdir()
    (real_dir / ".agent-logger.yaml").write_text(
        "log:\n  path_template: logs/{title}.md\n", encoding="utf-8"
    )

    link_dir = tmp_path / "link"
    link_dir.symlink_to(real_dir)
    explicit_via_link = link_dir / ".agent-logger.yaml"

    monkeypatch.setenv("AGENT_LOGGER_REPO_CONFIG", str(explicit_via_link))
    monkeypatch.setenv("AGENT_LOGGER_TRUST_REPO_CONFIG", str(real_dir.resolve()))

    assert find_repo_config() is None


@pytest.mark.no_autotrust
def test_explicit_repo_config_env_accepts_relative_override_with_dotdot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relative AGENT_LOGGER_REPO_CONFIG value containing '..' (e.g.
    ../trusted/.agent-logger.yaml) that resolves to a genuinely trusted,
    non-symlinked directory must NOT be rejected merely for containing
    '..' -- Path.absolute() preserves '..' textually (never normalizes
    it), so comparing that against Path.resolve() (which DOES collapse
    '..') would make the symlinked-fallback-root check added for
    test_explicit_repo_config_env_rejects_symlinked_non_git_root treat
    ordinary lexical normalization as if it were evidence of a symlink,
    incorrectly rejecting a valid trust override."""
    real_dir = tmp_path / "real-target"
    real_dir.mkdir()
    config_file = real_dir / ".agent-logger.yaml"
    config_file.write_text("log:\n  path_template: logs/{title}.md\n", encoding="utf-8")

    cwd_dir = tmp_path / "somewhere"
    cwd_dir.mkdir()
    monkeypatch.chdir(cwd_dir)
    monkeypatch.setenv("AGENT_LOGGER_REPO_CONFIG", "../real-target/.agent-logger.yaml")
    monkeypatch.setenv("AGENT_LOGGER_TRUST_REPO_CONFIG", str(real_dir.resolve()))

    result = find_repo_config()

    assert result is not None
    assert result.resolve() == config_file.resolve()


@pytest.mark.no_autotrust
def test_explicit_repo_config_env_rejects_symlink_masked_by_dotdot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AGENT_LOGGER_REPO_CONFIG naming a path that traverses a symlink and
    then backs out of it via '..' (e.g. .../link/../trusted/.agent-logger.yaml,
    where 'link' is a symlink) must still be rejected -- a normpath()-style
    lexical '..' collapse performed BEFORE comparing against .resolve()
    would erase the fact the literal route passed through 'link' first,
    since the collapsed form (.../trusted) has no symlink component left to
    catch. This must be rejected even though the FINAL resolved target is a
    perfectly ordinary, non-symlinked, explicitly trusted directory."""
    real_dir = tmp_path / "real-target"
    real_dir.mkdir()
    config_file = real_dir / ".agent-logger.yaml"
    config_file.write_text("log:\n  path_template: logs/{title}.md\n", encoding="utf-8")

    link_target = tmp_path / "link-target"
    link_target.mkdir()
    link_dir = tmp_path / "link"
    link_dir.symlink_to(link_target)

    explicit_via_dotdot = link_dir / ".." / "real-target" / ".agent-logger.yaml"

    monkeypatch.setenv("AGENT_LOGGER_REPO_CONFIG", str(explicit_via_dotdot))
    monkeypatch.setenv("AGENT_LOGGER_TRUST_REPO_CONFIG", str(real_dir.resolve()))

    assert find_repo_config() is None


@pytest.mark.no_autotrust
def test_explicit_repo_config_env_accepts_relative_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A RELATIVE AGENT_LOGGER_REPO_CONFIG value must still be honored for a
    genuinely trusted, non-symlinked repo -- has_symlink_ancestor() computes
    relative_to() between the (always absolute) discovered git root and the
    explicit path, which raises (failing *unsafe*) if the explicit path was
    left relative while the root is absolute. A real relative override
    (e.g. a machine-local script invoking with a repo-relative path) must
    not be rejected just because of this internal representation mismatch."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, remote="https://example.test/example-owner/demo.git", branch="main")
    config_file = repo / ".agent-logger.yaml"
    config_file.write_text("log:\n  path_template: logs/{title}.md\n", encoding="utf-8")

    registry = tmp_path / "repos.yaml"
    registry.write_text(
        yaml.safe_dump(
            {
                "repos": {
                    "demo": {
                        "remote": "https://example.test/example-owner/demo.git",
                        "default_branch": "main",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_WORKTREES_REPOS_YAML", str(registry))
    monkeypatch.chdir(repo)
    monkeypatch.setenv("AGENT_LOGGER_REPO_CONFIG", ".agent-logger.yaml")

    assert find_repo_config() == config_file


@pytest.mark.no_autotrust
def test_repo_config_rejects_symlinked_candidate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A committed/local symlink standing in for .agent-logger.yaml must be
    rejected outright -- discovery must never follow a link out of the
    checkout to read arbitrary machine-local YAML."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, remote="https://example.test/example-owner/demo.git", branch="main")
    outside_target = tmp_path / "outside.yaml"
    outside_target.write_text("log:\n  path_template: logs/{title}.md\n", encoding="utf-8")
    (repo / ".agent-logger.yaml").symlink_to(outside_target)

    registry = tmp_path / "repos.yaml"
    registry.write_text(
        yaml.safe_dump(
            {
                "repos": {
                    "demo": {
                        "remote": "https://example.test/example-owner/demo.git",
                        "default_branch": "main",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_WORKTREES_REPOS_YAML", str(registry))
    monkeypatch.chdir(repo)

    assert find_repo_config() is None


@pytest.mark.no_autotrust
def test_repo_config_rejects_symlinked_ancestor_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Checking only the leaf file misses a repo committing an INTERMEDIATE
    directory (e.g. .config) as a symlink -- candidate.is_file() would still
    follow it to read arbitrary content outside the checkout even though the
    leaf itself is an ordinary file."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, remote="https://example.test/example-owner/demo.git", branch="main")
    outside_dir = tmp_path / "outside-config"
    outside_dir.mkdir()
    (outside_dir / "agent-logger.yaml").write_text(
        "log:\n  path_template: logs/{title}.md\n", encoding="utf-8"
    )
    (repo / ".config").symlink_to(outside_dir)

    registry = tmp_path / "repos.yaml"
    registry.write_text(
        yaml.safe_dump(
            {
                "repos": {
                    "demo": {
                        "remote": "https://example.test/example-owner/demo.git",
                        "default_branch": "main",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_WORKTREES_REPOS_YAML", str(registry))
    monkeypatch.chdir(repo)

    assert find_repo_config() is None


@pytest.mark.no_autotrust
def test_repo_config_ignores_registry_entry_with_non_string_default_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A malformed registry entry (default_branch: 123) must not be coerced
    into a plausible-looking branch name via str(...) -- that could
    spuriously trust a checkout whose actual branch happens to match the
    coerced text."""
    repo = tmp_path / "repo"
    _init_git_repo(
        repo, remote="https://example.test/example-owner/demo.git", branch="123"
    )
    (repo / ".agent-logger.yaml").write_text(
        "log:\n  path_template: logs/{title}.md\n", encoding="utf-8"
    )

    registry = tmp_path / "repos.yaml"
    registry.write_text(
        yaml.safe_dump(
            {
                "repos": {
                    "demo": {
                        "remote": "https://example.test/example-owner/demo.git",
                        "default_branch": 123,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_WORKTREES_REPOS_YAML", str(registry))
    monkeypatch.chdir(repo)

    assert find_repo_config() is None


@pytest.mark.no_autotrust
def test_repo_config_ignored_on_conflicting_registered_default_branches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A checkout with two local remotes that each match a DIFFERENT
    registered project, with different default branches, has no single
    resolvable trust decision -- must fail safe to untrusted rather than
    picking whichever remote git happens to enumerate first."""
    repo = tmp_path / "repo"
    _init_git_repo(
        repo,
        remote="https://example.test/example-owner/demo.git",
        branch="main",
        remote_name="origin",
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "remote",
            "add",
            "upstream",
            "https://example.test/example-owner/other.git",
        ],
        check=True,
        env=_git_test_env(),
        timeout=20,
    )
    (repo / ".agent-logger.yaml").write_text(
        "log:\n  path_template: logs/{title}.md\n", encoding="utf-8"
    )

    registry = tmp_path / "repos.yaml"
    registry.write_text(
        yaml.safe_dump(
            {
                "repos": {
                    "demo": {
                        "remote": "https://example.test/example-owner/demo.git",
                        "default_branch": "main",
                    },
                    "other": {
                        "remote": "https://example.test/example-owner/other.git",
                        "default_branch": "develop",
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_WORKTREES_REPOS_YAML", str(registry))
    monkeypatch.chdir(repo)

    assert find_repo_config() is None


@pytest.mark.no_autotrust
def test_repo_config_ignores_global_git_config_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The remote probe must be scoped to the checkout's LOCAL config
    (--local) -- a global/system git config entry matching a registered
    project must not let a checkout with no local remote at all pass the
    gate."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, remote=None, branch="main")
    (repo / ".agent-logger.yaml").write_text(
        "log:\n  path_template: logs/{title}.md\n", encoding="utf-8"
    )

    registry = tmp_path / "repos.yaml"
    registry.write_text(
        yaml.safe_dump(
            {
                "repos": {
                    "demo": {
                        "remote": "https://example.test/example-owner/demo.git",
                        "default_branch": "main",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_WORKTREES_REPOS_YAML", str(registry))

    # Sandbox a fake "global" git config (never touches the real one) that
    # declares the same URL as a remote -- git config --local must ignore it.
    fake_global = tmp_path / "fake-gitconfig"
    subprocess.run(
        [
            "git",
            "config",
            "--file",
            str(fake_global),
            "remote.origin.url",
            "https://example.test/example-owner/demo.git",
        ],
        check=True,
        cwd=repo,
        env=_git_test_env(),
        timeout=20,
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(fake_global))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.chdir(repo)

    assert find_repo_config() is None


def test_config_cli_reports_repository_validation_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".agent-logger.yaml").write_text(
        "schema_version: 1\nlog:\n  root: ../outside\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)
    monkeypatch.setenv("AGENT_LOGGER_HOME", str(tmp_path / "home"))

    assert cli_main(["config"]) == 2
    assert "invalid repository configuration" in capsys.readouterr().err


def test_repo_config_can_be_disabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".agent-logger.yaml").write_text(
        "log:\n  path_template: logs/{title}.md\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)
    monkeypatch.setenv("AGENT_LOGGER_REPO_CONFIG", "0")

    cfg = load_config(home=tmp_path / "home")

    assert cfg.repo_config_path is None
    assert cfg.log_path_template == DEFAULTS["log"]["path_template"]


@pytest.mark.no_autotrust
def test_repo_config_honored_when_registered_and_on_default_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real trust gate: a genuine git checkout whose remote matches a
    registered project, on that project's registered default branch, gets
    its repo-local config honored end to end."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, remote="https://example.test/example-owner/demo.git", branch="main")
    (repo / ".agent-logger.yaml").write_text(
        "log:\n  path_template: logs/{title}.md\n",
        encoding="utf-8",
    )

    registry = tmp_path / "repos.yaml"
    registry.write_text(
        yaml.safe_dump(
            {
                "repos": {
                    "demo": {
                        "remote": "git@example.test:example-owner/demo.git",
                        "default_branch": "main",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_WORKTREES_REPOS_YAML", str(registry))
    monkeypatch.chdir(repo)

    assert find_repo_config() == repo / ".agent-logger.yaml"
    cfg = load_config(home=tmp_path / "home")
    assert cfg.log_path_template == "logs/{title}.md"


@pytest.mark.no_autotrust
def test_repo_config_honored_via_agent_home_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without an explicit AGENT_WORKTREES_REPOS_YAML override, the trust
    gate must still find the registry under $AGENT_HOME -- mirroring
    agent-worktrees' own legacy registry-root fallback -- rather than only
    ever looking under the bare ~/.agent-worktrees default."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, remote="https://example.test/example-owner/demo.git", branch="main")
    (repo / ".agent-logger.yaml").write_text(
        "log:\n  path_template: logs/{title}.md\n",
        encoding="utf-8",
    )

    agent_home = tmp_path / "custom-agent-home"
    registry_dir = agent_home / ".agent-worktrees"
    registry_dir.mkdir(parents=True)
    (registry_dir / "repos.yaml").write_text(
        yaml.safe_dump(
            {
                "repos": {
                    "demo": {
                        "remote": "https://example.test/example-owner/demo.git",
                        "default_branch": "main",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("AGENT_WORKTREES_REPOS_YAML", raising=False)
    monkeypatch.setenv("AGENT_HOME", str(agent_home))
    monkeypatch.chdir(repo)

    assert find_repo_config() == repo / ".agent-logger.yaml"


@pytest.mark.no_autotrust
def test_repo_config_honored_with_non_origin_remote_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A registered checkout using a non-``origin`` local remote name (e.g.
    ``upstream``) must still be trusted -- the gate matches by URL across
    ALL local remotes, not a hardcoded ``origin``."""
    repo = tmp_path / "repo"
    _init_git_repo(
        repo,
        remote="https://example.test/example-owner/demo.git",
        branch="main",
        remote_name="upstream",
    )
    (repo / ".agent-logger.yaml").write_text(
        "log:\n  path_template: logs/{title}.md\n",
        encoding="utf-8",
    )

    registry = tmp_path / "repos.yaml"
    registry.write_text(
        yaml.safe_dump(
            {
                "repos": {
                    "demo": {
                        "remote": "https://example.test/example-owner/demo.git",
                        "default_branch": "main",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_WORKTREES_REPOS_YAML", str(registry))
    monkeypatch.chdir(repo)

    assert find_repo_config() == repo / ".agent-logger.yaml"


@pytest.mark.no_autotrust
def test_repo_config_ignored_when_repo_not_registered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real, matching-remote checkout that simply isn't in the registry
    (or the registry doesn't exist) gets its repo-local config ignored --
    never an error, just treated as absent."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, remote="https://example.test/example-owner/demo.git", branch="main")
    (repo / ".agent-logger.yaml").write_text(
        "log:\n  path_template: logs/{title}.md\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_WORKTREES_REPOS_YAML", str(tmp_path / "no-such-registry.yaml"))
    monkeypatch.chdir(repo)

    assert find_repo_config() is None
    cfg = load_config(home=tmp_path / "home")
    assert cfg.repo_config_path is None
    assert cfg.log_path_template == DEFAULTS["log"]["path_template"]


@pytest.mark.no_autotrust
def test_repo_config_ignored_when_not_on_default_branch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A registered repo checked out on a feature/PR branch (not the
    registered default branch) does not get its repo-local config honored --
    an unreviewed branch must not be able to redirect facility behavior."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, remote="https://example.test/example-owner/demo.git", branch="feature-x")
    (repo / ".agent-logger.yaml").write_text(
        "log:\n  path_template: logs/{title}.md\n",
        encoding="utf-8",
    )

    registry = tmp_path / "repos.yaml"
    registry.write_text(
        yaml.safe_dump(
            {
                "repos": {
                    "demo": {
                        "remote": "https://example.test/example-owner/demo.git",
                        "default_branch": "main",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_WORKTREES_REPOS_YAML", str(registry))
    monkeypatch.chdir(repo)

    assert find_repo_config() is None


@pytest.mark.no_autotrust
def test_repo_config_ignored_when_no_git_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A real git checkout with no ``origin`` remote at all (e.g. a bare
    local scratch clone) can never be a registered project, so its
    repo-local config is ignored."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, remote=None, branch="main")
    (repo / ".agent-logger.yaml").write_text(
        "log:\n  path_template: logs/{title}.md\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)

    assert find_repo_config() is None


@pytest.mark.no_autotrust
def test_repo_config_trust_override_env_bypasses_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``AGENT_LOGGER_TRUST_REPO_CONFIG=<path>`` is a machine-local escape
    hatch for an operator who has independently confirmed one specific
    checkout is safe -- it must never be settable by the repo itself, only
    by the local environment, and it is scoped to that exact resolved path
    (never a global boolean, which would also trust every OTHER unregistered
    checkout probed in the same process)."""
    repo = tmp_path / "repo"
    _init_git_repo(repo, remote=None, branch="main")
    (repo / ".agent-logger.yaml").write_text(
        "log:\n  path_template: logs/{title}.md\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)
    monkeypatch.setenv("AGENT_LOGGER_TRUST_REPO_CONFIG", str(repo.resolve()))

    assert find_repo_config() == repo / ".agent-logger.yaml"


@pytest.mark.no_autotrust
def test_repo_config_trust_override_env_does_not_bypass_other_checkouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Trusting one checkout via the override must not trust a DIFFERENT
    unregistered checkout probed in the same process."""
    trusted = tmp_path / "trusted"
    _init_git_repo(trusted, remote=None, branch="main")
    other = tmp_path / "other"
    _init_git_repo(other, remote=None, branch="main")
    (other / ".agent-logger.yaml").write_text(
        "log:\n  path_template: logs/{title}.md\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AGENT_LOGGER_TRUST_REPO_CONFIG", str(trusted.resolve()))

    assert find_repo_config(other) is None


@pytest.mark.parametrize(
    ("a", "b"),
    [
        (
            "https://example.test/example-owner/demo.git",
            "git@example.test:example-owner/demo.git",
        ),
        (
            "https://example.test/example-owner/demo",
            "ssh://git@example.test/example-owner/demo.git",
        ),
        (
            # Host case is folded; path case here is identical so this
            # doesn't (yet) exercise path-case handling -- see the
            # dedicated case-sensitivity tests below for that.
            "https://EXAMPLE.test/example-owner/demo.git",
            "https://example.test/example-owner/demo",
        ),
    ],
)
def test_normalize_git_remote_matches_equivalent_forms(a: str, b: str) -> None:
    assert _normalize_git_remote(a) == _normalize_git_remote(b)


def test_normalize_git_remote_distinguishes_different_repos() -> None:
    assert _normalize_git_remote(
        "https://example.test/example-owner/demo.git"
    ) != _normalize_git_remote("https://example.test/example-owner/other.git")


def test_normalize_git_remote_path_case_sensitive_on_non_github_host() -> None:
    """A self-hosted Git server (e.g. Gitea) can be case-sensitive on its
    filesystem, so path case is preserved -- not folded -- for any host
    other than github.com."""
    assert _normalize_git_remote(
        "https://example.test/Example-Owner/Demo.git"
    ) != _normalize_git_remote("https://example.test/example-owner/demo.git")


def test_normalize_git_remote_path_case_insensitive_on_github() -> None:
    """github.com is known case-insensitive for owner/repo, so (mirroring
    agent_worktrees.project_state's own identity resolution) a github.com
    remote's path case is folded too."""
    assert _normalize_git_remote(
        "https://github.com/Example-Owner/Demo.git"
    ) == _normalize_git_remote("https://github.com/example-owner/demo")


def test_organization_cli_reports_manifest_ready_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".agent-logger.yaml").write_text(
        "\n".join(
            [
                "schema_version: 1",
                "log:",
                "  root: records",
                "  closing_remark: End with a short summary.",
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(repo)
    monkeypatch.setenv("AGENT_LOGGER_HOME", str(tmp_path / "home"))

    assert cli_main(["organization"]) == 0
    result = json.loads(capsys.readouterr().out)

    assert result["repository_root"] == str(repo)
    assert result["config_path"] == str(repo / ".agent-logger.yaml")
    assert result["manifest"]["output_root"] == str(repo / "records")
    assert result["manifest"]["closing_remark"] == "End with a short summary."


def test_organization_defaults_to_repo_logs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("AGENT_LOGGER_HOME", str(tmp_path / "home"))

    assert cli_main(["organization"]) == 0
    result = json.loads(capsys.readouterr().out)

    assert result["manifest"]["output_root"] == str(repo / "logs")
    assert result["manifest"]["closing_remark"] is None


def test_origin_backfill_corpus_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """The `origin backfill-corpus` CLI tags a multi-machine corpus (Phase 4)."""
    monkeypatch.setenv("AGENT_LOGGER_HOME", str(tmp_path / "home"))
    corpus = tmp_path / "nas"
    sess = corpus / "book2" / "session-state" / "s1"
    sess.mkdir(parents=True)
    (sess / "events.jsonl").write_text("{}\n", encoding="utf-8")
    (sess / "workspace.yaml").write_text(
        "git_root: /home/u/src/test-chamber\n", encoding="utf-8"
    )

    rc = cli_main(
        ["origin", "backfill-corpus", "--root", str(corpus),
         "--harness-repo", "test-chamber"]
    )
    assert rc == 0
    result = json.loads(capsys.readouterr().out)
    assert result["mode"] == "corpus"
    assert result["total"] == 1
    assert result["marked"] == 1
    stamped = json.loads((sess / "origin.json").read_text(encoding="utf-8"))
    assert stamped["source_repo"] == "test-chamber"
    assert stamped["machine"] == "book2"


def test_prepare_log_reports_repo_organization(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".agent-logger.yaml").write_text(
        "\n".join(
            [
                "schema_version: 1",
                "log:",
                "  root: .",
                '  path_template: "logs/{year}/{month}.{day} {title}.md"',
                "  template: |",
                "    ## Summary",
                "",
                "    ## Follow-up",
                "  narration_style: Use short asides.",
                "  closing_remark: Close with one sentence.",
            ]
        ),
        encoding="utf-8",
    )
    home = tmp_path / "home"
    session = home / ".copilot" / "session-state" / "session-id"
    session.mkdir(parents=True)
    (session / "events.jsonl").write_text(
        '{"timestamp": "2026-07-22T18:00:00Z"}\n', encoding="utf-8"
    )
    monkeypatch.chdir(repo)
    monkeypatch.setenv("AGENT_LOGGER_HOME", str(home / ".agent-logger"))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(
        sys,
        "argv",
        ["prepare-session-log", "--json", "--session", "session-id", "--title", "Test"],
    )

    prepare_log.main()

    result = json.loads(capsys.readouterr().out)
    assert result["output_root"] == str(repo)
    assert result["log_path_template"] == "logs/{year}/{month}.{day} {title}.md"
    assert result["log_template"] == "## Summary\n\n## Follow-up"
    assert result["narration_style"] == "Use short asides."
    assert result["closing_remark"] == "Close with one sentence."
    assert Path(result["log_path"]).parent == repo / "logs" / result["date"][:4]


def test_detect_machine_nonempty() -> None:
    assert detect_machine()


def test_sanitize_path_component_ntfs() -> None:
    assert sanitize_path_component('a:b/c"d') == "a -b-c'd"
    assert sanitize_path_component("   ") == "Untitled"
    # Reserved device name gets prefixed.
    assert sanitize_path_component("CON").startswith("_")
