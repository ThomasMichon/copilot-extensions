"""Tests for egress-free plugin staging helpers."""

from __future__ import annotations

import base64
import io
import tarfile
from pathlib import Path

import pytest

from agent_codespaces import plugin_staging as ps


def _make_payload(root: Path, mkt: str, name: str, *, claude_layout: bool = False) -> Path:
    d = root / "installed-plugins" / mkt / name
    (d / "skills" / "demo").mkdir(parents=True)
    if claude_layout:
        (d / ".claude-plugin").mkdir(parents=True)
        (d / ".claude-plugin" / "plugin.json").write_text(
            '{"name": "%s"}' % name, encoding="utf-8"
        )
    else:
        (d / "plugin.json").write_text('{"name": "%s"}' % name, encoding="utf-8")
    (d / "skills" / "demo" / "SKILL.md").write_text("hi", encoding="utf-8")
    return d


def _make_local_payload(repo: Path, mkt: str, name: str) -> Path:
    marketplace = repo / ".ai"
    plugin = marketplace / name
    (marketplace / ".claude-plugin").mkdir(parents=True)
    plugin.mkdir(parents=True)
    (marketplace / ".claude-plugin" / "marketplace.json").write_text(
        '{"name": "%s", "plugins": [{"name": "%s", "source": "./%s"}]}'
        % (mkt, name, name),
        encoding="utf-8",
    )
    (plugin / "plugin.json").write_text(
        '{"name": "%s"}' % name, encoding="utf-8"
    )
    settings = repo / ".github" / "copilot"
    settings.mkdir(parents=True)
    (settings / "settings.json").write_text(
        '{"extraKnownMarketplaces": {"%s": {"source": '
        '{"source": "directory", "path": "./.ai"}}}}' % mkt,
        encoding="utf-8",
    )
    return plugin


def test_parse_source() -> None:
    assert ps.parse_source("example-web-codespace@example-marketplace") == (
        "example-web-codespace", "example-marketplace",
    )
    assert ps.parse_source("noat") is None
    assert ps.parse_source("@only") is None
    assert ps.parse_source("name@") is None


def test_dest_dir_sanitizes_and_roots() -> None:
    assert ps.dest_dir("example-web@mkt") == "$HOME/.acp-staged-plugins/example-web_mkt"
    assert ps.dest_dir("weird/../name@m").startswith("$HOME/.acp-staged-plugins/")
    assert "/" not in ps.dest_dir("weird/../name@m").rsplit("/", 1)[1]


def test_dest_dir_keeps_same_named_marketplaces_distinct() -> None:
    assert ps.dest_dir("example-web@market-a") != ps.dest_dir("example-web@market-b")


def test_host_payload_dir_direct(tmp_path: Path) -> None:
    _make_payload(tmp_path, "example-marketplace", "example-web-codespace")
    got = ps.host_payload_dir("example-web-codespace@example-marketplace", copilot_home=tmp_path)
    assert got == tmp_path / "installed-plugins" / "example-marketplace" / "example-web-codespace"


def test_host_payload_dir_scan_fallback(tmp_path: Path) -> None:
    # Source marketplace suffix differs from the actual marketplace dir; the
    # scan-by-name fallback still finds it.
    _make_payload(tmp_path, "actual-mkt", "myplugin")
    got = ps.host_payload_dir("myplugin@some-alias", copilot_home=tmp_path)
    assert got == tmp_path / "installed-plugins" / "actual-mkt" / "myplugin"


def test_host_payload_dir_missing(tmp_path: Path) -> None:
    assert ps.host_payload_dir("nope@mkt", copilot_home=tmp_path) is None


def test_host_payload_dir_claude_layout(tmp_path: Path) -> None:
    # A local ``.ai`` marketplace plugin carries its manifest at
    # ``.claude-plugin/plugin.json``; host_payload_dir must still find it.
    _make_payload(tmp_path, "dotfiles-plugins", "figma", claude_layout=True)
    got = ps.host_payload_dir("figma@dotfiles-plugins", copilot_home=tmp_path)
    assert got == tmp_path / "installed-plugins" / "dotfiles-plugins" / "figma"


def test_host_payload_dir_claude_layout_scan_fallback(tmp_path: Path) -> None:
    _make_payload(tmp_path, "actual-mkt", "figma", claude_layout=True)
    got = ps.host_payload_dir("figma@some-alias", copilot_home=tmp_path)
    assert got == tmp_path / "installed-plugins" / "actual-mkt" / "figma"


def test_host_payload_dir_prefers_repo_local_marketplace(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    local = _make_local_payload(repo, "dotfiles-plugins", "figma")
    _make_payload(tmp_path, "dotfiles-plugins", "figma")
    got = ps.host_payload_dir(
        "figma@dotfiles-plugins",
        copilot_home=tmp_path,
        repo_roots=[repo],
    )
    assert got == local


def test_host_payload_dir_honors_first_marketplace_definition(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"
    _make_local_payload(first, "dotfiles-plugins", "other")
    _make_local_payload(second, "dotfiles-plugins", "figma")
    got = ps.host_payload_dir(
        "figma@dotfiles-plugins",
        copilot_home=tmp_path / "home",
        repo_roots=[first, second],
    )
    assert got is None


def test_local_marketplace_claim_blocks_stale_installed_fallback(tmp_path: Path) -> None:
    first = tmp_path / "first"
    _make_local_payload(first, "dotfiles-plugins", "other")
    stale = _make_payload(tmp_path, "dotfiles-plugins", "figma")
    assert stale.is_dir()
    got = ps.host_payload_dir(
        "figma@dotfiles-plugins",
        copilot_home=tmp_path,
        repo_roots=[first],
    )
    assert got is None


def test_remote_marketplace_uses_installed_payload_fallback(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    settings = repo / ".github" / "copilot"
    settings.mkdir(parents=True)
    (settings / "settings.json").write_text(
        '{"extraKnownMarketplaces": {"copilot-extensions": {"source": '
        '{"source": "github", "repo": "owner/repo"}}}}',
        encoding="utf-8",
    )
    installed = _make_payload(tmp_path, "copilot-extensions", "agent-worktrees")
    got = ps.host_payload_dir(
        "agent-worktrees@copilot-extensions",
        copilot_home=tmp_path,
        repo_roots=[repo],
    )
    assert got == installed


def test_host_payload_dir_rejects_plugin_outside_marketplace(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    marketplace = repo / ".ai"
    outside = repo / "outside"
    (marketplace / ".claude-plugin").mkdir(parents=True)
    outside.mkdir()
    (outside / "plugin.json").write_text('{"name": "figma"}', encoding="utf-8")
    (marketplace / ".claude-plugin" / "marketplace.json").write_text(
        '{"name": "dotfiles-plugins", "plugins": '
        '[{"name": "figma", "source": "../outside"}]}',
        encoding="utf-8",
    )
    settings = repo / ".github" / "copilot"
    settings.mkdir(parents=True)
    (settings / "settings.json").write_text(
        '{"extraKnownMarketplaces": {"dotfiles-plugins": {"source": '
        '{"source": "directory", "path": "./.ai"}}}}',
        encoding="utf-8",
    )
    assert (
        ps.host_payload_dir(
            "figma@dotfiles-plugins",
            copilot_home=tmp_path / "home",
            repo_roots=[repo],
        )
        is None
    )


def test_host_payload_dir_rejects_absolute_marketplace_outside_repo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    marketplace = tmp_path / "external-marketplace"
    plugin = marketplace / "figma"
    (marketplace / ".claude-plugin").mkdir(parents=True)
    plugin.mkdir()
    (plugin / "plugin.json").write_text('{"name": "figma"}', encoding="utf-8")
    (marketplace / ".claude-plugin" / "marketplace.json").write_text(
        '{"name": "dotfiles-plugins", "plugins": '
        '[{"name": "figma", "source": "./figma"}]}',
        encoding="utf-8",
    )
    settings = repo / ".github" / "copilot"
    settings.mkdir(parents=True)
    (settings / "settings.json").write_text(
        '{"extraKnownMarketplaces": {"dotfiles-plugins": {"source": '
        '{"source": "directory", "path": "%s"}}}}'
        % str(marketplace).replace("\\", "\\\\"),
        encoding="utf-8",
    )
    assert (
        ps.host_payload_dir(
            "figma@dotfiles-plugins",
            copilot_home=tmp_path / "home",
            repo_roots=[repo],
        )
        is None
    )


def _make_promoted_main_marketplace(suite_root: Path, name: str = "agent-worktrees") -> Path:
    suite_root.mkdir(parents=True, exist_ok=True)
    (suite_root / "install-footprint").write_text("new\n", encoding="utf-8")
    market = suite_root / "main-marketplace"
    (market / ".github" / "plugin").mkdir(parents=True)
    (market / ".github" / "release-pipeline-state.json").write_text(
        '{"last_promotion": {"dev_head": "' + ("a" * 40) + '"}}',
        encoding="utf-8",
    )
    (market / ".github" / "plugin" / "marketplace.json").write_text(
        '{"name": "copilot-extensions", "plugins": '
        '[{"name": "%s", "source": "plugins/%s"}]}' % (name, name),
        encoding="utf-8",
    )
    plugin = market / "plugins" / name
    plugin.mkdir(parents=True)
    (plugin / "plugin.json").write_text('{"name": "%s"}' % name, encoding="utf-8")
    return market


def test_host_payload_dir_accepts_host_promoted_overlay_without_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    from plugin_resolve import promoted_override as po

    suite_root = tmp_path / "suite"
    market = _make_promoted_main_marketplace(suite_root, "agent-worktrees")
    monkeypatch.setattr(po, "default_override_root", lambda: suite_root)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", raising=False)

    repo = tmp_path / "repo"
    settings = repo / ".github" / "copilot"
    settings.mkdir(parents=True)
    (settings / "settings.json").write_text(
        '{"extraKnownMarketplaces": {"copilot-extensions": {"source": '
        '{"source": "github", "repo": "ThomasMichon/copilot-extensions"}}}}',
        encoding="utf-8",
    )
    (settings / "settings.local.json").write_text(
        '{"extraKnownMarketplaces": {"copilot-extensions": {"source": '
        '{"source": "directory", "path": "%s"}}}}' % market.as_posix(),
        encoding="utf-8",
    )

    caplog.set_level("WARNING", logger="agent-codespaces")
    calls = 0
    real_resolve = po.resolve_promoted_marketplace_override

    def _counting_resolve(*args: object, **kwargs: object) -> object:
        nonlocal calls
        calls += 1
        return real_resolve(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(po, "resolve_promoted_marketplace_override", _counting_resolve)
    monkeypatch.setattr("plugin_resolve.resolve_promoted_marketplace_override", _counting_resolve)
    with ps.promoted_override_batch():
        got = ps.host_payload_dir(
            "agent-worktrees@copilot-extensions",
            copilot_home=tmp_path / "home",
            repo_roots=[repo],
        )
        got_again = ps.host_payload_dir(
            "agent-worktrees@copilot-extensions",
            copilot_home=tmp_path / "home",
            repo_roots=[repo],
        )
    assert got == (market / "plugins" / "agent-worktrees").resolve()
    assert got_again == got
    assert calls == 1
    assert "Refusing local marketplace copilot-extensions" not in caplog.text


def test_host_payload_dir_still_refuses_committed_external_copilot_extensions_and_broken_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from plugin_resolve import promoted_override as po

    suite_root = tmp_path / "suite"
    market = _make_promoted_main_marketplace(suite_root, "agent-worktrees")
    monkeypatch.setattr(po, "default_override_root", lambda: suite_root)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT", raising=False)
    monkeypatch.delenv("COPILOT_EXTENSIONS_PROMOTED_FOOTPRINT_DISABLE", raising=False)

    stale = _make_payload(tmp_path / "home", "copilot-extensions", "agent-worktrees")
    assert stale.is_dir()

    # 1. Committed settings.json pointing outside repo is still refused (no fallback).
    committed_repo = tmp_path / "committed-repo"
    (committed_repo / ".github" / "copilot").mkdir(parents=True)
    (committed_repo / ".github" / "copilot" / "settings.json").write_text(
        '{"extraKnownMarketplaces": {"copilot-extensions": {"source": '
        '{"source": "directory", "path": "%s"}}}}' % market.as_posix(),
        encoding="utf-8",
    )
    assert (
        ps.host_payload_dir(
            "agent-worktrees@copilot-extensions",
            copilot_home=tmp_path / "home",
            repo_roots=[committed_repo],
        )
        is None
    )

    # 2. Broken promoted override in settings.local.json fails closed (no stale fallback).
    (market / ".local-promotion-in-progress.json").write_text("{}", encoding="utf-8")
    local_repo = tmp_path / "local-repo"
    (local_repo / ".github" / "copilot").mkdir(parents=True)
    (local_repo / ".github" / "copilot" / "settings.local.json").write_text(
        '{"extraKnownMarketplaces": {"copilot-extensions": {"source": '
        '{"source": "directory", "path": "%s"}}}}' % market.as_posix(),
        encoding="utf-8",
    )
    assert (
        ps.host_payload_dir(
            "agent-worktrees@copilot-extensions",
            copilot_home=tmp_path / "home",
            repo_roots=[local_repo],
        )
        is None
    )


def test_build_stage_command_roundtrips(tmp_path: Path) -> None:
    payload = _make_payload(tmp_path, "mkt", "p")
    dest = ps.dest_dir("p@mkt")
    cmd, payload_b64 = ps.build_stage_command(payload, dest)
    # Command shape: recreate dest, then decode+extract the tarball read from STDIN.
    assert cmd.startswith(f'rm -rf "{dest}" && mkdir -p "{dest}" && ')
    assert cmd.endswith(f'base64 -d | tar -xzf - -C "{dest}"')
    # The payload travels on stdin, NOT embedded in the command string (so a large
    # plugin never overruns the Windows ~32 KB command-line limit / WinError 206).
    assert "printf" not in cmd
    assert payload_b64.decode("ascii").isprintable()
    # Confirm the stdin payload faithfully reproduces the tree (arcname='.').
    raw = base64.b64decode(payload_b64)
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tf:
        names = set(tf.getnames())
    assert "./plugin.json" in names
    assert "./skills/demo/SKILL.md" in names


def test_build_stage_command_excludes_local_junk_and_secrets(tmp_path: Path) -> None:
    payload = _make_payload(tmp_path, "mkt", "p")
    (payload / ".env").write_text("SECRET=value", encoding="utf-8")
    (payload / ".env.example").write_text("SECRET=", encoding="utf-8")
    cache = payload / "node_modules" / "package"
    cache.mkdir(parents=True)
    (cache / "index.js").write_text("junk", encoding="utf-8")
    _cmd, payload_b64 = ps.build_stage_command(payload, ps.dest_dir("p@mkt"))
    with tarfile.open(
        fileobj=io.BytesIO(base64.b64decode(payload_b64)), mode="r:gz"
    ) as tf:
        names = set(tf.getnames())
    assert "./.env" not in names
    assert "./.env.example" in names
    assert not any("node_modules" in name for name in names)


def test_build_stage_command_large_payload_keeps_command_tiny(tmp_path: Path) -> None:
    """A large plugin must NOT bloat the command string -- the payload rides on
    stdin, so the command stays far below the Windows ~32 KB command-line limit
    (the cause of the ``[WinError 206]`` staging failures)."""
    payload = _make_payload(tmp_path, "mkt", "big")
    # ~1.5 MB of incompressible data across several files.
    import os

    for i in range(6):
        (payload / f"blob{i}.bin").write_bytes(os.urandom(256 * 1024))
    dest = ps.dest_dir("big@mkt")
    cmd, payload_b64 = ps.build_stage_command(payload, dest)
    # The command carries none of the payload -- only the fixed extract pipeline.
    assert len(cmd) < 1024
    # The payload (on stdin) is large; that's fine because it never hits argv.
    assert len(payload_b64) > 200_000
