from __future__ import annotations

import importlib
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from agent_mcp import _FALLBACK_VERSION
from agent_mcp.config import (
    BRIDGES_DIR,
    ConfigError,
    load_config,
    parse_config,
    resolve_config_path,
)


# Imported by name like the repository's strictly typed TOML readers: the checker
# targets Python 3.10, where `tomllib` is not part of the standard library.
tomllib = importlib.import_module("tomllib")


def _http_doc(**over: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "server": {"type": "http", "url": "https://mcp.example/org"},
        "auth": {"kind": "entra", "resource": "res-id"},
        "timeout": 15,
        "retries": 2,
    }
    doc.update(over)
    return doc


def test_source_fallback_version_matches_pyproject() -> None:
    pyproject = Path(__file__).resolve().parents[1] / "pyproject.toml"
    project = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]
    assert _FALLBACK_VERSION == project["version"]


def test_parse_http_entra_ok() -> None:
    cfg = parse_config(_http_doc(), name="ado")
    assert cfg.server.type == "http"
    assert cfg.server.url == "https://mcp.example/org"
    assert cfg.auth.normalized_kind == "entra"
    assert cfg.auth.resolve_inject("http") == "header"
    assert cfg.timeout == 15
    assert cfg.retries == 2
    assert cfg.name == "ado"


def test_stdio_command_string_and_args_merge() -> None:
    doc = {
        "server": {"type": "stdio", "command": "npx", "args": ["-y", "@scope/mcp"]},
        "auth": {"kind": "env", "source_env": "TOK", "target_env": "API_KEY"},
    }
    cfg = parse_config(doc)
    assert cfg.server.command == ["npx", "-y", "@scope/mcp"]
    assert cfg.auth.resolve_inject("stdio") == "env"


def test_missing_server_rejected() -> None:
    with pytest.raises(ConfigError):
        parse_config({"auth": {"kind": "none"}})


def test_http_requires_url() -> None:
    with pytest.raises(ConfigError) as exc:
        parse_config({"server": {"type": "http"}})
    assert "server.url" in str(exc.value)


def test_stdio_requires_command() -> None:
    with pytest.raises(ConfigError) as exc:
        parse_config({"server": {"type": "stdio"}})
    assert "server.command" in str(exc.value)


def test_stdio_npm_declaration() -> None:
    cfg = parse_config({
        "server": {"type": "stdio", "npm": "gitea-mcp"},
        "auth": {"kind": "none"},
    })
    assert cfg.server.npm == "gitea-mcp"
    assert cfg.server.command == []
    assert cfg.server.npm_args == []
    assert cfg.server.launch_desc == "npm:gitea-mcp"


def test_stdio_npm_with_args() -> None:
    cfg = parse_config({
        "server": {"type": "stdio", "npm": "some-mcp", "args": ["--port", "0"]},
    })
    assert cfg.server.npm == "some-mcp"
    assert cfg.server.npm_args == ["--port", "0"]
    assert cfg.server.command == []


def test_stdio_command_wins_over_npm() -> None:
    # An explicit command takes precedence; args fold into it and npm is ignored.
    cfg = parse_config({
        "server": {"type": "stdio", "command": "npx",
                   "args": ["-y", "x"], "npm": "ignored"},
    })
    assert cfg.server.command == ["npx", "-y", "x"]
    assert cfg.server.npm is None


def test_stdio_accepts_npm_without_command() -> None:
    # Validation is satisfied by npm alone (no ConfigError).
    cfg = parse_config({"server": {"type": "stdio", "npm": "gitea-mcp"}})
    assert cfg.server.npm == "gitea-mcp"


def test_entra_requires_resource_or_scope() -> None:
    with pytest.raises(ConfigError):
        parse_config({"server": {"type": "http", "url": "u"}, "auth": {"kind": "entra"}})


def test_allow_and_deny_mutually_exclusive() -> None:
    with pytest.raises(ConfigError):
        parse_config(_http_doc(tools={"allow": ["a*"], "deny": ["b*"]}))


def test_unknown_auth_kind_rejected() -> None:
    with pytest.raises(ConfigError):
        parse_config(_http_doc(auth={"kind": "magic"}))


def test_command_parses_request_and_args() -> None:
    doc = {
        "server": {"type": "stdio", "command": "npx"},
        "auth": {
            "kind": "command",
            "command": "git-credential-vault",
            "args": ["get"],
            "request": {"protocol": "https", "host": "h"},
            "parse": "keyvalue",
            "field": "password",
            "target_env": "API_KEY",
        },
    }
    cfg = parse_config(doc)
    assert cfg.auth.command == ["git-credential-vault", "get"]
    assert cfg.auth.request == {"protocol": "https", "host": "h"}
    assert cfg.auth.parse == "keyvalue"
    assert cfg.auth.field_name == "password"


def test_command_requires_command() -> None:
    with pytest.raises(ConfigError) as exc:
        parse_config({"server": {"type": "stdio", "command": "npx"},
                      "auth": {"kind": "command"}})
    assert "command" in str(exc.value)


def test_command_invalid_parse_rejected() -> None:
    with pytest.raises(ConfigError) as exc:
        parse_config({"server": {"type": "stdio", "command": "npx"},
                      "auth": {"kind": "command", "command": "vault", "parse": "xml"}})
    assert "auth.parse" in str(exc.value)


def test_auth_list_parses_to_extra_auths() -> None:
    doc = {
        "server": {"type": "stdio", "command": "npx"},
        "auth": [
            {"kind": "command", "command": ["vault", "get", "A", "password"],
             "parse": "raw", "target_env": "PW"},
            {"kind": "command", "command": ["vault", "get", "B", "password"],
             "parse": "raw", "target_env": "KEY"},
        ],
    }
    cfg = parse_config(doc)
    assert len(cfg.auths) == 2
    assert cfg.auth.target_env == "PW"
    assert [a.target_env for a in cfg.auths] == ["PW", "KEY"]


def test_auth_list_requires_target_env() -> None:
    doc = {
        "server": {"type": "stdio", "command": "npx"},
        "auth": [
            {"kind": "command", "command": ["vault", "get", "A", "password"],
             "parse": "raw", "target_env": "PW"},
            {"kind": "command", "command": ["vault", "get", "B", "password"],
             "parse": "raw"},  # missing target_env
        ],
    }
    with pytest.raises(ConfigError) as exc:
        parse_config(doc)
    assert "target_env" in str(exc.value)


def test_auth_list_rejects_duplicate_target_env() -> None:
    doc = {
        "server": {"type": "stdio", "command": "npx"},
        "auth": [
            {"kind": "command", "command": ["vault", "get", "A", "password"],
             "parse": "raw", "target_env": "SAME"},
            {"kind": "command", "command": ["vault", "get", "B", "password"],
             "parse": "raw", "target_env": "SAME"},
        ],
    }
    with pytest.raises(ConfigError) as exc:
        parse_config(doc)
    assert "duplicate target_env" in str(exc.value)


def test_empty_auth_list_is_none() -> None:
    cfg = parse_config({"server": {"type": "stdio", "command": "npx"}, "auth": []})
    assert len(cfg.auths) == 1
    assert cfg.auth.kind == "none"


def test_inject_mismatch_rejected_on_http() -> None:
    with pytest.raises(ConfigError) as exc:
        parse_config({"server": {"type": "http", "url": "u"},
                      "auth": {"kind": "env", "value": "x", "inject": "env"}})
    assert "not supported" in str(exc.value)


def test_multi_auth_rejected_on_http() -> None:
    with pytest.raises(ConfigError) as exc:
        parse_config({
            "server": {"type": "http", "url": "u"},
            "auth": [
                {"kind": "command", "command": "a", "parse": "raw", "target_env": "X"},
                {"kind": "command", "command": "b", "parse": "raw", "target_env": "Y"},
            ],
        })
    assert "stdio" in str(exc.value)


def test_resolve_explicit_path(tmp_path: Path) -> None:
    p = tmp_path / "x.yaml"
    p.write_text("server: {type: http, url: u}\n", encoding="utf-8")
    assert resolve_config_path(str(p)) == p


CANONICAL_BRIDGE = Path(".copilot-extensions") / "agent-mcp" / "agents" / "svc.mcp.yaml"
LEGACY_BRIDGE = Path(".github") / "agents" / "svc.mcp.yaml"


def _write_bridge(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_http_doc()), encoding="utf-8")
    return path


@pytest.fixture
def notices(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_mcp.repository_bridges._REPORTED_NOTICES", set())


@pytest.mark.parametrize("named", [CANONICAL_BRIDGE, LEGACY_BRIDGE])
def test_repository_bridge_prefers_canonical_location(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], notices: None, named: Path,
) -> None:
    canonical = _write_bridge(tmp_path / CANONICAL_BRIDGE)
    _write_bridge(tmp_path / LEGACY_BRIDGE)

    assert resolve_config_path(named.as_posix(), repository_root=tmp_path) == canonical
    expected = (
        "[agent-mcp] deprecated --config .github/agents/svc.mcp.yaml; "
        "using .copilot-extensions/agent-mcp/agents/svc.mcp.yaml\n"
        if named == LEGACY_BRIDGE else ""
    )
    assert capsys.readouterr() == ("", expected)


@pytest.mark.parametrize("named", [CANONICAL_BRIDGE, LEGACY_BRIDGE])
def test_repository_bridge_falls_back_to_legacy_location_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], notices: None, named: Path,
) -> None:
    legacy = _write_bridge(tmp_path / LEGACY_BRIDGE)

    assert resolve_config_path(named.as_posix(), repository_root=tmp_path) == legacy
    assert resolve_config_path(str(tmp_path / named)) == legacy
    assert capsys.readouterr() == ("", (
        "[agent-mcp] deprecated .github/agents/svc.mcp.yaml; "
        "move it to .copilot-extensions/agent-mcp/agents/svc.mcp.yaml\n"
    ))
    assert load_config(str(tmp_path / named)).server.url == "https://mcp.example/org"


def test_missing_repository_bridge_keeps_named_path(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], notices: None,
) -> None:
    named = tmp_path / CANONICAL_BRIDGE
    assert resolve_config_path(str(named)) == named
    assert capsys.readouterr() == ("", "")


def test_resolve_named_missing() -> None:
    with pytest.raises(ConfigError):
        resolve_config_path("definitely-not-a-real-bridge-xyz")


def test_load_named_from_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_mcp.config.BRIDGES_DIR", tmp_path)
    (tmp_path / "ado.json").write_text(json.dumps(_http_doc()), encoding="utf-8")
    cfg = load_config("ado")
    assert cfg.name == "ado"
    assert cfg.server.url == "https://mcp.example/org"


def test_bridges_dir_default_location() -> None:
    assert BRIDGES_DIR.name == "bridges"


# --- plugin-shipped bridge resolution (installed-plugins/*/*/agents) ----------
# A plugin may ship its bridge config in-tree; a bare bridge name resolves against
# ``<root>/*/*/{agents,mcp}/<name>.{yaml,yml,json}`` (with the ``.mcp`` infix), so
# no user-space copy under ~/.agent-mcp/bridges is needed.


def _make_plugin_bridge(
    root: Path, marketplace: str, plugin: str, filename: str,
    doc: dict[str, Any] | None = None,
) -> Path:
    d = root / marketplace / plugin / "agents"
    d.mkdir(parents=True, exist_ok=True)
    p = d / filename
    p.write_text(json.dumps(doc or _http_doc()), encoding="utf-8")
    return p


def test_resolve_plugin_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_MCP_PLUGIN_ROOTS", str(tmp_path))
    p = _make_plugin_bridge(tmp_path, "example-marketplace", "ado-data", "ado.mcp.yaml")
    # File uses the ``.mcp`` infix; the bridge name is the bare ``ado``.
    assert resolve_config_path("ado") == p
    cfg = load_config("ado")
    assert cfg.server.url == "https://mcp.example/org"


def test_resolve_plugin_bridge_no_infix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_MCP_PLUGIN_ROOTS", str(tmp_path))
    p = _make_plugin_bridge(tmp_path, "mkt", "plug", "vei.yaml")
    assert resolve_config_path("vei") == p


def test_selected_marketplace_root_scopes_duplicate_plugin_bridges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    market_a = tmp_path / "market-a"
    market_b = tmp_path / "market-b"
    expected = _make_plugin_bridge(market_a, ".", "plug-a", "demo.mcp.yaml")
    _make_plugin_bridge(market_b, ".", "plug-b", "demo.mcp.yaml")
    monkeypatch.setenv("AGENT_MCP_MARKETPLACE_ROOT", str(market_a))
    monkeypatch.setenv("AGENT_MCP_PLUGIN_ROOTS", str(tmp_path))
    assert resolve_config_path("demo") == expected


def test_selected_marketplace_root_trims_surrounding_whitespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    market = tmp_path / "market-a"
    expected = _make_plugin_bridge(market, ".", "plug-a", "demo.mcp.yaml")
    monkeypatch.setenv("AGENT_MCP_MARKETPLACE_ROOT", f"  {market}  ")
    monkeypatch.delenv("AGENT_MCP_PLUGIN_ROOTS", raising=False)
    assert resolve_config_path("demo") == expected


def test_selected_marketplace_root_does_not_fall_back_to_global_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    market_a = tmp_path / "market-a"
    market_b = tmp_path / "market-b"
    _make_plugin_bridge(market_b, ".", "plug-b", "demo.mcp.yaml")
    monkeypatch.setenv("AGENT_MCP_MARKETPLACE_ROOT", str(market_a))
    monkeypatch.setenv("AGENT_MCP_PLUGIN_ROOTS", str(tmp_path))
    with pytest.raises(ConfigError, match="no bridge named 'demo'"):
        resolve_config_path("demo")


def test_user_bridge_wins_over_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # User-space bridges/ takes precedence over a plugin-shipped one.
    bridges = tmp_path / "bridges"
    bridges.mkdir()
    (bridges / "ado.json").write_text(json.dumps(_http_doc()), encoding="utf-8")
    monkeypatch.setattr("agent_mcp.config.BRIDGES_DIR", bridges)
    plugins = tmp_path / "plugins"
    monkeypatch.setenv("AGENT_MCP_PLUGIN_ROOTS", str(plugins))
    _make_plugin_bridge(plugins, "mkt", "plug", "ado.mcp.yaml")
    assert resolve_config_path("ado") == bridges / "ado.json"


def test_ambiguous_plugin_bridge_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_MCP_PLUGIN_ROOTS", str(tmp_path))
    _make_plugin_bridge(tmp_path, "mkt-a", "plug-a", "dup.mcp.yaml")
    _make_plugin_bridge(tmp_path, "mkt-b", "plug-b", "dup.mcp.yaml")
    with pytest.raises(ConfigError) as exc:
        resolve_config_path("dup")
    assert "ambiguous" in str(exc.value).lower()


def test_live_directory_marketplace_wins_over_stale_installed_copy(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = tmp_path / "workspace"
    live = workspace / ".ai"
    current = _make_plugin_bridge(
        live.parent, ".ai", "ado-data", "ado-review.mcp.yaml"
    )
    settings = workspace / ".github" / "copilot" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({
        "extraKnownMarketplaces": {
            "local": {"source": {"source": "directory", "path": "./.ai"}}
        }
    }), encoding="utf-8")

    copilot_home = tmp_path / "copilot-home"
    stale = copilot_home / "installed-plugins"
    _make_plugin_bridge(
        stale, "local", "ado-data", "ado-review.mcp.yaml",
        {"server": {"type": "http", "url": "https://stale.example"}},
    )
    monkeypatch.delenv("AGENT_MCP_PLUGIN_ROOTS", raising=False)
    monkeypatch.setenv("COPILOT_HOME", str(copilot_home))
    nested = workspace / "src" / "package"
    nested.mkdir(parents=True)
    monkeypatch.chdir(nested)

    assert resolve_config_path("ado-review") == current


def test_ambiguous_live_directory_marketplaces_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "workspace"
    for marketplace in (".ai-a", ".ai-b"):
        _make_plugin_bridge(
            workspace, marketplace, "ado-data", "dup.mcp.yaml"
        )
    settings = workspace / ".github" / "copilot" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({
        "extraKnownMarketplaces": {
            "a": {"source": {"source": "directory", "path": "./.ai-a"}},
            "b": {"source": {"source": "directory", "path": "./.ai-b"}},
        }
    }), encoding="utf-8")
    monkeypatch.delenv("AGENT_MCP_PLUGIN_ROOTS", raising=False)
    monkeypatch.chdir(workspace)

    with pytest.raises(ConfigError) as exc:
        resolve_config_path("dup")
    assert "ambiguous" in str(exc.value).lower()


def test_discover_plugin_bridges(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_mcp.config import discover_plugin_bridges
    monkeypatch.setenv("AGENT_MCP_PLUGIN_ROOTS", str(tmp_path))
    _make_plugin_bridge(tmp_path, "example-marketplace", "ado-data", "ado.mcp.yaml")
    _make_plugin_bridge(tmp_path, "example-marketplace", "incident-management", "icm.mcp.yaml")
    found = discover_plugin_bridges()
    assert set(found) == {"ado", "icm"}


# --- machine-local config overlays (~/.agent-mcp/overrides/<id>.yaml) ---------
# By-convention, env-free per-host override: a deep-merge onto the committed
# config at load time. Keyed by an explicit top-level ``id`` or the file stem
# with a trailing ``.mcp`` stripped. Mappings merge; scalars/lists replace.


def _write(path: Path, mapping: dict[str, Any]) -> None:
    import json as _json
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_json.dumps(mapping), encoding="utf-8")


def test_overlay_replaces_url(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_mcp.config.OVERRIDES_DIR", tmp_path / "overrides")
    cfg_path = tmp_path / "vei.mcp.yaml"
    _write(cfg_path, {"server": {"type": "http", "url": "https://gateway/vei/mcp/"}})
    _write(tmp_path / "overrides" / "vei.json",
           {"server": {"url": "http://localhost:8420/mcp/"}})
    cfg = load_config(str(cfg_path))
    # url overridden, sibling server.type preserved by the recursive merge
    assert cfg.server.url == "http://localhost:8420/mcp/"
    assert cfg.server.type == "http"


def test_overlay_absent_is_noop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_mcp.config.OVERRIDES_DIR", tmp_path / "overrides")
    cfg_path = tmp_path / "vei.mcp.yaml"
    _write(cfg_path, {"server": {"type": "http", "url": "https://gateway/vei/mcp/"}})
    cfg = load_config(str(cfg_path))
    assert cfg.server.url == "https://gateway/vei/mcp/"


def test_overlay_keyed_by_explicit_id(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_mcp.config.OVERRIDES_DIR", tmp_path / "overrides")
    cfg_path = tmp_path / "anything.yaml"
    _write(cfg_path, {"id": "vei", "server": {"type": "http", "url": "https://g/mcp/"}})
    _write(tmp_path / "overrides" / "vei.json", {"server": {"url": "http://local/mcp/"}})
    cfg = load_config(str(cfg_path))
    assert cfg.server.url == "http://local/mcp/"


def test_overlay_stem_strips_dot_mcp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # ``vei.mcp.yaml`` keys on ``vei`` (the ``.mcp`` infix is stripped).
    monkeypatch.setattr("agent_mcp.config.OVERRIDES_DIR", tmp_path / "overrides")
    cfg_path = tmp_path / "vei.mcp.yaml"
    _write(cfg_path, {"server": {"type": "http", "url": "https://g/mcp/"}})
    _write(tmp_path / "overrides" / "vei.yaml", {"server": {"url": "http://local/mcp/"}})
    cfg = load_config(str(cfg_path))
    assert cfg.server.url == "http://local/mcp/"


def test_overlay_overrides_auth_field(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_mcp.config.OVERRIDES_DIR", tmp_path / "overrides")
    cfg_path = tmp_path / "svc.mcp.yaml"
    _write(cfg_path, {
        "server": {"type": "http", "url": "https://gateway/mcp/"},
        "auth": {"kind": "command",
                 "command": ["vault", "get", "Gateway Token", "password"],
                 "parse": "raw", "header": "Authorization"},
    })
    # On-box: no auth needed against the local endpoint.
    _write(tmp_path / "overrides" / "svc.json",
           {"server": {"url": "http://localhost:8420/mcp/"}, "auth": {"kind": "none"}})
    cfg = load_config(str(cfg_path))
    assert cfg.server.url == "http://localhost:8420/mcp/"
    assert cfg.auth.normalized_kind == "none"


def test_overlay_replaces_list_wholesale(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("agent_mcp.config.OVERRIDES_DIR", tmp_path / "overrides")
    cfg_path = tmp_path / "svc.mcp.yaml"
    _write(cfg_path, {
        "server": {"type": "http", "url": "https://g/mcp/"},
        "tools": {"allow": ["vei_*", "gitea_*"]},
    })
    _write(tmp_path / "overrides" / "svc.json", {"tools": {"allow": ["vei_*"]}})
    cfg = load_config(str(cfg_path))
    assert cfg.tools.allow == ["vei_*"]  # replaced, not concatenated


def test_deep_merge_semantics() -> None:
    from agent_mcp.config_routing import _deep_merge
    base = {"a": {"b": 1, "c": 2}, "list": [1, 2], "scalar": "x"}
    overlay = {"a": {"c": 3, "d": 4}, "list": [9], "scalar": "y"}
    assert _deep_merge(base, overlay) == {
        "a": {"b": 1, "c": 3, "d": 4},  # nested map merged
        "list": [9],                    # list replaced
        "scalar": "y",                  # scalar replaced
    }


# --- ${config_dir} command expansion ---------------------------------------

def _write_cfg_file(path: Path, doc: dict[str, Any]) -> Path:
    import yaml

    path.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return path


def test_config_dir_expands_in_auth_command(tmp_path: Path) -> None:
    doc = {
        "server": {"type": "http", "url": "https://mcp.example/o"},
        "auth": {"kind": "command",
                 "command": ["python", "${config_dir}/mint.py", "--r", "R"],
                 "parse": "raw"},
    }
    cfg = load_config(str(_write_cfg_file(tmp_path / "spark.mcp.yaml", doc)))
    assert cfg.auth.command == ["python", f"{tmp_path}/mint.py", "--r", "R"]


def test_config_dir_expands_in_server_command(tmp_path: Path) -> None:
    doc = {
        "server": {"type": "stdio",
                   "command": ["python", "${config_dir}/server.py"]},
        "auth": {"kind": "none"},
    }
    cfg = load_config(str(_write_cfg_file(tmp_path / "b.mcp.yaml", doc)))
    assert cfg.server.command == ["python", f"{tmp_path}/server.py"]


def test_config_dir_left_intact_without_source_path() -> None:
    # parse_config on a bare dict has no directory -> token is preserved verbatim.
    doc = {
        "server": {"type": "http", "url": "https://mcp.example/o"},
        "auth": {"kind": "command", "command": ["python", "${config_dir}/m.py"]},
    }
    cfg = parse_config(doc)
    assert cfg.auth.command == ["python", "${config_dir}/m.py"]


# --- ${python} interpreter expansion ---------------------------------------

def test_python_token_expands_to_resolved_interpreter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_mcp.config as cfgmod

    monkeypatch.setattr(cfgmod, "_resolve_python", lambda: "/opt/py/python3")
    doc = {
        "server": {"type": "http", "url": "https://mcp.example/o"},
        "auth": {"kind": "command",
                 "command": ["${python}", "${config_dir}/mint.py"],
                 "parse": "raw"},
    }
    cfg = load_config(str(_write_cfg_file(tmp_path / "b.mcp.yaml", doc)))
    assert cfg.auth.command == ["/opt/py/python3", f"{tmp_path}/mint.py"]


def test_python_token_expands_without_source_path(monkeypatch: pytest.MonkeyPatch) -> None:
    # ${python} is path-independent, so it resolves even for a bare-dict parse
    # (where ${config_dir} is intentionally left intact).
    import agent_mcp.config as cfgmod

    monkeypatch.setattr(cfgmod, "_resolve_python", lambda: "/opt/py/python3")
    doc = {
        "server": {"type": "stdio",
                   "command": ["${python}", "${config_dir}/server.py"]},
        "auth": {"kind": "none"},
    }
    cfg = parse_config(doc)
    assert cfg.server.command == ["/opt/py/python3", "${config_dir}/server.py"]


def test_python_token_ignores_hostile_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    hostile = tmp_path / "hostile"
    hostile.mkdir()
    fake_python = hostile / ("python.exe" if os.name == "nt" else "python3")
    fake_python.write_text("not the runtime")
    fake_python.chmod(0o755)
    runtime_python = tmp_path / ("runtime.exe" if os.name == "nt" else "runtime-python")
    runtime_python.write_text("runtime")
    runtime_python.chmod(0o755)
    monkeypatch.setenv("PATH", str(hostile))
    monkeypatch.setattr(sys, "executable", str(runtime_python))

    cfg = parse_config(
        {
            "server": {"type": "stdio", "command": ["${python}", "server.py"]},
            "auth": {"kind": "none"},
        }
    )

    assert cfg.server.command == [str(runtime_python.absolute()), "server.py"]


def test_resolve_python_uses_runtime_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_mcp.config as cfgmod

    executable = tmp_path / "runtime-python"
    executable.write_text("runtime")
    monkeypatch.setattr(sys, "executable", str(executable))

    assert cfgmod._resolve_python() == str(executable.absolute())


def test_resolve_python_rejects_empty_runtime_executable(monkeypatch: pytest.MonkeyPatch) -> None:
    import agent_mcp.config as cfgmod

    monkeypatch.setattr(sys, "executable", "")

    with pytest.raises(ConfigError, match="interpreter is unavailable"):
        cfgmod._resolve_python()


def test_resolve_python_rejects_missing_runtime_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_mcp.config as cfgmod

    missing = tmp_path / "missing-python"
    monkeypatch.setattr(sys, "executable", str(missing))

    with pytest.raises(ConfigError, match="interpreter is not a file"):
        cfgmod._resolve_python()


@pytest.mark.skipif(os.name == "nt", reason="symlink creation is privilege-gated on Windows")
def test_resolve_python_preserves_virtualenv_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agent_mcp.config as cfgmod

    base = tmp_path / "base-python"
    base.write_text("base")
    venv_python = tmp_path / "venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.symlink_to(base)
    monkeypatch.setattr(sys, "executable", str(venv_python))

    assert cfgmod._resolve_python() == str(venv_python.absolute())


# --- unrendered template placeholder detection ------------------------------

def test_unrendered_auth_command_placeholders_rejected() -> None:
    doc = {
        "server": {"type": "http", "url": "https://mcp.example/o"},
        "auth": {
            "kind": "command",
            "command": [
                "<prepared-runtime>",
                "<prepared-helper-cli>",
                "token",
                "https://mcp.example",
                "--profile-dir",
                "<dedicated-profile>",
                "--repeat",
                "<prepared-runtime>",
            ],
            "parse": "raw",
        },
    }
    with pytest.raises(ConfigError) as exc:
        parse_config(doc)
    msg = str(exc.value)
    assert "auth.command contains unrendered template placeholder(s)" in msg
    assert "<prepared-runtime>, <prepared-helper-cli>, <dedicated-profile>" in msg
    assert "setup/install" in msg


@pytest.mark.parametrize(
    ("doc", "expected_field", "expected_token"),
    [
        (
            {
                "server": {"type": "http", "url": "https://mcp.example/o"},
                "auth": {
                    "kind": "command",
                    "command": ["/usr/bin/node", "--user-data-dir=<dedicated-profile>"],
                    "parse": "raw",
                },
            },
            "auth.command",
            "<dedicated-profile>",
        ),
        (
            {
                "server": {"type": "http", "url": "https://mcp.example/o"},
                "auth": {
                    "kind": "command",
                    "command": ["/usr/bin/node", "/opt/cli.js"],
                    "repair": ["<prepared-setup>", "--repair"],
                    "parse": "raw",
                },
            },
            "auth.repair",
            "<prepared-setup>",
        ),
        (
            {
                "server": {"type": "stdio", "command": ["<prepared-python>", "server.py"]},
                "auth": {"kind": "none"},
            },
            "server.command",
            "<prepared-python>",
        ),
        (
            {
                "server": {"type": "stdio", "npm": "@example/server", "args": ["--config=<prepared-cfg>"]},
                "auth": {"kind": "none"},
            },
            "server.args",
            "<prepared-cfg>",
        ),
        (
            {
                "server": {
                    "type": "http",
                    "url": "https://mcp.example/${tok}",
                    "url_secrets": {
                        "tok": {
                            "kind": "command",
                            "command": ["<prepared-helper>", "get"],
                            "parse": "raw",
                        },
                    },
                },
                "auth": {"kind": "none"},
            },
            "server.url_secrets['tok'].command",
            "<prepared-helper>",
        ),
    ],
)
def test_unrendered_command_placeholders_rejected_across_fields(
    doc: dict[str, Any], expected_field: str, expected_token: str,
) -> None:
    with pytest.raises(ConfigError) as exc:
        parse_config(doc)
    msg = str(exc.value)
    assert f"{expected_field} contains unrendered template placeholder(s): {expected_token}" in msg


def test_angle_brackets_inside_non_placeholder_arguments_allowed() -> None:
    doc = {
        "server": {
            "type": "stdio",
            "command": [sys.executable, "-c", "import sys; sys.stdout.write('<unset>')"],
        },
        "auth": {
            "kind": "command",
            "command": [sys.executable, "-c", "print('<token-value>')"],
            "parse": "raw",
        },
    }
    cfg = parse_config(doc)
    assert cfg.server.command[0] == sys.executable
    assert cfg.auth.command[0] == sys.executable


async def test_diagnose_fails_at_config_stage_for_unrendered_template_placeholders(
    tmp_path: Path,
) -> None:
    from agent_mcp.diagnose import diagnose

    path = _write_cfg_file(
        tmp_path / "template.mcp.yaml",
        {
            "server": {"type": "http", "url": "https://mcp.example/iq"},
            "auth": {
                "kind": "command",
                "command": ["<prepared-runtime>", "<prepared-cli>", "token"],
                "parse": "raw",
            },
        },
    )
    report = await diagnose(str(path), printer=lambda _line: None)

    assert not report.ok
    assert [s.name for s in report.stages] == ["config"]
    failed = report.failed_stage
    assert failed is not None
    assert "unrendered template placeholder" in failed.detail
    assert "<prepared-runtime>" in failed.detail
