"""Tests for declarative namespace-provider discovery (providers.d registry)."""

from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest
from dropin_registry import EntryDecision, Finding, ScanAuthority
from plugin_activation import ActivationReport, ActivePlugin, ActivePluginRoot

from agent_bridge.agent_registry import (
    AgentResolver,
    CliNamespaceResolver,
    RestrictedCliNamespaceResolver,
)
from agent_bridge.provider_sources import (
    ManifestError,
    discover_provider_manifests,
    parse_manifest,
    providers_dir,
    scan_provider_registry,
)


# -- providers_dir resolution --------------------------------------------------


def test_providers_dir_honors_explicit_override(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_BRIDGE_PROVIDERS_DIR", str(tmp_path / "pd"))
    assert providers_dir() == tmp_path / "pd"


def test_providers_dir_under_config_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENT_BRIDGE_PROVIDERS_DIR", raising=False)
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path / "cfg"))
    assert providers_dir() == tmp_path / "cfg" / "providers.d"


# -- parse_manifest ------------------------------------------------------------


def test_parse_manifest_valid():
    m = parse_manifest(
        {
            "namespace": "codespace:",
            "command": ["/abs/agent-codespaces"],
            "restricted": True,
            "description": "GitHub Codespaces",
        },
        source_path="/x.json",
    )
    assert m.namespace == "codespace"  # trailing ':' stripped
    assert m.command == ("/abs/agent-codespaces",)
    assert m.restricted is True
    assert m.description == "GitHub Codespaces"


def test_parse_manifest_v1_requires_attribution(tmp_path):
    m = parse_manifest(
        {
            "schema_version": 1,
            "plugin": "agent-codespaces@copilot-extensions",
            "plugin_root": str(tmp_path),
            "namespace": "codespace",
            "command": [sys.executable],
        }
    )
    assert m.schema_version == 1
    assert m.plugin == "agent-codespaces@copilot-extensions"
    with pytest.raises(ManifestError, match="plugin"):
        parse_manifest(
            {
                "schema_version": 1,
                "plugin_root": str(tmp_path),
                "namespace": "codespace",
                "command": [sys.executable],
            }
        )


@pytest.mark.parametrize(
    "data",
    [
        [],  # not an object
        {"command": ["x"]},  # missing namespace
        {"namespace": "", "command": ["x"]},  # empty namespace
        {"namespace": "cs"},  # missing command
        {"namespace": "cs", "command": []},  # empty command
        {"namespace": "cs", "command": "x"},  # command not a list
        {"namespace": "cs", "command": [""]},  # empty element
        {"namespace": "cs", "command": [1]},  # non-string element
        {"namespace": "cs", "command": ["x"], "description": 5},  # bad desc
        {"namespace": "cs", "command": ["x"], "restricted": "false"},  # str, not bool
        {"namespace": "cs", "command": ["x"], "restricted": 1},  # int, not bool
    ],
)
def test_parse_manifest_rejects_bad(data):
    with pytest.raises(ManifestError):
        parse_manifest(data, source_path="/x.json")


# -- discover_provider_manifests -----------------------------------------------


def _write(dir_, name, obj):
    dir_.mkdir(parents=True, exist_ok=True)
    (dir_ / name).write_text(json.dumps(obj), encoding="utf-8")


def _activation(
    root,
    *,
    source="agent-codespaces@copilot-extensions",
    authority=ScanAuthority.COMPLETE,
    decision=None,
):
    if decision is None and authority is not ScanAuthority.INDETERMINATE:
        name, marketplace = source.split("@", 1)
        decision = EntryDecision.active(
            ActivePlugin(
                source=source,
                name=name,
                marketplace=marketplace,
                root=root.resolve(),
                scopes=("global",),
            )
        )
    decisions = {source: decision} if decision is not None else {}
    return ActivationReport(authority=authority, decisions=decisions)


def _write_v1_provider(directory, plugin_root, *, name="provider.json"):
    source = "agent-codespaces@copilot-extensions"
    _write(
        directory,
        name,
        {
            "schema_version": 1,
            "plugin": source,
            "plugin_root": str(plugin_root),
            "namespace": "codespace",
            "command": [sys.executable],
        },
    )
    return source


def test_discover_missing_dir_returns_empty(tmp_path):
    assert discover_provider_manifests(tmp_path / "nope") == {}


def test_discover_reads_valid_and_skips_bad(tmp_path):
    _write(
        tmp_path,
        "codespaces.json",
        {"namespace": "codespace", "command": [sys.executable]},
    )
    _write(
        tmp_path,
        "containers.json",
        {"namespace": "container", "command": [sys.executable]},
    )
    (tmp_path / "broken.json").write_text("{ not json", encoding="utf-8")
    _write(tmp_path, "invalid.json", {"namespace": "x"})  # missing command

    found = discover_provider_manifests(tmp_path)

    assert set(found) == {"codespace", "container"}
    assert found["codespace"].command == (sys.executable,)
    report = scan_provider_registry(tmp_path)
    assert {finding.reason for finding in report.findings} >= {
        "invalid-entry",
        "legacy-unattributed",
    }


def test_discover_dedups_namespace_keeps_first(tmp_path):
    # "a.json" sorts before "b.json"; both claim "codespace".
    _write(tmp_path, "a.json", {"namespace": "codespace", "command": [sys.executable, "a"]})
    _write(tmp_path, "b.json", {"namespace": "codespace", "command": [sys.executable, "b"]})
    found = discover_provider_manifests(tmp_path)
    assert found["codespace"].command == (sys.executable, "a")
    report = scan_provider_registry(tmp_path)
    assert any(finding.reason == "duplicate" for finding in report.findings)


def test_discover_missing_command_is_inactive(tmp_path):
    missing = tmp_path / "gone"
    _write(
        tmp_path,
        "stale.json",
        {"namespace": "stale", "command": [str(missing)]},
    )
    report = scan_provider_registry(tmp_path)
    assert report.manifests == {}
    assert report.findings[0].reason == "missing-target"


def test_discover_rejects_foreign_installation_registry(monkeypatch, tmp_path):
    current = tmp_path / "cell-a"
    foreign = tmp_path / "cell-b"
    registry = foreign / "providers.d"
    current.mkdir()
    registry.mkdir(parents=True)
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(current))

    _write(
        registry,
        "codespaces.json",
        {"namespace": "codespace", "command": [sys.executable]},
    )

    report = scan_provider_registry(registry)

    assert report.manifests == {}
    assert report.findings[0].reason == "bridge-install-mismatch"


def test_v1_provider_requires_current_exact_plugin_root(tmp_path):
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    _write_v1_provider(tmp_path / "providers", plugin_root)

    active = scan_provider_registry(
        tmp_path / "providers",
        activation_report=_activation(plugin_root),
    )
    assert set(active.manifests) == {"codespace"}

    other_root = tmp_path / "other"
    other_root.mkdir()
    mismatch = scan_provider_registry(
        tmp_path / "providers",
        activation_report=_activation(other_root),
    )
    assert mismatch.manifests == {}
    assert mismatch.findings[0].reason == "identity-mismatch"


def test_v1_provider_accepts_any_authoritative_live_root(tmp_path):
    installed = tmp_path / "installed"
    local = tmp_path / "local"
    installed.mkdir()
    local.mkdir()
    providers = tmp_path / "providers"
    _write_v1_provider(providers, installed)
    source = "agent-codespaces@copilot-extensions"
    active = ActivePlugin(
        source=source,
        name="agent-codespaces",
        marketplace="copilot-extensions",
        root=local.resolve(),
        scopes=("global", "project:demo"),
        roots=(
            ActivePluginRoot(local.resolve(), ("project:demo",), "directory"),
            ActivePluginRoot(installed.resolve(), ("global",), "installed"),
        ),
    )

    report = scan_provider_registry(
        providers,
        activation_report=ActivationReport(
            ScanAuthority.COMPLETE,
            {source: EntryDecision.active(active)},
        ),
    )

    assert set(report.manifests) == {"codespace"}


def test_disabled_v1_provider_withdraws_prior_entry(tmp_path):
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    providers = tmp_path / "providers"
    _write_v1_provider(providers, plugin_root)
    first = scan_provider_registry(
        providers,
        activation_report=_activation(plugin_root),
    )
    disabled = ActivationReport(
        authority=ScanAuthority.COMPLETE,
        decisions={},
    )
    second = scan_provider_registry(
        providers,
        previous=first.entries,
        activation_report=disabled,
    )
    assert second.manifests == {}
    assert second.findings[0].reason == "not-enabled"


def test_indeterminate_activation_retains_prior_but_never_adds(tmp_path):
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    providers = tmp_path / "providers"
    _write_v1_provider(providers, plugin_root)
    first = scan_provider_registry(
        providers,
        activation_report=_activation(plugin_root),
    )
    uncertain = _activation(
        plugin_root,
        authority=ScanAuthority.INDETERMINATE,
    )
    retained = scan_provider_registry(
        providers,
        previous=first.entries,
        activation_report=uncertain,
    )
    assert retained.manifests == first.manifests
    fresh = scan_provider_registry(
        providers,
        activation_report=uncertain,
    )
    assert fresh.manifests == {}
    assert fresh.findings[0].reason == "entry-indeterminate"


def test_indeterminate_source_decision_retains_prior(tmp_path):
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    providers = tmp_path / "providers"
    source = _write_v1_provider(providers, plugin_root)
    first = scan_provider_registry(
        providers,
        activation_report=_activation(plugin_root),
    )
    finding = Finding(
        registry="plugin-activation",
        entry="settings.json",
        status="indeterminate",
        reason="entry-indeterminate",
    )
    uncertain = _activation(
        plugin_root,
        source=source,
        decision=EntryDecision.indeterminate(finding),
    )
    second = scan_provider_registry(
        providers,
        previous=first.entries,
        activation_report=uncertain,
    )
    assert second.manifests == first.manifests
    assert second.findings[0].reason == "entry-indeterminate"


def test_transient_command_access_failure_retains_prior_provider(
    monkeypatch, tmp_path
):
    from agent_bridge import provider_sources

    manifest = tmp_path / "provider.json"
    _write(
        tmp_path,
        manifest.name,
        {"namespace": "stable", "command": [sys.executable]},
    )
    first = scan_provider_registry(tmp_path)
    assert "stable" in first.manifests

    def deny(_command):
        raise PermissionError("temporarily denied")

    monkeypatch.setattr(provider_sources, "_resolve_command", deny)
    second = scan_provider_registry(tmp_path, previous=first.entries)
    assert second.manifests["stable"] == first.manifests["stable"]
    assert any(finding.reason == "entry-indeterminate" for finding in second.findings)


def test_doctor_json_reports_exact_stale_entry(monkeypatch, tmp_path, capsys):
    from agent_bridge import __main__ as cli

    stale = tmp_path / "stale.json"
    missing = tmp_path / "gone"
    _write(
        tmp_path,
        stale.name,
        {"namespace": "stale", "command": [str(missing)]},
    )
    monkeypatch.setenv("AGENT_BRIDGE_PROVIDERS_DIR", str(tmp_path))
    with pytest.raises(SystemExit) as exc:
        cli._cmd_doctor(SimpleNamespace(json=True))
    assert exc.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["authority"] == "complete"
    assert payload["findings"][0]["entry"] == str(stale)
    assert payload["findings"][0]["target"] == str(missing)
    assert payload["findings"][0]["reason"] == "missing-target"


def test_doctor_and_runtime_share_disabled_v1_verdict(
    monkeypatch,
    tmp_path,
    capsys,
):
    from agent_bridge import __main__ as cli
    from agent_bridge import provider_sources

    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    providers = tmp_path / "providers"
    _write_v1_provider(providers, plugin_root)
    monkeypatch.setenv("AGENT_BRIDGE_PROVIDERS_DIR", str(providers))
    disabled = ActivationReport(
        authority=ScanAuthority.COMPLETE,
        decisions={},
    )
    monkeypatch.setattr(
        provider_sources,
        "resolve_active_plugins",
        lambda: disabled,
    )

    resolver = AgentResolver({}, {})
    resolver.refresh_provider_resolvers(force=True)
    assert "codespace" not in resolver.namespace_resolvers

    with pytest.raises(SystemExit) as exc:
        cli._cmd_doctor(SimpleNamespace(json=True))
    assert exc.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["active"] == []
    assert payload["findings"][0]["reason"] == "not-enabled"


def test_doctor_parser_supports_plain_and_both_json_positions():
    from agent_bridge import __main__ as cli

    assert cli.build_parser().parse_args(["doctor"]).json is False
    assert cli.build_parser().parse_args(["doctor", "--json"]).json is True
    assert cli.build_parser().parse_args(["--json", "doctor"]).json is True


# -- CliNamespaceResolver explicit-command override ----------------------------


def _fake_list_command(payload: list[dict]) -> list[str]:
    """An argv that prints ``payload`` as JSON regardless of appended argv."""
    return [sys.executable, "-c", f"import sys; sys.stdout.write({json.dumps(json.dumps(payload))})"]


@pytest.mark.asyncio
async def test_cli_resolver_uses_explicit_command(tmp_path):
    payload = [
        {"name": "cs-1", "display_name": "cs one", "state": "available",
         "aliases": ["one"]},
    ]
    resolver = CliNamespaceResolver(
        "codespace", "agent-codespaces", command=_fake_list_command(payload),
    )
    infos = await resolver.list()
    assert [i.name for i in infos] == ["cs-1"]
    assert infos[0].aliases == ["one"]


@pytest.mark.asyncio
async def test_cli_resolver_missing_command_no_fallback_list_empty():
    # list() degrades to [] when the provider command is unavailable and there
    # is no in-process fallback -- a missing provider contributes no dynamic
    # agents (the codespace: case inside the elevated sub-daemon). It must NOT
    # raise, so agent enumeration stays clean.
    resolver = CliNamespaceResolver(
        "codespace", "agent-codespaces",
        command=[str("this-binary-does-not-exist-xyz")],
    )
    assert await resolver.list() == []
    # resolve stays strict -- you cannot spawn what you cannot resolve.
    with pytest.raises(RuntimeError):
        await resolver.resolve("cs-1")


# -- AgentResolver.refresh_provider_resolvers ----------------------------------


def _bridge_providers_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_BRIDGE_PROVIDERS_DIR", str(tmp_path))
    return tmp_path


def test_refresh_indeterminate_scan_reports_not_ok_but_keeps_prior_manifests(
    monkeypatch, tmp_path,
):
    """`scan_provider_registry()` can retain a previous manifest set while
    reporting `indeterminate` findings (a transient activation/command-
    access evidence gap) -- a resolver set that's actually gone stale must
    never be reported as a clean (`ok=True`) discovery pass just because
    nothing outright failed or raised. `AgentRosterCache` relies on this to
    keep a `require_complete` caller's discovery-generation freshness from
    advancing on an indeterminate scan."""
    from agent_bridge import provider_sources

    _bridge_providers_dir(monkeypatch, tmp_path)
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    _write_v1_provider(tmp_path, plugin_root)

    monkeypatch.setattr(
        provider_sources, "resolve_active_plugins", lambda: _activation(plugin_root),
    )
    resolver = AgentResolver({}, {})
    clean = resolver.refresh_provider_resolvers(force=True)
    assert clean.ok is True
    assert "codespace" in resolver.namespace_resolvers

    uncertain = _activation(plugin_root, authority=ScanAuthority.INDETERMINATE)
    monkeypatch.setattr(provider_sources, "resolve_active_plugins", lambda: uncertain)
    indeterminate = resolver.refresh_provider_resolvers(force=True)
    assert indeterminate.ok is False
    assert indeterminate.raised is False
    assert indeterminate.failed_namespaces == []
    # The prior manifest is retained -- an indeterminate scan is "can't
    # confirm", not "confirmed empty".
    assert "codespace" in resolver.namespace_resolvers


def test_refresh_registers_from_manifest(monkeypatch, tmp_path):
    _bridge_providers_dir(monkeypatch, tmp_path)
    _write(tmp_path, "codespaces.json",
           {"namespace": "codespace", "command": [sys.executable]})
    _write(tmp_path, "containers.json",
           {"namespace": "container", "command": [sys.executable], "restricted": True})

    resolver = AgentResolver({}, {})
    resolver.refresh_provider_resolvers(force=True)

    resolvers = resolver.namespace_resolvers
    assert set(resolvers) == {"codespace", "container"}
    assert isinstance(resolvers["codespace"], CliNamespaceResolver)
    assert isinstance(resolvers["container"], RestrictedCliNamespaceResolver)


def test_refresh_is_additive_and_idempotent(monkeypatch, tmp_path):
    _bridge_providers_dir(monkeypatch, tmp_path)
    _write(tmp_path, "codespaces.json",
           {"namespace": "codespace", "command": [sys.executable]})

    resolver = AgentResolver({}, {})
    resolver.refresh_provider_resolvers(force=True)
    first = resolver.namespace_resolvers["codespace"]

    # A second manifest appears; a forced refresh adds it without replacing the
    # already-registered one.
    _write(tmp_path, "containers.json",
           {"namespace": "container", "command": [sys.executable]})
    resolver.refresh_provider_resolvers(force=True)

    assert resolver.namespace_resolvers["codespace"] is first
    assert "container" in resolver.namespace_resolvers


def test_refresh_removes_deleted_provider(monkeypatch, tmp_path):
    _bridge_providers_dir(monkeypatch, tmp_path)
    manifest = tmp_path / "codespaces.json"
    _write(
        tmp_path,
        manifest.name,
        {"namespace": "codespace", "command": [sys.executable]},
    )
    resolver = AgentResolver({}, {})
    resolver.refresh_provider_resolvers(force=True)
    assert "codespace" in resolver.namespace_resolvers

    manifest.unlink()
    resolver.refresh_provider_resolvers(force=True)
    assert "codespace" not in resolver.namespace_resolvers


def test_refresh_replaces_changed_provider(monkeypatch, tmp_path):
    _bridge_providers_dir(monkeypatch, tmp_path)
    _write(
        tmp_path,
        "codespaces.json",
        {"namespace": "codespace", "command": [sys.executable, "one"]},
    )
    resolver = AgentResolver({}, {})
    resolver.refresh_provider_resolvers(force=True)
    first = resolver.namespace_resolvers["codespace"]

    _write(
        tmp_path,
        "codespaces.json",
        {"namespace": "codespace", "command": [sys.executable, "two"]},
    )
    resolver.refresh_provider_resolvers(force=True)
    assert resolver.namespace_resolvers["codespace"] is not first


def test_refresh_throttled_without_force(monkeypatch, tmp_path):
    _bridge_providers_dir(monkeypatch, tmp_path)
    resolver = AgentResolver({}, {})
    resolver.refresh_provider_resolvers(force=True)  # sets scan timestamp

    # Drop a manifest AFTER the throttle window opened; a non-forced refresh
    # within the TTL must not pick it up yet.
    _write(tmp_path, "codespaces.json",
           {"namespace": "codespace", "command": [sys.executable]})
    resolver.refresh_provider_resolvers(force=False)
    assert "codespace" not in resolver.namespace_resolvers

    # Forcing re-scans immediately.
    resolver.refresh_provider_resolvers(force=True)
    assert "codespace" in resolver.namespace_resolvers


def test_refresh_missing_dir_is_noop(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_BRIDGE_PROVIDERS_DIR", str(tmp_path / "absent"))
    resolver = AgentResolver({}, {})
    resolver.refresh_provider_resolvers(force=True)
    assert resolver.namespace_resolvers == {}


# -- _scan_provider_report: concurrent-attempt TTL-stamp race -----------------


def test_raised_scan_defers_ts_stamp_while_a_sibling_scan_is_in_flight(monkeypatch):
    """If a raised scan's own generation hasn't moved yet but a *sibling*
    attempt against the same generation is still in flight (e.g. the
    cache's own worker-thread scan, still mid-scan), the raise must not
    stamp ``_provider_scan_ts`` -- doing so would let a concurrent,
    non-forced caller skip scanning and read the stale registry for up to
    the full TTL window, even though the sibling's own eventual result
    (success or failure) hasn't been accounted for yet. The generation
    check alone can't tell these two cases apart: it reads the same
    (unmoved) value whether nothing else has ever been in flight, or a
    sibling is still running."""
    resolver = AgentResolver({}, {})

    def _raise(**kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(
        "agent_bridge.agent_registry_discovery.scan_provider_registry", _raise,
    )

    # Simulate a sibling attempt (e.g. the cache's own worker-thread scan)
    # already having started under the same generation and not yet done.
    resolver._scan_attempts_in_flight = 1
    outcome = resolver._scan_provider_report(force=True)

    assert outcome.raised is True
    assert resolver._provider_scan_ts == 0.0
    assert resolver._scan_attempts_in_flight == 1  # back down to just the sibling


def test_raised_scan_stamps_ts_once_it_is_the_last_in_flight_attempt(monkeypatch):
    """Once the generation hasn't moved and no sibling attempt remains in
    flight either, a raised scan DOES stamp the timestamp -- the existing,
    already-covered behavior for the simple, single-attempt case must
    stay unchanged."""
    resolver = AgentResolver({}, {})

    def _raise(**kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(
        "agent_bridge.agent_registry_discovery.scan_provider_registry", _raise,
    )

    outcome = resolver._scan_provider_report(force=True)

    assert outcome.raised is True
    assert resolver._provider_scan_ts > 0.0
    assert resolver._scan_attempts_in_flight == 0



# -- daemon_resolver: golden path (no topology) --------------------------------


def test_daemon_resolver_registers_providers_without_topology(monkeypatch, tmp_path):
    # The golden path: a box with NO machines.yaml/topology. build_resolver
    # returns None, but the daemon must still stand up a resolver so a
    # providers.d manifest can register the codespace: namespace resolver.
    from agent_bridge import agent_registry

    monkeypatch.setattr(agent_registry, "build_resolver", lambda cfg: None)
    _bridge_providers_dir(monkeypatch, tmp_path)
    _write(tmp_path, "codespaces.json",
           {"namespace": "codespace", "command": [sys.executable]})

    resolver = agent_registry.daemon_resolver(cfg=None)

    assert resolver is not None
    assert "codespace" in resolver.namespace_resolvers
    # The built-in admin: modifier is registered alongside declarative providers.
    assert "admin" in resolver.namespace_resolvers


def test_daemon_resolver_uses_topology_when_present(monkeypatch, tmp_path):
    from agent_bridge import agent_registry

    sentinel = AgentResolver({}, {})
    monkeypatch.setattr(agent_registry, "build_resolver", lambda cfg: sentinel)
    resolver = agent_registry.daemon_resolver(cfg=None)
    assert resolver is sentinel


# -- On-demand active-plugin walking & TTL/mtime cache (Phase 2) --------------


def _make_bridge_provider_plugin(
    root,
    *,
    name="agent-codespaces",
    marketplace="copilot-extensions",
    namespace="codespace",
    restricted=False,
    description="GitHub Codespaces",
    with_shim=True,
):
    import os

    root.mkdir(parents=True, exist_ok=True)
    (root / "plugin.json").write_text(
        json.dumps({"name": name, "version": "1.0.0"}), encoding="utf-8"
    )
    refs = root / "references"
    refs.mkdir(exist_ok=True)
    template = refs / "bridge-provider.json"
    template.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "plugin": f"{name}@{marketplace}",
                "namespace": namespace,
                "restricted": restricted,
                "description": description,
            }
        ),
        encoding="utf-8",
    )
    shim = None
    if with_shim:
        bin_dir = root / "bin"
        bin_dir.mkdir(exist_ok=True)
        shim = bin_dir / (f"{name}.cmd" if os.name == "nt" else name)
        shim.write_text("@echo off\n" if os.name == "nt" else "#!/bin/sh\n", encoding="utf-8")
        if os.name != "nt":
            shim.chmod(0o755)
    return template, shim


def test_scan_discovers_active_plugin_provider_on_demand_without_dropin(
    tmp_path, monkeypatch
):
    plugin_root = tmp_path / "plugins" / "agent-codespaces"
    _template, shim = _make_bridge_provider_plugin(plugin_root)
    assert shim is not None
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    empty_dropins = tmp_path / "providers.d"

    report = scan_provider_registry(
        empty_dropins,
        activation_report=_activation(plugin_root),
        include_plugins=True,
    )

    assert list(report.manifests) == ["codespace"]
    manifest = report.manifests["codespace"]
    assert manifest.plugin == "agent-codespaces@copilot-extensions"
    assert manifest.plugin_root == str(plugin_root.resolve())
    assert manifest.command == (str(shim.resolve()),)
    assert report.findings == ()


def test_scan_deduplicates_matching_legacy_dropin_and_active_plugin(
    tmp_path, monkeypatch
):
    plugin_root = tmp_path / "plugins" / "agent-codespaces"
    _template, shim = _make_bridge_provider_plugin(plugin_root)
    assert shim is not None
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    dropins = tmp_path / "providers.d"
    _write(
        dropins,
        "agent-codespaces.json",
        {
            "schema_version": 1,
            "plugin": "agent-codespaces@copilot-extensions",
            "plugin_root": str(plugin_root.resolve()),
            "namespace": "codespace",
            "command": [str(shim.resolve())],
        },
    )

    report = scan_provider_registry(
        dropins,
        activation_report=_activation(plugin_root),
        include_plugins=True,
    )

    assert list(report.manifests) == ["codespace"]
    assert not any(f.reason == "duplicate" for f in report.findings)


def test_scan_provider_cache_hits_and_invalidates_on_template_mtime_change(
    tmp_path, monkeypatch
):
    import os
    from agent_bridge import provider_sources

    provider_sources.clear_provider_discovery_cache()
    plugin_root = tmp_path / "plugins" / "agent-codespaces"
    template, _shim = _make_bridge_provider_plugin(plugin_root, description="v1")
    bridge_cfg = tmp_path / "bridge-cfg"
    bridge_cfg.mkdir()
    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(bridge_cfg))
    monkeypatch.delenv("AGENT_BRIDGE_PROVIDERS_DIR", raising=False)
    monkeypatch.setenv("AGENT_BRIDGE_DISCOVERY_CACHE_TTL_S", "60")

    calls = 0

    def fake_resolve():
        nonlocal calls
        calls += 1
        return _activation(plugin_root)

    monkeypatch.setattr(provider_sources, "resolve_active_plugins", fake_resolve)

    first = scan_provider_registry()
    second = scan_provider_registry()
    assert calls == 1
    assert first.manifests["codespace"].description == "v1"
    assert second is first

    # Mutating the template mtime invalidates the cache immediately.
    template.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "plugin": "agent-codespaces@copilot-extensions",
                "namespace": "codespace",
                "restricted": False,
                "description": "v2-updated",
            }
        ),
        encoding="utf-8",
    )
    st = template.stat()
    os.utime(template, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))

    third = scan_provider_registry()
    assert calls == 2
    assert third.manifests["codespace"].description == "v2-updated"
    provider_sources.clear_provider_discovery_cache()

