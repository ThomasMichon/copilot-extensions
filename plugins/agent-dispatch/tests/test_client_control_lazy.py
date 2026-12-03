"""The control bearer is resolved only when a request actually needs it."""

from __future__ import annotations

import argparse
import functools
import json
import sys
import threading
from pathlib import Path

import httpx
import pytest

from agent_dispatch import __main__ as core
from agent_dispatch import config, producers_cli
from agent_dispatch.client import DispatchClient
from agent_dispatch.client_control import control_token_source


@pytest.fixture
def fetches(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Count control-token command runs through the real resolution path."""
    calls: list[str] = []

    def fetch(command: str) -> str:
        calls.append(command)
        return "fetched-control"

    for name in ("URL", "TOKEN", "CONTROL_TOKEN", "SHARED_URL", "FAILOVER_MACHINE"):
        monkeypatch.delenv("AGENT_DISPATCH_" + name, raising=False)
    monkeypatch.setenv("AGENT_DISPATCH_NO_AUTOSTART", "1")
    monkeypatch.setenv("AGENT_DISPATCH_CONTROL_TOKEN_COMMAND", "fetch-control-token")
    monkeypatch.setattr(config, "run_token_command", fetch)
    monkeypatch.setattr(config, "_routing_url", lambda: "http://127.0.0.1:19847")
    return calls


def _coordinator(requests: list[httpx.Request]) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/acquire"):
            body = json.loads(request.content)
            return httpx.Response(
                200, json={"granted": True, "lease": {"holder": body["holder"]}}
            )
        if request.url.path == "/tasks":
            return httpx.Response(200, json={"id": "t-1", **json.loads(request.content)})
        return httpx.Response(404, json={"detail": "unexpected route"})

    return httpx.MockTransport(handle)


def test_emitter_tick_never_runs_the_control_token_command(
    fetches: list[str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A fresh ``emitter tick`` only acquires its lease and creates tasks --
    neither needs control authority, so it must not pay for a credential
    fetch on every tick."""
    requests: list[httpx.Request] = []
    monkeypatch.setattr(
        core, "DispatchClient",
        functools.partial(DispatchClient, transport=_coordinator(requests)),
    )
    command = [sys.executable, "-c", "print('[{\"title\": \"t\", \"dedup_key\": \"k\"}]')"]
    spec = tmp_path / "emitter.json"
    spec.write_text(json.dumps({
        "id": "lazy", "command": command, "interval_seconds": 60, "task_output": "json",
    }))
    args = core.build_parser().parse_args(["emitter", "tick", str(spec), "--holder", "h"])

    assert producers_cli._cmd_emitter(args) == 0

    assert json.loads(capsys.readouterr().out)["created"][0]["id"] == "t-1"
    assert [r.url.path for r in requests] == ["/schedule-leases/emitter:lazy/acquire", "/tasks"]
    assert fetches == []


def test_control_token_is_fetched_once_on_first_control_call(fetches: list[str]) -> None:
    with core._client(core.build_parser().parse_args(["list"]), ensure=False) as client:
        assert fetches == []
        assert client._control_headers()["Authorization"].endswith("fetched-control")
        assert client._control_token == "fetched-control"
    assert fetches == ["fetch-control-token"]


def test_concurrent_first_control_calls_share_one_fetch() -> None:
    started, release = threading.Event(), threading.Event()
    calls: list[int] = []

    def slow_fetch() -> str:
        calls.append(1)
        started.set()
        release.wait(5)
        return "ctl"

    client = DispatchClient("http://127.0.0.1:1", control_token=slow_fetch)
    results: list[str | None] = []
    threads = [threading.Thread(target=lambda: results.append(client._control_token))
               for _ in range(4)]
    for thread in threads:
        thread.start()
    started.wait(5)
    release.set()
    for thread in threads:
        thread.join(5)
    client.close()
    assert results == ["ctl"] * 4
    assert calls == [1]


def test_deferred_control_source_still_excludes_task_credentials() -> None:
    def never() -> str:
        pytest.fail("exclusivity check resolved the control token")

    with pytest.raises(ValueError, match="exclusive pinned HTTP client"):
        DispatchClient("http://127.0.0.1:1", control_token=never, task_token="task")


@pytest.mark.parametrize(
    ("direct", "command", "deferred"),
    [("direct-token", "fetch", False), (None, "fetch", True), (None, None, False)],
)
def test_only_a_configured_fetch_command_is_deferred(
    monkeypatch: pytest.MonkeyPatch, direct: str | None, command: str | None, deferred: bool,
) -> None:
    """Direct or absent credentials cost nothing, so callers keep seeing a
    resolved value; only the command fetch moves to first control use."""
    for shared, prefix in ((False, "AGENT_DISPATCH_"), (True, "AGENT_DISPATCH_SHARED_")):
        for name, value in (("CONTROL_TOKEN", direct), ("CONTROL_TOKEN_COMMAND", command)):
            if value is None:
                monkeypatch.delenv(prefix + name, raising=False)
            else:
                monkeypatch.setenv(prefix + name, value)

        def resolve() -> str:
            return "resolved"

        source = control_token_source(argparse.Namespace(), resolve, shared=shared)
        assert (source is resolve) is deferred
        assert deferred or source == "resolved"
        explicit = argparse.Namespace(control_token="explicit")
        assert control_token_source(explicit, resolve, shared=shared) == "explicit"
