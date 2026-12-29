"""Tests for :mod:`agent_bridge.app_agent_roster` (pivot-streaming-transport
Phase 3b): the daemon startup/readiness wiring around
:class:`agent_bridge.agent_registry_cache.AgentRosterCache`.

These tests isolate ``start_agent_roster_cache``'s own orchestration logic
(stubbing out :class:`AgentRosterCache`'s real timing/background-loop
machinery, which is already exhaustively covered by
``test_agent_roster_cache.py``) rather than re-exercising the full 30s
real-time warm-up wait end-to-end.
"""

from __future__ import annotations

import asyncio
import threading
import time
import types
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from agent_bridge import app_agent_roster
from agent_bridge.agent_registry_cache import AgentRosterCache
from agent_bridge.agent_registry_common import NamespaceAgentInfo
from agent_bridge.agent_registry_discovery import DiscoveryResult
from agent_bridge.agent_registry_namespace import NamespaceResolver
from agent_bridge.agent_registry_resolver import AgentResolver
from agent_bridge.transport import PluginRef, SpawnTarget


class _StubConfig:
    agent_roster_cache_interval = 60.0


def _make_app() -> types.SimpleNamespace:
    return types.SimpleNamespace(state=types.SimpleNamespace())


@pytest.mark.asyncio
async def test_start_agent_roster_cache_raises_when_discovery_never_completed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If `wait_until_warm()` times out AND discovery itself never
    completed a single clean pass (not merely some namespace having been
    force-failed -- there may be zero known namespaces at all, since
    discovery is what populates them), readiness must never be published
    for a roster that was never actually scanned. Raising here routes
    through `_initialize_readiness()`'s own existing exception-handling
    retry/backoff loop, the same recovery path any other startup failure
    already takes."""
    monkeypatch.setattr(AgentRosterCache, "start", lambda self: None)

    async def _fake_wait_until_warm(
        self: AgentRosterCache, *, timeout: float | None = None,
    ) -> bool:
        return False

    async def _fake_force_fail(self: AgentRosterCache) -> None:
        return None

    monkeypatch.setattr(AgentRosterCache, "wait_until_warm", _fake_wait_until_warm)
    monkeypatch.setattr(
        AgentRosterCache, "force_fail_uninitialized_namespaces", _fake_force_fail,
    )
    # discovery_ever_ok is False by construction here -- start() is stubbed
    # to a no-op, so the cache's real background discovery loop never runs
    # and never has a chance to flip it.

    resolver = AgentResolver({}, {})
    app = _make_app()

    with pytest.raises(RuntimeError, match="discovery never completed"):
        await app_agent_roster.start_agent_roster_cache(app, resolver, _StubConfig())

    assert app.state.agent_roster_cache.discovery_ever_ok is False


@pytest.mark.asyncio
async def test_start_agent_roster_cache_does_not_raise_when_discovery_completed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression guard for the fix above: if discovery DID complete (even
    though some individual namespace still needed force-failing),
    readiness must still be allowed to publish -- the new check is
    specifically about discovery itself never having run, not about every
    namespace having succeeded (that distinction is `wait_until_warm`'s
    own, already-covered FAILED-counts-as-attempted contract)."""
    monkeypatch.setattr(AgentRosterCache, "start", lambda self: None)

    async def _fake_wait_until_warm(
        self: AgentRosterCache, *, timeout: float | None = None,
    ) -> bool:
        return False  # some namespace still needed force-failing

    async def _fake_force_fail(self: AgentRosterCache) -> None:
        return None

    monkeypatch.setattr(AgentRosterCache, "wait_until_warm", _fake_wait_until_warm)
    monkeypatch.setattr(
        AgentRosterCache, "force_fail_uninitialized_namespaces", _fake_force_fail,
    )
    monkeypatch.setattr(
        AgentRosterCache, "discovery_ever_ok", property(lambda self: True),
    )

    resolver = AgentResolver({}, {})
    app = _make_app()

    await app_agent_roster.start_agent_roster_cache(app, resolver, _StubConfig())

    assert app.state.agent_roster_cache is not None


@pytest.mark.asyncio
async def test_start_agent_roster_cache_does_not_raise_when_fully_warmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ordinary happy path (no force-fail needed at all) must still
    work unchanged."""
    monkeypatch.setattr(AgentRosterCache, "start", lambda self: None)

    async def _fake_wait_until_warm(
        self: AgentRosterCache, *, timeout: float | None = None,
    ) -> bool:
        return True

    monkeypatch.setattr(AgentRosterCache, "wait_until_warm", _fake_wait_until_warm)

    resolver = AgentResolver({}, {})
    app = _make_app()

    await app_agent_roster.start_agent_roster_cache(app, resolver, _StubConfig())

    assert app.state.agent_roster_cache is not None


@pytest.mark.asyncio
async def test_start_agent_roster_cache_names_failed_discovery_namespaces(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """When initial provider discovery fails for specific namespaces and
    warm-up times out, both the warning log and the raised RosterWarmupError
    carry the bounded reason and exact namespace names (preserving fail-closed
    readiness and the 30s timeout)."""
    recorded_timeouts: list[float | None] = []
    real_wait = AgentRosterCache.wait_until_warm

    async def _short_wait(
        self: AgentRosterCache, *, timeout: float | None = None,
    ) -> bool:
        recorded_timeouts.append(timeout)
        return await real_wait(self, timeout=0.15)

    resolver = AgentResolver({}, {})
    monkeypatch.setattr(
        resolver,
        "_scan_provider_report",
        lambda *, force=False: DiscoveryResult(
            ok=False, failed_namespaces=["containers", "/bad/path/secret"],
        ),
    )
    monkeypatch.setattr(AgentRosterCache, "wait_until_warm", _short_wait)

    app = _make_app()
    caplog.set_level("WARNING", logger="agent-bridge")
    try:
        with pytest.raises(app_agent_roster.RosterWarmupError) as exc_info:
            await app_agent_roster.start_agent_roster_cache(
                app, resolver, _StubConfig(),
            )
    finally:
        await app_agent_roster.stop_agent_roster_cache(app)

    assert recorded_timeouts == [30.0]
    err = exc_info.value
    assert isinstance(err, RuntimeError)
    assert err.reason == "discovery_failed_namespaces"
    assert err.namespaces == ("containers",)
    assert "discovery_failed_namespaces" in err.readiness_error
    assert "containers" in err.readiness_error
    assert "/bad/path/secret" not in err.readiness_error
    assert any(
        "reason=discovery_failed_namespaces" in record.message
        and "namespaces=containers" in record.message
        for record in caplog.records
    )


@pytest.mark.asyncio
async def test_start_agent_roster_cache_names_indeterminate_discovery_namespace_without_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Indeterminate activation findings report the namespace name (never the
    finding's plugin_root filesystem path) in DiscoveryResult and readiness_error."""
    from dropin_registry import Finding
    from agent_bridge.provider_sources import ProviderManifest, ProviderRegistryReport

    entry_key = "/private/host/plugins/agent-codespaces/providers.json"
    manifest = ProviderManifest(
        namespace="codespaces",
        plugin="agent-codespaces",
        plugin_root="/private/host/plugins/agent-codespaces",
        command=("agent-codespaces",),
        source_path=entry_key,
    )
    finding = Finding(
        registry="providers.d",
        entry=entry_key,
        status="indeterminate",
        reason="entry-indeterminate",
        target="/private/host/plugins/agent-codespaces",
        owner="agent-codespaces",
        remedy="Retry after settings are readable.",
        detail="effective plugin activation evidence is indeterminate",
    )
    report = ProviderRegistryReport(
        snapshot=types.SimpleNamespace(),  # type: ignore[arg-type]
        manifests={},
        entries={entry_key: manifest},
        findings=(finding,),
    )

    real_wait = AgentRosterCache.wait_until_warm

    async def _short_wait(
        self: AgentRosterCache, *, timeout: float | None = None,
    ) -> bool:
        return await real_wait(self, timeout=0.15)

    resolver = AgentResolver({}, {})
    monkeypatch.setattr(
        resolver,
        "_scan_provider_report",
        lambda *, force=False: (report, resolver._apply_generation),
    )
    monkeypatch.setattr(AgentRosterCache, "wait_until_warm", _short_wait)

    app = _make_app()
    try:
        with pytest.raises(app_agent_roster.RosterWarmupError) as exc_info:
            await app_agent_roster.start_agent_roster_cache(
                app, resolver, _StubConfig(),
            )
    finally:
        await app_agent_roster.stop_agent_roster_cache(app)

    err = exc_info.value
    assert err.reason == "discovery_indeterminate"
    assert err.namespaces == ("codespaces",)
    assert "codespaces" in err.readiness_error
    assert "/private/host" not in err.readiness_error


@pytest.mark.asyncio
async def test_start_agent_roster_cache_preserves_namespace_on_cold_indeterminate_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a cold indeterminate scan (empty `report.entries` and source-qualified
    `finding.owner` like `agent-codespaces@copilot-extensions`), the parsed
    namespace from the drop-in manifest is preserved through
    `ProviderRegistryReport.indeterminate_namespaces` into logs and
    `readiness_error`."""
    import json
    import os
    from dropin_registry import ScanAuthority
    from plugin_activation import ActivationReport
    from agent_bridge.provider_sources import scan_provider_registry

    providers_dir = tmp_path / "providers.d"
    providers_dir.mkdir()
    plugin_root = tmp_path / "plugins" / "agent-codespaces"
    plugin_root.mkdir(parents=True)
    cmd_path = tmp_path / ("agent-codespaces.cmd" if os.name == "nt" else "agent-codespaces")
    cmd_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    if os.name != "nt":
        cmd_path.chmod(0o755)
    manifest_path = providers_dir / "codespace.json"
    manifest_path.write_text(
        json.dumps({
            "schema_version": 1,
            "namespace": "codespaces",
            "command": [str(cmd_path)],
            "plugin": "agent-codespaces@copilot-extensions",
            "plugin_root": str(plugin_root),
        }),
        encoding="utf-8",
    )

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    report = scan_provider_registry(
        providers_dir,
        previous=None,
        activation_report=ActivationReport(
            authority=ScanAuthority.INDETERMINATE, decisions={},
        ),
        include_plugins=False,
        use_cache=False,
    )
    assert report.entries == {}
    assert report.indeterminate_namespaces == {str(manifest_path): "codespaces"}

    real_wait = AgentRosterCache.wait_until_warm

    async def _short_wait(
        self: AgentRosterCache, *, timeout: float | None = None,
    ) -> bool:
        return await real_wait(self, timeout=0.15)

    resolver = AgentResolver({}, {})
    monkeypatch.setattr(
        resolver,
        "_scan_provider_report",
        lambda *, force=False: (report, resolver._apply_generation),
    )
    monkeypatch.setattr(AgentRosterCache, "wait_until_warm", _short_wait)

    app = _make_app()
    try:
        with pytest.raises(app_agent_roster.RosterWarmupError) as exc_info:
            await app_agent_roster.start_agent_roster_cache(
                app, resolver, _StubConfig(),
            )
    finally:
        await app_agent_roster.stop_agent_roster_cache(app)

    err = exc_info.value
    assert err.reason == "discovery_indeterminate"
    assert err.namespaces == ("codespaces",)
    assert "codespaces" in err.readiness_error
    assert "agent-codespaces@copilot-extensions" not in err.readiness_error
    assert str(plugin_root) not in err.readiness_error


@pytest.mark.asyncio
async def test_start_agent_roster_cache_reports_in_flight_discovery_stall(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hung initial discovery scan that never returns within the warm-up
    timeout reports discovery_in_flight rather than an opaque error."""
    release = threading.Event()

    def _hung_scan(*, force: bool = False) -> DiscoveryResult:
        release.wait(timeout=5)
        return DiscoveryResult(ok=True)

    real_wait = AgentRosterCache.wait_until_warm

    async def _short_wait(
        self: AgentRosterCache, *, timeout: float | None = None,
    ) -> bool:
        return await real_wait(self, timeout=0.15)

    resolver = AgentResolver({}, {})
    monkeypatch.setattr(resolver, "_scan_provider_report", _hung_scan)
    monkeypatch.setattr(AgentRosterCache, "wait_until_warm", _short_wait)

    app = _make_app()
    try:
        with pytest.raises(app_agent_roster.RosterWarmupError) as exc_info:
            await app_agent_roster.start_agent_roster_cache(
                app, resolver, _StubConfig(),
            )
    finally:
        release.set()
        await app_agent_roster.stop_agent_roster_cache(app)

    err = exc_info.value
    assert err.reason == "discovery_in_flight"
    assert "discovery_in_flight" in err.readiness_error


@pytest.mark.asyncio
async def test_start_agent_roster_cache_reports_in_flight_over_stale_prior_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If an initial discovery attempt fails and a retry is still in flight
    when warm-up times out, diagnostics report the current in-flight discovery
    stall rather than the stale earlier failure."""
    attempt = {"n": 0}
    second_started = threading.Event()
    release = threading.Event()

    def _fail_then_hang(*, force: bool = False) -> DiscoveryResult:
        attempt["n"] += 1
        if attempt["n"] == 1:
            return DiscoveryResult(ok=False, failed_namespaces=["containers"])
        second_started.set()
        release.wait(timeout=5)
        return DiscoveryResult(ok=True)

    real_wait = AgentRosterCache.wait_until_warm

    async def _wait_for_second(
        self: AgentRosterCache, *, timeout: float | None = None,
    ) -> bool:
        await asyncio.to_thread(second_started.wait, 3.0)
        return await real_wait(self, timeout=0.05)

    class _FastConfig:
        agent_roster_cache_interval = 1.0

    resolver = AgentResolver({}, {})
    monkeypatch.setattr(resolver, "_scan_provider_report", _fail_then_hang)
    monkeypatch.setattr(AgentRosterCache, "wait_until_warm", _wait_for_second)

    app = _make_app()
    try:
        with pytest.raises(app_agent_roster.RosterWarmupError) as exc_info:
            await app_agent_roster.start_agent_roster_cache(
                app, resolver, _FastConfig(),
            )
    finally:
        release.set()
        await app_agent_roster.stop_agent_roster_cache(app)

    assert second_started.is_set()
    err = exc_info.value
    assert err.reason == "discovery_in_flight"
    assert err.namespaces == ()
    assert "discovery_in_flight" in err.readiness_error
    assert "containers" not in err.readiness_error


@pytest.mark.asyncio
async def test_start_agent_roster_cache_logs_stalled_namespace_when_discovery_ok(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """When discovery succeeded but a specific namespace remained UNINITIALIZED
    at warm-up timeout, the warning names that exact namespace while still
    force-failing it and allowing readiness to proceed."""

    class _SlowNamespace(NamespaceResolver):
        @property
        def prefix(self) -> str:
            return "containers"

        async def list(self) -> list[NamespaceAgentInfo]:
            await asyncio.sleep(5)
            return []

        async def resolve(
            self,
            name: str,
            *,
            extra_plugins: Sequence[PluginRef] = (),
            repo: str | None = None,
            repo_remote: str | None = None,
        ) -> SpawnTarget:  # pragma: no cover - unused
            raise NotImplementedError

    real_wait = AgentRosterCache.wait_until_warm

    async def _short_wait(
        self: AgentRosterCache, *, timeout: float | None = None,
    ) -> bool:
        return await real_wait(self, timeout=0.15)

    resolver = AgentResolver({}, {})
    resolver.register_namespace_resolver(_SlowNamespace())
    monkeypatch.setattr(
        resolver,
        "_scan_provider_report",
        lambda *, force=False: DiscoveryResult(ok=True),
    )
    monkeypatch.setattr(AgentRosterCache, "wait_until_warm", _short_wait)

    app = _make_app()
    caplog.set_level("WARNING", logger="agent-bridge")
    try:
        await app_agent_roster.start_agent_roster_cache(app, resolver, _StubConfig())
    finally:
        await app_agent_roster.stop_agent_roster_cache(app)

    assert any(
        "reason=namespace_warmup_timeout" in record.message
        and "namespaces=containers" in record.message
        for record in caplog.records
    )


def test_describe_warmup_stall_caps_and_sanitizes_namespaces() -> None:
    """Diagnostic namespace lists drop unsafe tokens and cap length."""
    raw = [f"ns-{i:02d}" for i in range(12)] + ["../escape", "has space", "ok_ns"]
    cache = types.SimpleNamespace(
        discovery_ever_ok=False,
        last_discovery_result=DiscoveryResult(ok=False, failed_namespaces=raw),
        discovery_in_flight=False,
    )
    reason, names, detail = app_agent_roster._describe_warmup_stall(cache, [])
    assert reason == "discovery_failed_namespaces"
    assert len(names) == 8
    assert "../escape" not in detail
    assert "has space" not in detail
    assert "(+5 more)" in detail


def test_health_surfaces_bounded_roster_warmup_diagnostic_and_redacts_generic_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`/health` (and `agent-bridge --json status`) surfaces the bounded
    RosterWarmupError diagnostic while staying fail-closed (`ready: False`),
    and keeps generic unexpected exceptions redacted to `initialization failed`."""
    from fastapi.testclient import TestClient
    import agent_bridge.app as app_module
    from agent_bridge.app import create_app
    from agent_bridge.models import ServiceConfig

    monkeypatch.setenv("AGENT_BRIDGE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv(
        "AGENT_WORKTREES_PROJECTS_YAML",
        str(tmp_path / "nonexistent-projects.yaml"),
    )

    stage = {"n": 0}
    gate_second = threading.Event()
    gate_third = threading.Event()

    async def _staged_roster_start(app: Any, resolver: Any, cfg: Any) -> None:
        stage["n"] += 1
        if stage["n"] == 1:
            raise app_agent_roster.RosterWarmupError(
                "agent roster cache: discovery never completed",
                readiness_error=(
                    "initialization failed: agent roster warm-up "
                    "(discovery_failed_namespaces: provider discovery failed "
                    "for namespace(s): containers)"
                ),
                reason="discovery_failed_namespaces",
                namespaces=("containers",),
            )
        if stage["n"] == 2:
            await asyncio.to_thread(gate_second.wait, 5)
            raise RuntimeError("secret-internal-path:/private/token")
        await asyncio.to_thread(gate_third.wait, 5)

    monkeypatch.setattr(
        app_module,
        "daemon_resolver",
        lambda cfg: AgentResolver({}, {}),
    )
    monkeypatch.setattr(app_module, "start_agent_roster_cache", _staged_roster_start)

    cfg = ServiceConfig(
        port=0,
        bind="127.0.0.1",
        db_path=str(tmp_path / "test.db"),
        enable_credential_relay=False,
    )
    app = create_app(config=cfg, token="test-token")
    app.state.publish_on_ready = False
    app.state.background_readiness = True

    with TestClient(app) as client:
        deadline = time.monotonic() + 5
        health: dict[str, object] = {}
        while time.monotonic() < deadline:
            health = client.get("/health").json()
            if "containers" in str(health.get("readiness_error") or ""):
                break
            time.sleep(0.02)

        assert health["ready"] is False
        assert "discovery_failed_namespaces" in str(health["readiness_error"])
        assert "containers" in str(health["readiness_error"])

        gate_second.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            health = client.get("/health").json()
            if health.get("readiness_error") == "initialization failed":
                break
            time.sleep(0.02)

        assert health["ready"] is False
        assert health["readiness_error"] == "initialization failed"
        assert "secret-internal-path" not in str(health["readiness_error"])

        gate_third.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            health = client.get("/health").json()
            if health["ready"]:
                break
            time.sleep(0.02)

        assert health["ready"] is True
        assert "readiness_error" not in health
