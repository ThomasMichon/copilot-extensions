"""Compatibility refusal never activates, replays or presents provider diagnostics."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from agent_vault import cli
from agent_vault.cache_observation_contract import describe, empty_snapshot, supported, valid_snapshot

if TYPE_CHECKING:
    from test_cache_maintenance_client import configure, native_transport
    from test_cache_targets import selected as selected
else:
    from .test_cache_maintenance_client import configure, native_transport
    from .test_cache_targets import selected as selected

RECEIVER = "1" * 32


@pytest.mark.parametrize("failure", [
    "old-provider", "boolean-version", "wrong-effects", "rollback",
    "lost-reply", "injected-output", "malformed-snapshot",
])
def test_real_cli_refuses_unsupported_or_changed_peers_without_fallback(
    selected: Any, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], failure: str,
) -> None:
    repository = configure(selected, monkeypatch, entries=False)
    calls = []

    def respond(request: dict[str, Any]) -> dict[str, Any] | None:
        calls.append(request["action"])
        if request["action"] == "ping":
            assert request["health_only"] is True
            metadata = describe(RECEIVER)
            if failure == "old-provider":
                return {"ok": True, "accepting_work": True}
            if failure == "boolean-version":
                metadata["version"] = True
            if failure == "wrong-effects":
                metadata["protected_state_effects"] = "maintenance"
            return {"ok": True, "accepting_work": True, "cache_observation": metadata}
        assert request["expected_receiver"] == RECEIVER
        if failure == "lost-reply":
            return None
        response: dict[str, Any] = {
            "ok": True, "contract": "agent-vault.cache-observation", "version": 1,
            "owner": "selected-service", "receiver": RECEIVER, "snapshot": empty_snapshot(0),
        }
        if failure == "rollback":
            response["receiver"] = "2" * 32
        elif failure == "injected-output":
            response["private-diagnostic"] = "fixture-secret"
        else:
            response["snapshot"]["primary"]["state"] = ["fixture-secret"]
        return response

    native_transport(monkeypatch, respond)
    assert cli.main(["--configuration-root", str(repository), "cache-inspect", "--json"]) == 1
    assert calls == (
        ["ping"] if failure in ("old-provider", "boolean-version", "wrong-effects")
        else ["ping", "cache-observation"]
    )
    output = capsys.readouterr()
    assert not output.out
    assert "fixture-secret" not in output.err


def test_partial_results_remain_useful_without_claiming_qualification(
    selected: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
) -> None:
    repository = configure(selected, monkeypatch, entries=False)

    def respond(request: dict[str, Any]) -> dict[str, Any]:
        if request["action"] == "ping":
            return {"ok": True, "accepting_work": True, "cache_observation": describe(RECEIVER)}
        return {
            "ok": True, "contract": "agent-vault.cache-observation", "version": 1,
            "owner": "selected-service", "receiver": RECEIVER, "snapshot": empty_snapshot(0, "missing"),
        }

    native_transport(monkeypatch, respond)
    assert cli.main(["--configuration-root", str(repository), "cache-inspect", "--json"]) == 2
    output = json.loads(capsys.readouterr().out)
    assert output["snapshot"]["state"] == "missing" and output["snapshot"]["complete"] is False
    assert "_transport" not in output


def test_strict_contract_rejects_boolean_advertisement_and_unknown_is_not_false() -> None:
    metadata = describe(RECEIVER)
    metadata["version"] = True
    assert supported({"ok": True, "accepting_work": True, "cache_observation": metadata}) is None
    snapshot = empty_snapshot(1)
    assert valid_snapshot(snapshot, 1)
    assert snapshot["targets"][0]["blocked"] is None
    snapshot["targets"][0]["blocked"] = "fixture-secret"
    assert not valid_snapshot(snapshot, 1)
