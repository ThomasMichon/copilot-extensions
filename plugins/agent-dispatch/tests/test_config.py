"""Tests for coordinator configuration resolution."""

from __future__ import annotations

import shutil
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

from agent_dispatch import config as config_mod
from agent_dispatch import rendezvous
from agent_dispatch.config import (
    DEFAULT_SWEEP_INTERVAL,
    client_control_token,
    client_url,
    failover_machine,
    load_config,
    producer_capability,
    shared_control_token,
    shared_token,
)

# The token-from-command tests below invoke `printf` via a no-shell subprocess
# (shlex-split, no shell). `printf` is not available as a standalone executable
# on Windows, so those tests are skipped where it is absent -- the feature itself
# (shlex-split + subprocess) is platform-agnostic; only these tests' chosen
# command is POSIX-only.
_needs_printf = pytest.mark.skipif(
    shutil.which("printf") is None,
    reason="`printf` is not available as a standalone command on this platform",
)


@pytest.fixture(autouse=True)
def _isolate_discovery(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Isolate endpoint discovery from ambient state so client_url is deterministic.

    Points the rendezvous run dir at an empty tmp dir and clears the endpoint
    override, so tests never read a live coordinator's rendezvous file (which would
    resolve to a 'discovered' URL).

    The WSL path also consults the *Windows-side* run dir. **Deleting**
    ``AGENT_DISPATCH_WINDOWS_MOUNT`` is not enough: it then defaults to ``/mnt/c``
    and the glob finds a real Windows coordinator's ``endpoint.json`` when the suite
    runs on a WSL guest of a machine with a live coordinator (#201) -- so the
    WSL-guest tests read its ephemeral port instead of the default. Point both
    Windows-side overrides at empty tmp dirs so that discovery deterministically
    finds nothing and falls back to the fixed default port.
    """
    monkeypatch.setenv("AGENT_DISPATCH_RUN_DIR", str(tmp_path / "run"))
    monkeypatch.setenv("AGENT_DISPATCH_ROUTING_DIR", str(tmp_path / "routing"))
    monkeypatch.setenv("AGENT_DISPATCH_WINDOWS_RUN_DIR", str(tmp_path / "winrun"))
    monkeypatch.setenv("AGENT_DISPATCH_WINDOWS_MOUNT", str(tmp_path / "winmount"))
    monkeypatch.delenv("AGENT_DISPATCH_ENDPOINT", raising=False)
    # A WSL guest resolves its OWN coordinator by default; clear the Windows-client
    # opt-in so the default-path tests are deterministic even on a box that sets it.
    monkeypatch.delenv("AGENT_DISPATCH_WSL_WINDOWS_CLIENT", raising=False)
    # Shared-coordinator token resolution: clear both inputs so tests are hermetic.
    monkeypatch.delenv("AGENT_DISPATCH_SHARED_TOKEN", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_SHARED_TOKEN_COMMAND", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_CONTROL_TOKEN", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_SHARED_CONTROL_TOKEN", raising=False)
    monkeypatch.delenv(
        "AGENT_DISPATCH_SHARED_CONTROL_TOKEN_COMMAND", raising=False
    )
    monkeypatch.delenv("AGENT_DISPATCH_HANDOFF_FALLBACK", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_HANDOFF_FALLBACK_GRACE", raising=False)


def test_sweep_interval_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_SWEEP_INTERVAL", raising=False)
    assert load_config().sweep_interval == DEFAULT_SWEEP_INTERVAL


@pytest.mark.parametrize(("selection", "port"), [(None, 45001), ("legacy", 45001), ("new", 45002), ("invalid", 45000)])
def test_wsl_windows_rendezvous_uses_the_mounted_profiles_selected_footprint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, selection: str | None, port: int,
) -> None:
    mount = tmp_path / "mount"
    profile = mount / "Users" / "fixture-user"
    suite = profile / ".copilot-extensions"
    suite.mkdir(parents=True)
    if selection is not None:
        (suite / "install-footprint").write_text(selection + "\n", encoding="ascii")
    rendezvous.write_endpoint(profile / ".agent-dispatch" / "run", "tcp", "127.0.0.1:45001")
    rendezvous.write_endpoint(suite / "apps" / "agent-dispatch" / "run", "tcp", "127.0.0.1:45002")
    monkeypatch.setenv("AGENT_DISPATCH_WINDOWS_MOUNT", str(mount))
    monkeypatch.delenv("AGENT_DISPATCH_WINDOWS_RUN_DIR")

    assert config_mod._discovered_wsl_port(45000) == port

    override = tmp_path / "explicit-windows-run"
    rendezvous.write_endpoint(override, "tcp", "127.0.0.1:45003")
    monkeypatch.setenv("AGENT_DISPATCH_WINDOWS_RUN_DIR", str(override))
    assert config_mod._discovered_wsl_port(45000) == 45003


def test_coordinator_start_lock_follows_the_captured_routing_root(tmp_path: Path) -> None:
    assert config_mod.coordinator_start_lock_path() == tmp_path / "routing" / "serve-start.lock"
    assert config_mod.coordinator_start_lock_path(tmp_path / "other") == tmp_path / "other" / "serve-start.lock"


def test_sweep_interval_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_DISPATCH_SWEEP_INTERVAL", "5")
    assert load_config().sweep_interval == 5.0


def test_sweep_interval_zero_disables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_DISPATCH_SWEEP_INTERVAL", "0")
    assert load_config().sweep_interval == 0.0


def test_handoff_fallback_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    assert load_config().handoff_fallback_enabled is False


@pytest.mark.parametrize("value", ["1", "true", "True", "yes", "on"])
def test_handoff_fallback_enabled_via_truthy_env(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("AGENT_DISPATCH_HANDOFF_FALLBACK", value)
    assert load_config().handoff_fallback_enabled is True


@pytest.mark.parametrize("value", ["0", "false", "no", "off", ""])
def test_handoff_fallback_disabled_via_falsy_env(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("AGENT_DISPATCH_HANDOFF_FALLBACK", value)
    assert load_config().handoff_fallback_enabled is False


def test_handoff_fallback_grace_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_dispatch.config import DEFAULT_HANDOFF_FALLBACK_GRACE

    assert load_config().handoff_fallback_grace == DEFAULT_HANDOFF_FALLBACK_GRACE


def test_handoff_fallback_grace_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_DISPATCH_HANDOFF_FALLBACK_GRACE", "120")
    assert load_config().handoff_fallback_grace == 120.0


def test_control_tokens_are_separate_from_ordinary_client_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_DISPATCH_TOKEN", "ordinary")
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN", "control")
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_CONTROL_TOKEN", "shared-control")

    assert load_config().token == "ordinary"
    assert load_config().control_token == "control"
    assert client_control_token() == "control"
    assert shared_control_token() == "shared-control"


def test_load_config_never_runs_the_control_token_command(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: load_config() must stay side-effect-free. client_url()
    calls load_config() purely for host/port, and client_control_token() is
    a separate, dedicated call site -- if load_config() itself ran the fetch
    command, a default-path CLI invocation would shell out to (and
    potentially re-prompt) a vault/credential command twice per run,
    discarding the first result."""
    calls: list[str] = []
    def _record(cmd: str) -> str:
        calls.append(cmd)
        return "should-not-surface"

    monkeypatch.setattr(config_mod, "run_token_command", _record)
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", "printf unused")
    assert load_config().control_token is None
    assert calls == []


@_needs_printf
def test_build_app_default_cfg_resolves_control_token_via_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``build_app()``'s own ``cfg=None`` default -- used by any caller that
    doesn't go through ``coordinator_cli._cmd_serve`` -- must also carry the
    command-configured control authority, resolved on demand (not at startup)."""
    from agent_dispatch import server as server_mod
    from agent_dispatch.coordinator import create_app as real_create_app

    monkeypatch.delenv("AGENT_DISPATCH_CONTROL_TOKEN", raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", "printf fetched-ctl")
    monkeypatch.setenv("AGENT_DISPATCH_DB", str(tmp_path / "tasks.db"))

    seen: dict[str, Any] = {}

    def spy_create_app(*args: Any, **kwargs: Any) -> Any:
        seen["control_token"] = kwargs.get("control_token")
        return real_create_app(*args, **kwargs)

    monkeypatch.setattr(server_mod, "create_app", spy_create_app)
    server_mod.build_app()
    authority = seen["control_token"]
    assert authority.configured and authority.peek() is None
    assert authority.current() is None  # never fetches on the caller
    assert authority.wait_for_fetch(10.0)
    assert authority.current() == "fetched-ctl"


def test_control_token_direct_env_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN", "direct-ctl")
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", "printf should-not-run")
    assert client_control_token() == "direct-ctl"
    assert load_config().control_token == "direct-ctl"


@_needs_printf
def test_control_token_from_command(monkeypatch: pytest.MonkeyPatch) -> None:
    # shlex-split, no shell; quoted args (e.g. a vault entry name with spaces) work.
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", "printf '%s' fetched-ctl")
    assert client_control_token() == "fetched-ctl"
    # load_config() never shells out (see resolve_control_token's docstring):
    # its own control_token field is the raw env value only.
    assert load_config().control_token is None


def test_control_token_none_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    assert client_control_token() is None
    assert load_config().control_token is None


def test_control_token_command_failure_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", "false")
    assert client_control_token() is None


# -- client_url resolution (coordinator inversion) --------------------------


def test_client_url_env_override_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_DISPATCH_URL", "http://coord.example:9847")
    # Even on a (mocked) WSL guest, the explicit override short-circuits.
    monkeypatch.setattr("agent_dispatch.netinfo.is_wsl", lambda: True)
    assert client_url() == "http://coord.example:9847"


def test_client_url_wsl_guest_resolves_windows_when_opted_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_URL", raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_WSL_WINDOWS_CLIENT", "1")
    monkeypatch.setattr("agent_dispatch.netinfo.is_wsl", lambda: True)
    monkeypatch.setattr(
        "agent_dispatch.netinfo.resolve_wsl_client_url",
        lambda port: f"http://172.19.240.1:{port}",
    )
    assert client_url() == "http://172.19.240.1:9847"


def test_client_url_wsl_resolves_local_by_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # Per-environment ownership: a WSL guest with NO Windows-client opt-in resolves
    # its OWN local coordinator (like a standalone Linux host), NOT the Windows one.
    monkeypatch.delenv("AGENT_DISPATCH_URL", raising=False)
    monkeypatch.setattr("agent_dispatch.netinfo.is_wsl", lambda: True)

    def _should_not_be_called(_port: Any) -> Any:
        raise AssertionError("WSL default must not resolve the Windows coordinator")

    monkeypatch.setattr("agent_dispatch.netinfo.resolve_wsl_client_url", _should_not_be_called)
    monkeypatch.setattr(rendezvous, "connect_probe", lambda ep, **k: True)
    run = tmp_path / "run"
    monkeypatch.setenv("AGENT_DISPATCH_RUN_DIR", str(run))
    rendezvous.write_endpoint(run, "tcp", "127.0.0.1:44100")
    assert client_url() == "http://127.0.0.1:44100"


def test_client_url_standalone_uses_local_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_URL", raising=False)
    monkeypatch.setattr("agent_dispatch.netinfo.is_wsl", lambda: False)
    assert client_url() == load_config().url


def test_client_url_degrades_on_resolution_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_URL", raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_WSL_WINDOWS_CLIENT", "1")
    monkeypatch.setattr("agent_dispatch.netinfo.is_wsl", lambda: True)

    def _boom(_port: Any) -> Any:
        raise RuntimeError("probe blew up")

    monkeypatch.setattr("agent_dispatch.netinfo.resolve_wsl_client_url", _boom)
    # A detection/probe failure must never break the CLI.
    assert client_url() == load_config().url


# -- shared coordinator token resolution ------------------------------------

def test_failover_machine_unset_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_FAILOVER_MACHINE", raising=False)
    assert failover_machine() is None


def test_failover_machine_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_DISPATCH_FAILOVER_MACHINE", "peer-host")
    assert failover_machine() == "peer-host"


def test_shared_token_direct_env_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_TOKEN", "direct-tok")
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_TOKEN_COMMAND", "printf should-not-run")
    assert shared_token() == "direct-tok"


@_needs_printf
def test_shared_token_from_command(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_SHARED_TOKEN", raising=False)
    # shlex-split, no shell; quoted args (e.g. a vault entry name with spaces) work.
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_TOKEN_COMMAND", "printf '%s' fetched-tok")
    assert shared_token() == "fetched-tok"


@_needs_printf
def test_shared_token_command_strips_whitespace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_SHARED_TOKEN", raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_TOKEN_COMMAND", "printf '  tok-nl\\n'")
    assert shared_token() == "tok-nl"


def test_shared_token_none_when_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_SHARED_TOKEN", raising=False)
    monkeypatch.delenv("AGENT_DISPATCH_SHARED_TOKEN_COMMAND", raising=False)
    assert shared_token() is None


def test_shared_token_command_failure_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_SHARED_TOKEN", raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_TOKEN_COMMAND", "false")
    assert shared_token() is None


def test_shared_token_command_empty_output_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_SHARED_TOKEN", raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_TOKEN_COMMAND", "true")
    assert shared_token() is None


def test_producer_capability_prefers_command_and_falls_back_to_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_DISPATCH_PRODUCER_CAPABILITY", "ambient")
    monkeypatch.setenv(
        "AGENT_DISPATCH_PRODUCER_CAPABILITY_COMMAND",
        "fetch capability",
    )
    monkeypatch.setattr(config_mod, "run_token_command", lambda _command: "fetched")
    assert producer_capability() == "fetched"

    monkeypatch.setattr(config_mod, "run_token_command", lambda _command: None)
    assert producer_capability() == "ambient"


def test_config_module_importable() -> None:
    assert config_mod.DEFAULT_PORT == 9847


# -- endpoint discovery (Phase 3 Stage A/B) ---------------------------------


def test_connect_probe_normalizes_wildcard_bind_to_loopback() -> None:
    # A wildcard/unspecified bind (0.0.0.0/::, permitted by
    # check_bind_safety() when a token is configured) is not a dialable
    # *destination* -- connecting to it directly fails regardless of whether
    # anything is listening, so an endpoint advertised on 0.0.0.0 would
    # otherwise be misclassified as stale by rendezvous.resolve() before any
    # later health check even runs (review follow-up on
    # ThomasMichon/copilot-extensions#3066).
    import socket as socket_mod

    listener = socket_mod.socket(socket_mod.AF_INET, socket_mod.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]
    try:
        endpoint = rendezvous.Endpoint(transport="tcp", address=f"0.0.0.0:{port}")
        assert rendezvous.connect_probe(endpoint, timeout=1.0) is True
    finally:
        listener.close()


def test_client_url_discovers_local_endpoint(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_URL", raising=False)
    monkeypatch.setattr("agent_dispatch.netinfo.is_wsl", lambda: False)
    # Treat the advertised endpoint as live (skip the connect probe).
    monkeypatch.setattr(rendezvous, "connect_probe", lambda ep, **k: True)
    run = tmp_path / "run"
    monkeypatch.setenv("AGENT_DISPATCH_RUN_DIR", str(run))
    rendezvous.write_endpoint(run, "tcp", "127.0.0.1:55123")
    assert client_url() == "http://127.0.0.1:55123"


def test_client_url_endpoint_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_URL", raising=False)
    monkeypatch.setattr("agent_dispatch.netinfo.is_wsl", lambda: False)
    monkeypatch.setenv("AGENT_DISPATCH_ENDPOINT", "tcp:127.0.0.1:23456")
    assert client_url() == "http://127.0.0.1:23456"


def test_client_url_no_file_falls_back_to_fixed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_URL", raising=False)
    monkeypatch.setattr("agent_dispatch.netinfo.is_wsl", lambda: False)
    # Empty run dir (from the autouse fixture) -> no discovery -> fixed default.
    assert client_url() == load_config().url


def test_has_live_false_when_routed_endpoint_not_listening(monkeypatch: pytest.MonkeyPatch) -> None:
    # The zdd routing table returns a mid-startup coordinator's URL (live pid, not
    # yet accepting connections). has_live must NOT report live off the routing
    # table alone -- otherwise lazy-start stops waiting and the next client call
    # races the socket bind and gets Connection refused.
    monkeypatch.setattr(config_mod, "_routing_url", lambda: "http://127.0.0.1:59999")
    monkeypatch.setattr(config_mod, "_url_listening", lambda url, **k: False)
    monkeypatch.setattr(config_mod, "_discover_local_endpoint", lambda: None)
    assert config_mod.has_live_local_coordinator() is False


def test_has_live_true_when_routed_endpoint_listening(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_mod, "_routing_url", lambda: "http://127.0.0.1:59999")
    monkeypatch.setattr(config_mod, "_url_listening", lambda url, **k: True)
    monkeypatch.setattr(config_mod, "_health_responsive", lambda url, **k: True)
    assert config_mod.has_live_local_coordinator() is True


def test_has_live_false_when_socket_listening_but_health_unresponsive(monkeypatch: pytest.MonkeyPatch) -> None:
    # Confirmed live incident (ThomasMichon/copilot-extensions#3031): a wedged
    # coordinator kept its socket open and accepting connections for ~9h while
    # never answering a request. A listening socket alone must not count as
    # live -- has_live_local_coordinator needs a real, bounded /health round
    # trip too, or the CLI's lazy-start never notices the wedge and never
    # spawns a replacement.
    monkeypatch.setattr(config_mod, "_routing_url", lambda: "http://127.0.0.1:59999")
    monkeypatch.setattr(config_mod, "_url_listening", lambda url, **k: True)
    monkeypatch.setattr(config_mod, "_health_responsive", lambda url, **k: False)
    monkeypatch.setattr(config_mod, "_discover_local_endpoint", lambda: None)
    assert config_mod.has_live_local_coordinator() is False


def test_has_live_false_when_discovered_endpoint_health_unresponsive(monkeypatch: pytest.MonkeyPatch) -> None:
    # Same wedge scenario, but reached via the legacy discovery ladder rather
    # than the zdd routing table (no routed URL at all).
    monkeypatch.setattr(config_mod, "_routing_url", lambda: None)
    monkeypatch.setattr(
        config_mod,
        "_discover_local_endpoint",
        lambda: rendezvous.Endpoint(transport="tcp", address="127.0.0.1:59999"),
    )
    monkeypatch.setattr(config_mod, "_health_responsive", lambda url, **k: False)
    assert config_mod.has_live_local_coordinator() is False


def test_has_live_false_when_routed_health_fails_even_if_legacy_discovery_healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    # The routing table is authoritative whenever it has an entry: client_url()
    # prefers the routed URL, so falling back to a *different*, healthy legacy
    # endpoint here would report "live" while every real request still goes to
    # the wedged routed generation -- silently defeating this whole check.
    monkeypatch.setattr(config_mod, "_routing_url", lambda: "http://127.0.0.1:59999")
    monkeypatch.setattr(config_mod, "_url_listening", lambda url, **k: True)
    monkeypatch.setattr(config_mod, "_health_responsive", lambda url, **k: False)
    monkeypatch.setattr(
        config_mod,
        "_discover_local_endpoint",
        lambda: rendezvous.Endpoint(transport="tcp", address="127.0.0.1:12345"),
    )
    assert config_mod.has_live_local_coordinator() is False


def test_has_live_true_when_discovered_endpoint_health_responsive(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config_mod, "_routing_url", lambda: None)
    monkeypatch.setattr(
        config_mod,
        "_discover_local_endpoint",
        lambda: rendezvous.Endpoint(transport="tcp", address="127.0.0.1:59999"),
    )
    monkeypatch.setattr(config_mod, "_health_responsive", lambda url, **k: True)
    assert config_mod.has_live_local_coordinator() is True


def test_discovered_endpoint_health_responsive_probes_tcp_as_http(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = {}

    def _fake_health_responsive(url: Any, **_k: Any) -> Any:
        captured["url"] = url
        return True

    monkeypatch.setattr(config_mod, "_health_responsive", _fake_health_responsive)
    endpoint = rendezvous.Endpoint(transport="tcp", address="127.0.0.1:59999")
    assert config_mod._discovered_endpoint_health_responsive(endpoint) is True
    assert captured["url"] == "http://127.0.0.1:59999"


def test_discovered_endpoint_health_responsive_brackets_ipv6(monkeypatch: pytest.MonkeyPatch) -> None:
    # advertise_endpoint() writes a raw "host:port" address; for an IPv6 host
    # that's e.g. "::1:1234" -- Endpoint.tcp_host_port splits it correctly,
    # but the http:// URL still needs brackets around the IPv6 literal or
    # urllib misparses it, permanently misclassifying a live IPv6 incumbent
    # as dead (review follow-up on ThomasMichon/copilot-extensions#3066).
    captured = {}

    def _fake_health_responsive(url: Any, **_k: Any) -> Any:
        captured["url"] = url
        return True

    monkeypatch.setattr(config_mod, "_health_responsive", _fake_health_responsive)
    endpoint = rendezvous.Endpoint(transport="tcp", address="::1:1234")
    assert config_mod._discovered_endpoint_health_responsive(endpoint) is True
    assert captured["url"] == "http://[::1]:1234"


def test_discovered_endpoint_health_responsive_normalizes_wildcard(monkeypatch: pytest.MonkeyPatch) -> None:
    # check_bind_safety() explicitly permits a wildcard/unspecified bind when
    # a token is configured, but neither is a dialable probe destination --
    # normalize to loopback first, same as server._loopback_probe_url() does
    # for the routing-table path (review follow-up on
    # ThomasMichon/copilot-extensions#3066).
    captured = {}

    def _fake_health_responsive(url: Any, **_k: Any) -> Any:
        captured["url"] = url
        return True

    monkeypatch.setattr(config_mod, "_health_responsive", _fake_health_responsive)

    endpoint = rendezvous.Endpoint(transport="tcp", address="0.0.0.0:1234")
    assert config_mod._discovered_endpoint_health_responsive(endpoint) is True
    assert captured["url"] == "http://127.0.0.1:1234"

    endpoint = rendezvous.Endpoint(transport="tcp", address=":::1234")
    assert config_mod._discovered_endpoint_health_responsive(endpoint) is True
    assert captured["url"] == "http://[::1]:1234"


def test_discovered_endpoint_health_responsive_true_for_non_tcp_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    # No plain-HTTP mapping exists for a unix socket / named pipe here -- trust
    # the existing connect-probe-verified liveness for those transports rather
    # than guessing at a URL _health_responsive can't speak to.
    monkeypatch.setattr(
        config_mod,
        "_health_responsive",
        lambda url, **k: (_ for _ in ()).throw(AssertionError("should not be called")),
    )
    endpoint = rendezvous.Endpoint(transport="unix", address="/tmp/agent-dispatch.sock")
    assert config_mod._discovered_endpoint_health_responsive(endpoint) is True


def test_health_responsive_true_on_2xx(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeResponse:
        status = 200

        def __enter__(self: Any) -> Any:
            return self

        def __exit__(self: Any, *exc: Any) -> Any:
            return False

    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *a, **k: _FakeResponse()
    )
    assert config_mod._health_responsive("http://127.0.0.1:59999") is True


def test_health_responsive_false_on_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise(*_a: Any, **_k: Any) -> Any:
        raise TimeoutError("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", _raise)
    assert config_mod._health_responsive("http://127.0.0.1:59999") is False


def test_health_responsive_sends_bearer_token_when_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    # A token-protected coordinator returns 401 to an unauthenticated probe and
    # would otherwise be permanently misclassified as dead, causing every
    # autostarting CLI invocation to attempt an unnecessary recovery against a
    # healthy, already-live coordinator.
    captured: dict[str, Any] = {}

    class _FakeResponse:
        status = 200

        def __enter__(self: Any) -> Any:
            return self

        def __exit__(self: Any, *exc: Any) -> Any:
            return False

    def _fake_urlopen(request: Any, timeout: float | None = None) -> Any:
        captured["auth_header"] = request.get_header("Authorization")
        return _FakeResponse()

    monkeypatch.setattr(config_mod, "client_token", lambda: "s3cr3t")
    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    assert config_mod._health_responsive("http://127.0.0.1:59999") is True
    assert captured["auth_header"] == "Bearer s3cr3t"


def test_health_responsive_omits_auth_header_when_no_token(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class _FakeResponse:
        status = 200

        def __enter__(self: Any) -> Any:
            return self

        def __exit__(self: Any, *exc: Any) -> Any:
            return False

    def _fake_urlopen(request: Any, timeout: float | None = None) -> Any:
        captured["auth_header"] = request.get_header("Authorization")
        return _FakeResponse()

    monkeypatch.setattr(config_mod, "client_token", lambda: None)
    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    assert config_mod._health_responsive("http://127.0.0.1:59999") is True
    assert captured["auth_header"] is None


def test_health_responsive_treats_http_error_as_live(monkeypatch: pytest.MonkeyPatch) -> None:
    # A 401/403 from an *authenticated* endpoint proves a real process
    # answered -- it must count as live, never as dead, or a healthy
    # incumbent started with a different token than the candidate's would be
    # misclassified as dead and its route seized (review follow-up on
    # ThomasMichon/copilot-extensions#3066).
    def _raise_unauthorized(request: Any, timeout: float | None = None) -> Any:
        raise urllib.error.HTTPError(
            "http://127.0.0.1:59999/health", 401, "Unauthorized", hdrs=Message(), fp=None
        )

    monkeypatch.setattr(urllib.request, "urlopen", _raise_unauthorized)
    assert config_mod._health_responsive("http://127.0.0.1:59999") is True


def test_health_responsive_explicit_token_overrides_ambient(monkeypatch: pytest.MonkeyPatch) -> None:
    # A caller with its own known effective token (e.g. serve()'s cfg.token)
    # must be able to probe accurately even when it differs from the ambient
    # AGENT_DISPATCH_TOKEN -- otherwise a token-protected incumbent started
    # with a non-default token is misclassified as dead (review follow-up on
    # ThomasMichon/copilot-extensions#3066).
    captured: dict[str, Any] = {}

    class _FakeResponse:
        status = 200

        def __enter__(self: Any) -> Any:
            return self

        def __exit__(self: Any, *exc: Any) -> Any:
            return False

    def _fake_urlopen(request: Any, timeout: float | None = None) -> Any:
        captured["auth_header"] = request.get_header("Authorization")
        return _FakeResponse()

    monkeypatch.setattr(config_mod, "client_token", lambda: "ambient-token")
    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    assert (
        config_mod._health_responsive(
            "http://127.0.0.1:59999", token="explicit-token"
        )
        is True
    )
    assert "ambient-token" not in captured["auth_header"]
    assert "explicit-token" in captured["auth_header"]


def test_health_responsive_explicit_none_token_falls_back_to_ambient(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class _FakeResponse:
        status = 200

        def __enter__(self: Any) -> Any:
            return self

        def __exit__(self: Any, *exc: Any) -> Any:
            return False

    def _fake_urlopen(request: Any, timeout: float | None = None) -> Any:
        captured["auth_header"] = request.get_header("Authorization")
        return _FakeResponse()

    monkeypatch.setattr(config_mod, "client_token", lambda: "ambient-token")
    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    assert config_mod._health_responsive("http://127.0.0.1:59999") is True
    assert "ambient-token" in captured["auth_header"]


def test_has_live_local_coordinator_passes_token_through_routed_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    monkeypatch.setattr(config_mod, "_routing_url", lambda: "http://127.0.0.1:59999")
    monkeypatch.setattr(config_mod, "_url_listening", lambda _url: True)

    def _fake_health_responsive(url: Any, *, timeout: float = 3.0, token: str | None = None) -> Any:
        captured["token"] = token
        return True

    monkeypatch.setattr(config_mod, "_health_responsive", _fake_health_responsive)
    assert config_mod.has_live_local_coordinator(token="explicit-token") is True
    assert captured["token"] == "explicit-token"


def test_client_url_wsl_uses_discovered_port_when_opted_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_URL", raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_WSL_WINDOWS_CLIENT", "1")
    monkeypatch.setattr("agent_dispatch.netinfo.is_wsl", lambda: True)
    monkeypatch.setattr(
        "agent_dispatch.netinfo.resolve_wsl_client_url",
        lambda port: f"http://172.19.240.1:{port}",
    )
    # A discovered port (here via the endpoint override) flows into the WSL URL.
    monkeypatch.setenv("AGENT_DISPATCH_ENDPOINT", "tcp:127.0.0.1:51000")
    assert client_url() == "http://172.19.240.1:51000"



# -- shared/elected coordinator resolution (cross-machine dispatch) ----------


def test_shared_url_unset_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("AGENT_DISPATCH_SHARED_URL", raising=False)
    assert config_mod.shared_url() is None


def test_shared_url_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_URL", "https://coordinator.example/dispatch")
    assert config_mod.shared_url() == "https://coordinator.example/dispatch"


def test_shared_token_is_independent_of_local_token(monkeypatch: pytest.MonkeyPatch) -> None:
    # The shared bearer does NOT fall back to AGENT_DISPATCH_TOKEN -- the two
    # coordinators authenticate separately.
    monkeypatch.setenv("AGENT_DISPATCH_TOKEN", "local-secret")
    monkeypatch.delenv("AGENT_DISPATCH_SHARED_TOKEN", raising=False)
    assert config_mod.shared_token() is None
    monkeypatch.setenv("AGENT_DISPATCH_SHARED_TOKEN", "shared-secret")
    assert config_mod.shared_token() == "shared-secret"
