from __future__ import annotations

from typing import Any

import httpx
import pytest

from agent_index import client


def test_clusters_omits_unspecified_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class FakeResponse:
        content = b"{}"

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {}

    class FakeHttpClient:
        def __init__(
            self,
            *,
            timeout: float,
            trust_env: bool,
            follow_redirects: bool,
        ) -> None:
            captured["timeout"] = timeout
            captured["trust_env"] = trust_env
            captured["follow_redirects"] = follow_redirects

        def __enter__(self) -> FakeHttpClient:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def request(
            self,
            method: str,
            url: str,
            *,
            json: dict[str, Any] | None,
            params: dict[str, Any] | None,
            headers: dict[str, str],
        ) -> FakeResponse:
            captured.update(
                method=method,
                url=url,
                json=json,
                params=params,
                headers=headers,
            )
            return FakeResponse()

    monkeypatch.setattr(httpx, "Client", FakeHttpClient)

    api = client.AgentIndexClient(
        "http://indexer",
        instance_token="instance",
        transaction_token="transaction",
    )
    api.clusters(
        source=None,
        bucket=None,
        model=None,
        exact_dupes_only=False,
        limit=50,
    )

    assert captured["params"] == {
        "exact_dupes_only": False,
        "limit": 50,
    }
    assert captured["trust_env"] is True
    assert captured["follow_redirects"] is False
    assert captured["headers"]["X-Agent-Index-Installation-Id"] == ""
    assert captured["headers"]["X-Agent-Index-Instance-Token"] == "instance"
    assert captured["headers"]["X-Agent-Index-Transaction-Token"] == "transaction"

    api.promote()
    assert captured["method"] == "POST"
    assert captured["url"] == "http://indexer/promote"
