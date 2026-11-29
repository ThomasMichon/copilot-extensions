"""Actual provider observations stay optional and local to physical calls."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

import pytest
from provider_work_fixture import http_audit, work_receiver
from test_provider_delta import FAMILY
from test_provider_hints import claim

from agent_index.indexing.work_counts import measure_work
from agent_index.sources.providers import ProviderError

pytestmark = [pytest.mark.portfolio_tier("T3"), pytest.mark.effect("filesystem")]


@pytest.mark.parametrize("hinted", [False, True])
def test_actual_flat_calls_match_backend_http_and_parser_audit(
    tmp_path: Path, hinted: bool
) -> None:
    receiver = work_receiver(tmp_path, hinted=hinted)
    connector = receiver.connector()
    with measure_work() as counts:
        assert connector.source_name == FAMILY
        if hinted:
            discover = connector.discover_hints
            assert discover is not None
            delta = discover(claim(), "--base")
        else:
            delta = connector.discover_delta("base")
        external = counts.external_by_source["forge"]
        audit = http_audit(tmp_path)
        assert external.calls_attempted == external.calls_reported == len(audit) == 2
        assert external.calls_unavailable == external.http_unobserved_calls == 0
        assert (
            external.http is not None
            and external.http["attempts"] == external.http["responses"] == 2
        )
        assert external.http["json_results"] == 2
        assert external.http["response_bytes"] == sum(row["bytes"] for row in audit)
        assert external.http_by_purpose["metadata"]["attempts"] == 1
        assert external.http_by_purpose["item_body"]["attempts"] == 1
        assert (
            external.acquisition_by_source[FAMILY]["item_body_records"] == len(delta.upserts) == 1
        )
        assert external.acquisition_observed_calls == {FAMILY: 1}
        assert (
            counts.http is None
            and counts.http_by_purpose == {}
            and counts.acquisition_by_source == {}
        )
        encoded = json.dumps(asdict(counts))
        assert "principal-a" not in encoded and "https://" not in encoded
    assert len(receiver.calls()) == 2
    assert receiver.calls()[0] == ["content-current-commit", "--source", "forge"]
    assert receiver.calls()[1] == (
        [
            "content-discover-changed",
            "--source",
            "forge",
            "--delta-version",
            "1",
            "--change-hints-version",
            "1",
            "--last-commit=--base",
        ]
        if hinted
        else [
            "content-discover-changed",
            "--source",
            "forge",
            "--last-commit",
            "base",
            "--delta-version",
            "1",
        ]
    )


def test_cached_metadata_and_nested_measurements_do_not_replay_observations(
    tmp_path: Path,
) -> None:
    receiver = work_receiver(tmp_path)
    connector = receiver.connector()
    connector.current_commit()
    with measure_work() as outer:
        connector.current_commit()
        assert connector.recovery_identity
        assert outer.external_by_source == {}
        connector.discover_delta("base")
        with measure_work() as inner:
            fresh = receiver.connector()
            fresh.discover_delta("base")
            assert inner.external_by_source["forge"].calls_reported == 2
        assert outer.external_by_source["forge"].calls_reported == 1
    assert len(http_audit(tmp_path)) == 4
    with measure_work() as later:
        connector.current_commit()
        assert later.external_by_source == {}


def test_child_http_retries_retain_error_bytes_and_purpose_without_extra_parsed_records(
    tmp_path: Path,
) -> None:
    receiver = work_receiver(tmp_path)
    receiver.config["work_retry"] = True
    with measure_work() as counts:
        assert receiver.connector().discover_delta(None).complete
        external = counts.external_by_source["forge"]
        audit = http_audit(tmp_path)
        assert external.calls_attempted == external.calls_reported == 2
        assert [row["status"] for row in audit] == [503, 200, 503, 200]
        assert external.http is not None
        assert external.http["attempts"] == external.http["responses"] == 4
        assert external.http["retries"] == external.http["json_results"] == 2
        assert external.http["response_bytes"] == sum(row["bytes"] for row in audit)
        assert external.acquisition_by_source[FAMILY]["item_body_records"] == 1
        for purpose in ("metadata", "item_body"):
            assert external.http_by_purpose[purpose]["attempts"] == 2
            assert external.http_by_purpose[purpose]["retries"] == 1


@pytest.mark.parametrize("mode", ["missing", "malformed", "future"])
def test_invalid_or_withdrawn_diagnostics_do_not_change_valid_acquisition(
    tmp_path: Path,
    mode: str,
) -> None:
    receiver = work_receiver(tmp_path)
    connector = receiver.connector()
    with measure_work() as counts:
        identity = connector.recovery_identity
        if mode == "missing":
            receiver.config["work_emit"] = False
        elif mode == "future":
            receiver.config["metadata"]["source_delta"]["work_observation_versions"] = [2]
        else:
            receiver.config["work_override"] = {"http_by_purpose": {"not-a-purpose": {}}}
        receiver.save()
        delta = connector.discover_delta("base")
        assert delta.upserts[0].path == "new.md" and delta.commit == "delta-tip"
        external = counts.external_by_source["forge"]
        assert (external.calls_attempted, external.calls_reported, external.calls_unavailable) == (
            2,
            1,
            1,
        )
        assert (external.http_observed_calls, external.http_unobserved_calls) == (1, 1)
        assert len(http_audit(tmp_path)) == 2
    assert receiver.connector().recovery_identity == identity
    assert (
        len(receiver.calls()) == 3
    )  # The final independent identity probe is outside measurement.


def test_old_provider_and_old_cli_forms_keep_backend_work_and_strict_syntax(
    tmp_path: Path,
) -> None:
    receiver = work_receiver(tmp_path)
    receiver.config["work_emit"] = False
    receiver.config["metadata"]["source_delta"].pop("work_observation_versions")
    with measure_work() as counts:
        assert receiver.connector().discover_delta(None).complete
        external = counts.external_by_source["forge"]
        assert external.calls_attempted == external.calls_unavailable == 2
        assert external.calls_reported == 0 and external.http is None
    assert len(http_audit(tmp_path)) == 2
    receiver.config["work_emit"] = True
    receiver.config["metadata"]["source_delta"]["work_observation_versions"] = [1]
    receiver.save()
    result = receiver.invoke("content-discover", "--source", "forge")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["entries"][0]["path"] == "old.md"
    assert "work_observation" in json.loads(result.stdout)
    assert receiver.invoke("content-discover", "--source", "forge", "--unknown").returncode == 2


@pytest.mark.parametrize("failure", ["nonzero", "json", "timeout"])
def test_failed_calls_preserve_the_original_error_and_do_not_manufacture_zero(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    receiver = work_receiver(tmp_path)
    connector = receiver.connector()
    with measure_work() as counts:
        connector.current_commit()
        receiver.config["work_failure"] = failure
        receiver.save()
        if failure == "timeout":
            monkeypatch.setenv("AGENT_INDEX_PROVIDER_TIMEOUT", "2")
        with pytest.raises(ProviderError, match=r"exited 7|malformed JSON|timed out"):
            connector.discover_delta("base")
        external = counts.external_by_source["forge"]
        assert (external.calls_attempted, external.calls_reported, external.calls_unavailable) == (
            2,
            1,
            1,
        )
        assert external.http is not None and external.http["attempts"] == 1
        assert external.http_unobserved_calls == 1 and external.unavailable_causes == {"failed": 1}
    assert len(http_audit(tmp_path)) == 2
    assert len(receiver.calls()) == 2


def test_reported_work_never_weakens_the_actual_acquisition_scope_fence(tmp_path: Path) -> None:
    receiver = work_receiver(tmp_path)
    connector = receiver.connector()
    with measure_work() as counts:
        connector.current_commit()
        receiver.config["metadata"]["source_delta"]["account"] = "principal-b"
        receiver.save()
        with pytest.raises(ProviderError, match="scope"):
            connector.discover_delta("base")
        external = counts.external_by_source["forge"]
        assert external.calls_reported == 1 and external.unavailable_causes == {"scope": 1}
    assert len(receiver.calls()) == len(http_audit(tmp_path)) == 2


@pytest.mark.parametrize("phase", ["before", "after"])
def test_cancellation_counts_only_attempted_physical_calls(
    tmp_path: Path,
    phase: str,
) -> None:
    receiver = work_receiver(tmp_path)
    connector = receiver.connector()
    connector.current_commit()
    interrupted = InterruptedError("original cancellation")

    def cancel() -> None:
        if phase == "before" or len(receiver.calls()) > 1:
            raise interrupted

    with measure_work() as counts:
        with pytest.raises(InterruptedError) as caught:
            connector.discover_delta("base", cancel_check=cancel)
        assert caught.value is interrupted
        if phase == "before":
            assert counts.external_by_source == {}
        else:
            external = counts.external_by_source["forge"]
            assert external.calls_attempted == external.calls_unavailable == 1
            assert external.calls_reported == 0 and external.http is None
    expected = 1 if phase == "before" else 2
    assert len(receiver.calls()) == len(http_audit(tmp_path)) == expected
