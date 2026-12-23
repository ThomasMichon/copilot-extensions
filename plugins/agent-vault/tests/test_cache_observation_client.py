"""Compatibility refusal never activates, replays or presents provider diagnostics."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest

from agent_vault import cli
from agent_vault.cache_observation_contract import describe, empty_snapshot, supported, valid_snapshot
from agent_vault.rendezvous import Endpoint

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


@pytest.mark.parametrize("case", [
    "missing", "inconsistent", "owner-mismatch", "replaced", "tcp", "pipe-unavailable", "empty", "confirmed",
])
def test_strict_primary_coverage_on_selected_windows_pipe(
    selected: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], case: str,
) -> None:
    repository = configure(selected, monkeypatch, entries=case != "empty")
    monkeypatch.setattr(cli, "IS_WINDOWS", True)
    monkeypatch.setattr(cli, "IS_WSL", False)
    endpoint = Endpoint(
        "tcp" if case == "tcp" else "pipe",
        "127.0.0.1:10170" if case == "tcp" else r"\\.\pipe\synthetic", source="fixture",
        alt=(Endpoint("tcp", "127.0.0.1:10170", source="fixture"),) if case == "pipe-unavailable" else (),
    )
    monkeypatch.setattr(cli, "_discover_endpoint", lambda *_a, **_kw: endpoint)
    monkeypatch.setattr(cli, "_send_tcp", lambda *_a, **_kw: pytest.fail("alternate route selected"))
    monkeypatch.setattr(type(selected[2]), "try_transports", lambda *_a, **_kw: pytest.fail("extension route consulted"))
    calls = []

    def pipe(_address: str, request: dict[str, Any], _timeout: float | None) -> dict[str, Any] | None:
        calls.append(request["action"])
        if case == "pipe-unavailable":
            return None
        if request["action"] == "ping":
            return {
                "ok": True, "accepting_work": True, "cache_observation": describe(RECEIVER),
                "serving_context": {
                    "state": "verified", "context": "unix-user" if case == "owner-mismatch" else "windows-interactive",
                    "primary_at_start": "readable",
                },
            }
        assert request["expected_receiver"] == RECEIVER
        snapshot = empty_snapshot(len(request["targets"]), "inspected")
        snapshot.update(complete=True)
        snapshot["selection"] = {"identity": "2" * 64, "recovery": "inactive", "coordination": "not-required"}
        snapshot["primary"] = {"state": "readable", "protection": "user-dpapi"}
        snapshot["key"] = {"state": "missing", "envelope": "not-required", "rewrap_on_write": None}
        snapshot["replica"]["state"] = "absent"
        snapshot["revocations"]["state"] = "missing"
        for target in snapshot["targets"]:
            target.update(
                state="valid", binding_matches=True, revocation_matches=True, fresh=True,
                blocked=False, pending_rotation=False, generation=1, relevant_fences=[False] * 4,
            )
        if case == "missing":
            snapshot["targets"][0]["state"] = "missing"
        elif case == "inconsistent":
            snapshot["targets"][0]["fresh"] = None
        return {
            "ok": True, "contract": "agent-vault.cache-observation", "version": 1,
            "owner": "selected-service", "receiver": "3" * 32 if case == "replaced" else RECEIVER,
            "snapshot": snapshot,
        }

    monkeypatch.setattr(cli, "pipe_send", pipe)
    code = cli.main(["--configuration-root", str(repository), "cache-inspect", "--require-primary-coverage", "--json"])
    out = capsys.readouterr().out
    if case in {"tcp", "empty", "owner-mismatch", "replaced", "pipe-unavailable"}:
        assert code == 1 and not out
    else:
        confirmed = case == "confirmed"
        assert code == (0 if confirmed else 2)
        assert json.loads(out) == {
            "state": "confirmed" if confirmed else "unconfirmed", "receiver": RECEIVER,
            "covered": 2 if confirmed else 1, "total": 2,
        }
    assert calls == (
        [] if case in {"tcp", "empty"}
        else ["ping"] if case in {"owner-mismatch", "pipe-unavailable"}
        else ["ping", "cache-observation"]
    )
