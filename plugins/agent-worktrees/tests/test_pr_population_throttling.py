"""Strictly typed tests for demand-aware label skipping, HTTP-200 Retry-After, and v1/v2 wire contracts."""

from __future__ import annotations

import json
import subprocess
import sys
import time
from email.utils import formatdate
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pr_filters import Expression

from agent_worktrees import pr_population_cli
from agent_worktrees.providers import observation_population as pop
from agent_worktrees.providers.observation_credentials import CredentialSource, ObservationCredential

REPO = "Project/repository"
ENDPOINT = "https://dev.azure.com/example"
USER = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"


def _expr(where: dict[str, Any] | None = None) -> Expression:
    return Expression.parse({
        "protocol": "agent-pull-requests.filters/v1",
        "where": where or {"repo": [REPO]},
    })


def _cred(calls: list[str]) -> CredentialSource:
    def acquire() -> ObservationCredential:
        calls.append("credential")
        return SimpleNamespace(
            token="synthetic-" + str(len(calls)),
            expires_at=time.time() + 60,
            forge=SimpleNamespace(
                provider="azure-devops",
                api_base=ENDPOINT,
                repository=REPO,
                permission="observe",
                authentication="bearer",
            ),
        )

    return acquire


def _row(number: int = 7) -> dict[str, Any]:
    return {
        "pullRequestId": number,
        "status": "active",
        "repository": {"name": "repository", "project": {"name": "Project"}},
        "createdBy": {"id": USER},
        "reviewers": [{"id": OTHER}],
        "creationDate": "2026-01-01T00:00:00Z",
        "isDraft": False,
    }


def _http(
    status: int,
    body: object,
    *,
    headers: list[tuple[str, str]] | None = None,
    prefix: str = "",
    eol: str = "\r\n",
) -> tuple[str, str]:
    raw_body = body if isinstance(body, str) else json.dumps(body)
    lines = [f"HTTP/1.1 {status} Status"]
    for key, val in headers or ():
        lines.append(f"{key}: {val}")
    return prefix + eol.join(lines) + (eol * 2), raw_body


def _reply(argv: list[str], item: tuple[str, str], *, returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    hdr, body = item
    if "--dump-header" in argv:
        Path(argv[argv.index("--dump-header") + 1]).write_text(hdr, encoding="latin-1")
    return subprocess.CompletedProcess(argv, returncode, body, stderr)


def test_demand_aware_labels_skip_label_requests_when_tags_not_referenced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_urls: list[str] = []
    replies = iter([
        _http(200, {"count": 2, "value": [_row(7), _row(8)]}),
        _http(200, {"count": 0, "value": []}),
    ])

    def fake_cli(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_urls.append(argv[argv.index("--url") + 1])
        return _reply(argv, next(replies))

    monkeypatch.setattr(pop, "run_cli", fake_cli)
    calls: list[str] = []
    result = pop.population(
        "azure-devops",
        REPO,
        api_base=ENDPOINT,
        expression=_expr({"from": {"users": [USER]}}),
        credential_source=_cred(calls),
        result_version=2,
    )
    assert result["version"] == 2
    assert result["outcome"] == "complete" and result["error"] == ""
    assert result["retry_after_seconds"] is None
    assert len(calls) == 2 and all("/labels" not in url for url in seen_urls)
    assert all(pull["facts"]["tags"] is None for pull in result["pulls"])


def test_http_200_retry_after_consumes_page_and_stops_further_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_urls: list[str] = []
    replies = iter([
        _http(200, {"count": 1, "value": [_row(7)]}, headers=[("Retry-After", "45")]),
    ])

    def fake_cli(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen_urls.append(argv[argv.index("--url") + 1])
        return _reply(argv, next(replies))

    monkeypatch.setattr(pop, "run_cli", fake_cli)
    calls: list[str] = []
    result = pop.population(
        "azure-devops",
        REPO,
        api_base=ENDPOINT,
        expression=_expr({"from": {"users": [USER]}}),
        credential_source=_cred(calls),
        result_version=2,
    )
    # Non-empty page means discovery is incomplete -> partial + rate_limited, and zero extra calls.
    assert result["outcome"] == "partial" and result["error"] == "rate_limited"
    assert result["retry_after_seconds"] == 45
    assert [pull["number"] for pull in result["pulls"]] == [7]
    assert len(calls) == 1 and len(seen_urls) == 1


def test_http_200_retry_after_on_final_empty_page_still_surfaces_cooldown_and_completes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    future_http_date = formatdate(time.time() + 120, usegmt=True)
    replies = iter([
        _http(200, {"count": 1, "value": [_row(7)]}),
        _http(
            200,
            {"count": 0, "value": []},
            headers=[("Retry-After", future_http_date), ("Retry-After", "30")],
            prefix="HTTP/1.1 200 Connection established\r\n\r\nHTTP/1.1 100 Continue\r\n\r\n",
        ),
    ])

    def fake_cli(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return _reply(argv, next(replies))

    monkeypatch.setattr(pop, "run_cli", fake_cli)
    calls: list[str] = []
    result = pop.population(
        "azure-devops",
        REPO,
        api_base=ENDPOINT,
        expression=_expr({"from": {"users": [USER]}}),
        credential_source=_cred(calls),
        result_version=2,
    )
    assert result["outcome"] == "complete" and result["error"] == ""
    assert isinstance(result["retry_after_seconds"], int)
    assert 110 <= result["retry_after_seconds"] <= 125


@pytest.mark.parametrize(("status", "header", "expected"), [
    (429, [("Retry-After", "90")], 90),
    (503, [], 60),
    (429, [("Retry-After", "not-a-date")], 60),
    (429, [("Retry-After", "200000")], 86400),
    (429, [("Retry-After", "0" * 10 + "9" * 5000)], 86400),
])
def test_429_and_503_enforce_retry_after_and_stop_immediately(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    header: list[tuple[str, str]],
    expected: int,
) -> None:
    replies = iter([_http(status, {"message": "throttled"}, headers=header, eol="\n")])

    def fake_cli(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return _reply(argv, next(replies))

    monkeypatch.setattr(pop, "run_cli", fake_cli)
    calls: list[str] = []
    result = pop.population(
        "azure-devops",
        REPO,
        api_base=ENDPOINT,
        expression=_expr({"from": {"users": [USER]}}),
        credential_source=_cred(calls),
        result_version=2,
    )
    assert result["outcome"] == "unavailable" and result["error"] == "rate_limited"
    assert result["retry_after_seconds"] == expected
    assert len(calls) == 1


def test_retry_after_preserved_on_malformed_body_and_v1_omits_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_cli(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return _reply(argv, _http(200, "not-valid-json", headers=[("Retry-After", "75")]))

    monkeypatch.setattr(pop, "run_cli", fake_cli)
    v2 = pop.population(
        "azure-devops",
        REPO,
        api_base=ENDPOINT,
        expression=_expr(),
        credential_source=_cred([]),
        result_version=2,
    )
    assert v2["outcome"] == "unavailable" and v2["retry_after_seconds"] == 75

    v1 = pop.population(
        "azure-devops",
        REPO,
        api_base=ENDPOINT,
        expression=_expr(),
        credential_source=_cred([]),
        result_version=1,
    )
    assert v1["version"] == 1 and "retry_after_seconds" not in v1


def test_curl_transfer_error_and_non_utf8_body_still_preserve_retry_after_header(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def truncated_429(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return _reply(
            argv, _http(429, '{"truncated', headers=[("Retry-After", "90")]),
            returncode=18, stderr="partial file",
        )

    monkeypatch.setattr(pop, "run_cli", truncated_429)
    res_429 = pop.population(
        "azure-devops", REPO, api_base=ENDPOINT, expression=_expr(),
        credential_source=_cred([]), result_version=2,
    )
    assert res_429["outcome"] == "unavailable" and res_429["error"] == "rate_limited"
    assert res_429["retry_after_seconds"] == 90

    # Real bounded_read_cli path: child writes valid 429 Retry-After to --dump-header
    # while emitting non-UTF-8 bytes to stdout (causing run_bounded to return empty stdout).
    from agent_worktrees.providers.base import run_cli as real_run_cli

    helper = tmp_path / "fake_curl.py"
    helper.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "hdr = sys.argv[sys.argv.index('--dump-header') + 1]\n"
        "Path(hdr).write_text('HTTP/1.1 429 Too Many Requests\\r\\nRetry-After: 88\\r\\n\\r\\n', encoding='latin-1')\n"
        "sys.stdout.buffer.write(b'\\xff\\xfe\\xfd' * 100)\n"
        "sys.stdout.buffer.flush()\n",
        encoding="utf-8",
    )

    def invoke_real_bounded(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return real_run_cli([sys.executable, str(helper), *argv[1:]], **kwargs)

    monkeypatch.setattr(pop, "run_cli", invoke_real_bounded)
    res_non_utf8 = pop.population(
        "azure-devops", REPO, api_base=ENDPOINT, expression=_expr(),
        credential_source=_cred([]), result_version=2,
    )
    assert res_non_utf8["outcome"] == "unavailable" and res_non_utf8["error"] == "rate_limited"
    assert res_non_utf8["retry_after_seconds"] == 88


def test_contract_advertises_result_versions_and_cli_accepts_result_version_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    assert pop.contract()["result_versions"] == [1, 2, 3]
    config = tmp_path / "native.json"
    config.write_text(
        json.dumps({"repos": {"target": {"pr": {
            "provider": "azure-devops", "api_base": ENDPOINT, "repository": REPO,
        }}}}),
        encoding="utf-8",
    )
    filters = tmp_path / "filter.json"
    filters.write_text(_expr({"from": {"users": [USER]}}).canonical, encoding="utf-8")

    from agent_worktrees import pr_credential_command

    monkeypatch.setattr(pr_credential_command, "command_source", lambda *_a, **_kw: _cred([]))
    monkeypatch.setattr(
        pop,
        "run_cli",
        lambda argv, **_kw: _reply(
            argv, _http(200, {"count": 0, "value": []}, headers=[("Retry-After", "15")]),
        ),
    )
    rc = pr_population_cli.dispatch([
        REPO, "--config", str(config), "--filter-file", str(filters),
        "--credential-command", json.dumps([sys.executable]),
        "--result-version", "2", "--json",
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["version"] == 2 and payload["retry_after_seconds"] == 15
