"""Unit tests for cold post-create refresh-hint recovery & inventory resilience (#16687)."""

from __future__ import annotations

import json
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from agent_pull_requests.master_federation import (
    SCHEMA,
    MasterClient,
    MasterConfig,
    MasterUnavailableError,
)
from agent_pull_requests.refresh_hints import REFRESH_HINT_PROTOCOL
from agent_pull_requests.repository_contract import PROTOCOL as REPOSITORY_PROTOCOL


def _sample_facts(
    number: int, *, head_sha: str = "b" * 40, merged: bool = False,
) -> dict[str, Any]:
    return {
        "provider": "github",
        "pr_state": "closed" if merged else "open",
        "merged": merged,
        "head_sha": head_sha,
        "base_ref": "dev",
        "base_sha": "a" * 40,
        "mergeable": True,
        "checks_state": "success",
        "title": f"PR #{number}",
        "draft": False,
        "reviews": [],
        "reviews_complete": True,
        "updated_at": "2026-12-17T10:00:00Z",
    }


class _ColdMasterServer:
    """In-memory master HTTP server simulating cold post-create misses & refresh-hint recovery."""

    def __init__(self, *, advertise_refresh_hint: bool = True) -> None:
        self.now = 1_700_000_000
        self.repo = "owner/sample"
        self.target = "sample-repo"
        self.namespace = "ns-1"
        self.repo_key = "2" * 64
        self.advertise_refresh_hint = advertise_refresh_hint
        self.query_responses: list[dict[str, Any]] = []
        self.hints_received: list[int] = []
        self.hint_status = 202

        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def _send(self, code: int, body: dict[str, Any]) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if self.path == f"/v1/repositories/{owner.target}/capabilities":
                    cap: dict[str, Any] = {
                        "protocol": REPOSITORY_PROTOCOL,
                        "namespace": owner.namespace,
                        "repository_key": owner.repo_key,
                        "target": owner.target,
                        "identity": {
                            "provider": "github",
                            "endpoint": "https://api.github.com",
                            "repo": owner.repo,
                        },
                    }
                    if owner.advertise_refresh_hint:
                        cap["refresh_hint"] = {
                            "supported": True,
                            "protocol": REFRESH_HINT_PROTOCOL,
                            "versions": [1],
                        }
                    elif owner.advertise_refresh_hint is False:
                        cap["refresh_hint"] = {
                            "supported": False,
                            "protocol": REFRESH_HINT_PROTOCOL,
                            "versions": [1],
                        }
                    self._send(200, cap)
                    return
                self._send(404, {"error": "not_found"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path == f"/v1/repositories/{owner.target}/refresh-hint":
                    num = int(body["request"]["number"])
                    owner.hints_received.append(num)
                    if owner.hint_status != 202:
                        self._send(owner.hint_status, {"error": "refresh_hint_queue_full"})
                        return
                    self._send(202, {
                        "protocol": REPOSITORY_PROTOCOL,
                        "namespace": owner.namespace,
                        "repository_key": owner.repo_key,
                        "target": owner.target,
                        "result": {
                            "accepted": True,
                            "coalesced": False,
                            "number": num,
                            "pending": 1,
                        },
                    })
                    return
                if self.path == f"/v1/repositories/{owner.target}/query":
                    result = owner.query_responses.pop(0) if owner.query_responses else {}
                    self._send(200, {
                        "protocol": REPOSITORY_PROTOCOL,
                        "namespace": owner.namespace,
                        "repository_key": owner.repo_key,
                        "target": owner.target,
                        "result": result,
                    })
                    return
                self._send(404, {"error": "not_found"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        raw_host, raw_port = self._server.server_address[:2]
        host = raw_host.decode("ascii") if isinstance(raw_host, bytes) else str(raw_host)
        return f"http://{host}:{int(raw_port)}"

    def query_payload(
        self,
        *,
        inventory_outcome: str = "complete",
        inventory_observed_at: int | None = None,
        pulls: list[dict[str, Any]],
    ) -> dict[str, Any]:
        return {
            "now": self.now,
            "cursor": 7,
            "identity": {
                "provider": "github",
                "endpoint": "https://api.github.com",
                "repo": self.repo,
            },
            "inventory": {
                "outcome": inventory_outcome,
                "observed_at": (
                    self.now if inventory_observed_at is None else inventory_observed_at
                ),
            },
            "pulls": pulls,
        }

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


@pytest.mark.parametrize("cold_pulls,inventory_outcome", [
    ([], "complete"),
    ([{"number": 99, "facts": None, "observed_at": 1_700_000_000, "error": ""}], "complete"),
    (
        [{
            "number": 99,
            "facts": None,
            "observed_at": 1_700_000_000,
            "error": "snapshot_unavailable",
        }],
        "complete",
    ),
    ([], "unavailable"),
])
def test_cold_post_create_triggers_refresh_hint_and_recovers(
    cold_pulls: list[dict[str, Any]], inventory_outcome: str,
) -> None:
    server = _ColdMasterServer(advertise_refresh_hint=True)
    sleeps: list[float] = []
    try:
        fresh_pull = {
            "number": 99,
            "facts": _sample_facts(99),
            "observed_at": server.now,
            "error": "",
        }
        server.query_responses = [
            server.query_payload(inventory_outcome=inventory_outcome, pulls=cold_pulls),
            server.query_payload(inventory_outcome="complete", pulls=[fresh_pull]),
        ]
        client = MasterClient(
            MasterConfig(url=server.url, targets={"owner/sample": "sample-repo"}),
            clock=lambda: float(server.now),
            sleep=sleeps.append,
            cold_retry_delays=(0.25, 0.5),
        )
        snap, status = client.fetch_pr("owner/sample", 99)
        assert snap.head_sha == "b" * 40
        assert status["number"] == 99
        assert server.hints_received == [99]
        assert sleeps == [0.25]
    finally:
        server.close()


def test_transient_inventory_incomplete_serves_fresh_single_pr_snapshot() -> None:
    server = _ColdMasterServer(advertise_refresh_hint=True)
    try:
        fresh_pull = {
            "number": 42,
            "facts": _sample_facts(42),
            "observed_at": server.now,
            "error": "",
        }
        server.query_responses = [
            server.query_payload(
                inventory_outcome="unavailable",
                inventory_observed_at=server.now - 3600,
                pulls=[fresh_pull],
            ),
        ]
        cfg = MasterConfig(
            url=server.url, max_age_seconds=600, targets={"owner/sample": "sample-repo"},
        )
        client = MasterClient(
            cfg,
            clock=lambda: float(server.now),
            sleep=lambda _s: None,
        )
        snap, status = client.fetch_pr("owner/sample", 42)
        assert snap.head_sha == "b" * 40
        assert status["inventoryOutcome"] == "unavailable"
        assert server.hints_received == []
    finally:
        server.close()


def test_exhausted_cold_recovery_fails_closed_with_retryable_diagnostics() -> None:
    server = _ColdMasterServer(advertise_refresh_hint=True)
    try:
        cold = server.query_payload(inventory_outcome="unavailable", pulls=[])
        server.query_responses = [cold, cold, cold]
        client = MasterClient(
            MasterConfig(url=server.url, targets={"owner/sample": "sample-repo"}),
            clock=lambda: float(server.now),
            sleep=lambda _s: None,
            cold_retry_delays=(0.1, 0.2),
        )
        with pytest.raises(MasterUnavailableError) as exc_info:
            client.fetch_pr("owner/sample", 99)
        assert exc_info.value.code == "master_inventory_incomplete"
        assert exc_info.value.retryable is True
        assert exc_info.value.refresh_hint_sent is True
        assert server.hints_received == [99]
    finally:
        server.close()


def test_legacy_master_without_refresh_hint_fails_closed_without_hint_post() -> None:
    server = _ColdMasterServer(advertise_refresh_hint=False)
    try:
        server.query_responses = [server.query_payload(inventory_outcome="complete", pulls=[])]
        client = MasterClient(
            MasterConfig(url=server.url, targets={"owner/sample": "sample-repo"}),
            clock=lambda: float(server.now),
            sleep=lambda _s: None,
        )
        with pytest.raises(MasterUnavailableError) as exc_info:
            client.fetch_pr("owner/sample", 99)
        assert exc_info.value.code == "master_pr_not_found"
        assert exc_info.value.retryable is True
        assert exc_info.value.refresh_hint_sent is False
        assert server.hints_received == []
    finally:
        server.close()


def test_recovery_budget_starts_before_hint_and_stops_after_sleep_exhaustion() -> None:
    from agent_pull_requests.master_cold_recovery import fetch_with_cold_recovery

    fake_now = [100.0]
    hint_deadlines: list[float | None] = []
    fetch_deadlines: list[float | None] = []

    def _fetch(dl: float | None) -> str:
        fetch_deadlines.append(dl)
        raise MasterUnavailableError("master_pr_not_found", "owner/sample#99", retryable=True)

    def _hint(dl: float | None) -> None:
        hint_deadlines.append(dl)
        fake_now[0] += 4.0  # Slow hint exhausts the entire 4.0s budget.

    def _sleep(sec: float) -> None:
        fake_now[0] += sec

    with pytest.raises(MasterUnavailableError) as exc_info:
        fetch_with_cold_recovery(
            fetch_once=_fetch,
            send_hint=_hint,
            refresh_hint_supported=True,
            retry_delays=(0.5, 1.0),
            timeout_seconds=15.0,
            monotonic=lambda: fake_now[0],
            sleep=_sleep,
            error_type=MasterUnavailableError,
            make_error=lambda code, detail, retryable, sent: MasterUnavailableError(
                code, detail, retryable=retryable, refresh_hint_sent=sent,
            ),
        )
    assert exc_info.value.retryable is True
    assert exc_info.value.refresh_hint_sent is True
    assert hint_deadlines == [104.0]
    assert fetch_deadlines == [None]


def test_short_timeout_reserves_query_budget_and_non_cold_retry_preserves_hint_sent() -> None:
    from agent_pull_requests.master_cold_recovery import fetch_with_cold_recovery

    # 1. With timeout_seconds=0.5 (budget=0.2s), backoff takes <= half so a query still runs.
    fake_now = [10.0]
    calls = [0]

    def _short_fetch(_dl: float | None) -> str:
        calls[0] += 1
        if calls[0] == 1:
            raise MasterUnavailableError("master_pr_not_found", "owner/sample#1", retryable=True)
        return "recovered"

    assert (
        fetch_with_cold_recovery(
            fetch_once=_short_fetch,
            send_hint=lambda _dl: None,
            refresh_hint_supported=True,
            retry_delays=(0.5,),
            timeout_seconds=0.5,
            monotonic=lambda: fake_now[0],
            sleep=lambda s: fake_now.__setitem__(0, fake_now[0] + s),
            error_type=MasterUnavailableError,
            make_error=lambda c, d, r, s: MasterUnavailableError(
                c, d, retryable=r, refresh_hint_sent=s,
            ),
        )
        == "recovered"
    )
    assert calls[0] == 2

    # 2. Non-cold retry error (e.g. master_unreachable) preserves refresh_hint_sent=True.
    retry_calls = [0]

    def _non_cold(_dl: float | None) -> str:
        retry_calls[0] += 1
        if retry_calls[0] == 1:
            raise MasterUnavailableError("master_pr_not_found", "owner/sample#1", retryable=True)
        raise MasterUnavailableError("master_unreachable", "connection reset", retryable=False)

    with pytest.raises(MasterUnavailableError) as exc_info:
        fetch_with_cold_recovery(
            fetch_once=_non_cold,
            send_hint=lambda _dl: None,
            refresh_hint_supported=True,
            retry_delays=(0.1,),
            timeout_seconds=15.0,
            monotonic=lambda: 10.0,
            sleep=lambda _s: None,
            error_type=MasterUnavailableError,
            make_error=lambda c, d, r, s: MasterUnavailableError(
                c, d, retryable=r, refresh_hint_sent=s,
            ),
        )
    assert exc_info.value.code == "master_unreachable"
    assert exc_info.value.retryable is False
    assert exc_info.value.refresh_hint_sent is True


@pytest.mark.parametrize("verb", ["status", "wait"])
@pytest.mark.parametrize(
    ("timeout_at", "attempts", "error", "hint_sent"),
    [
        (None, ["query", "refresh-hint", "query", "query"], "master_inventory_incomplete", True),
        ("initial-query", ["query"], "master_timeout", False),
        ("refresh-hint", ["query", "refresh-hint"], "master_inventory_incomplete", False),
        ("recovery-query", ["query", "refresh-hint", "query"], "master_timeout", True),
    ],
)
def test_cli_status_and_wait_json_surface_exhausted_recovery_diagnostics(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    verb: str,
    timeout_at: str | None,
    attempts: list[str],
    error: str,
    hint_sent: bool,
) -> None:
    from agent_pull_requests import standalone_cli
    from agent_pull_requests.__main__ import build_parser

    server = _ColdMasterServer(advertise_refresh_hint=True)
    incomplete_resp: dict[str, Any] = {
        "now": server.now,
        "cursor": 1,
        "identity": {
            "provider": "github",
            "endpoint": "https://api.github.com",
            "repo": server.repo,
        },
        "inventory": {"outcome": "incomplete", "observed_at": server.now},
        "pulls": [],
    }
    server.query_responses = [incomplete_resp] * 3
    try:
        cfg_path = tmp_path / "master.json"
        cfg_path.write_text(
            json.dumps({
                "schema": SCHEMA,
                "version": 1,
                "url": server.url,
                "targets": {"owner/sample": server.target},
            }),
            encoding="utf-8",
        )
        state_dir = tmp_path / "state"
        state_dir.mkdir()
        monkeypatch.setattr("time.time", lambda: float(server.now))
        monkeypatch.setattr("time.sleep", lambda _s: None)
        original_opener = MasterClient._opener
        requests: list[str] = []

        def _opener(client: MasterClient, config: MasterConfig | None = None) -> Any:
            opener = original_opener(client, config)
            original_open = opener.open

            def _open(request: Any, **kwargs: Any) -> Any:
                operation = request.selector.rsplit("/", 1)[-1]
                if operation in {"query", "refresh-hint"}:
                    stage = operation
                    if operation == "query":
                        stage = "recovery-query" if requests else "initial-query"
                    requests.append(operation)
                    if stage == timeout_at:
                        raise urllib.error.URLError(TimeoutError("timed out"))
                return original_open(request, **kwargs)

            monkeypatch.setattr(opener, "open", _open)
            return opener

        monkeypatch.setattr(MasterClient, "_opener", _opener)
        args = build_parser().parse_args([
            verb, "--repo", "owner/sample", "--number", "99",
            "--master-config", str(cfg_path), "--json",
        ])
        run = standalone_cli.run_status if verb == "status" else standalone_cli.run_wait
        assert run(args, state_root=state_dir) == 1
        payload = json.loads(capsys.readouterr().out)
        assert payload["error"].split(":", 1)[0] == error
        assert payload["retryable"] is True
        assert payload["refresh_hint_sent"] is hint_sent
        assert payload["repo"] == "owner/sample"
        assert payload["number"] == 99
        assert requests == attempts
    finally:
        server.close()
