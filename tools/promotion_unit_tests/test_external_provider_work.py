"""Actor-free optional observation bytes, scope and invocation composition."""

from __future__ import annotations

import importlib.util
import json
import sys
from copy import deepcopy
from dataclasses import asdict, make_dataclass
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

SOURCE = Path(__file__).resolve().parents[2] / "plugins/agent-index/src/agent_index"


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    for suffix in ("", ".sources", ".indexing", ".store"):
        package = ModuleType("agent_index" + suffix)
        package.__path__ = []
        monkeypatch.setitem(sys.modules, package.__name__, package)
    modules = {}
    for relative in (
        "store/logical_projection",
        "store/mutation_result",
        "indexing/work_counts",
        "sources/base",
        "sources/delta",
        "sources/provider_delta",
        "sources/provider_observations",
        "sources/provider_measurement",
    ):
        name = "agent_index." + relative.replace("/", ".")
        spec = importlib.util.spec_from_file_location(name, SOURCE / (relative + ".py"))
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
        modules[relative.rsplit("/", 1)[-1]] = module
    raw = {
        "contract": "agent-index.source-delta",
        "versions": [1],
        "family": "forge:repo",
        "account": "account-a",
        "target": "https://forge.example.invalid",
        "work_observation_versions": [1],
    }
    return SimpleNamespace(
        **modules,
        raw=raw,
        family=raw["family"],
        declaration=modules["provider_delta"].parse_declaration(
            {"source_delta": raw}, "forge"
        ),
    )


def observation(
    api: SimpleNamespace,
    *,
    http: dict[str, int] | None = None,
    acquisition: dict[str, dict[str, int]] | None = None,
) -> dict[str, Any]:
    return {
        "version": 1,
        "http": http,
        "http_by_purpose": {"metadata": http.copy()} if http is not None else {},
        "acquisition_by_source": acquisition or {},
    }


def reply(api: SimpleNamespace, data: dict[str, Any]) -> dict[str, Any]:
    return {"source_delta": dict(api.raw), "work_observation": data}


def report(api: SimpleNamespace, data: object) -> None:
    with api.provider_measurement.observe_provider_call(
        "forge",
        "content-discover-changed",
        api.declaration,
    ) as received:
        received(data)
        received(data)


def test_observation_codec_distinguishes_unobserved_zero_and_rejects_bad_fields(
    api: SimpleNamespace,
) -> None:
    codec = api.provider_observations
    zero = asdict(api.work_counts.HttpCounts())
    assert codec.parse_work_observation(observation(api), api.family).http is None
    assert (
        codec.parse_work_observation(observation(api, http=zero), api.family).http
        == zero
    )
    base = observation(api, http=zero)
    malformed: list[dict[str, Any]] = [
        {**base, "extra": 1},
        {**base, "version": True},
        {**base, "version": 2},
        {**base, "http_by_purpose": {"endpoint": zero}},
        {**base, "http": None},
        {
            **base,
            "acquisition_by_source": {
                "outside": asdict(api.work_counts.AcquisitionCounts())
            },
        },
        {**base, "acquisition_by_source": {api.family + "::bad": {}}},
    ]
    for value in (True, -1, 0.0, "0", codec.MAX_COUNT + 1):
        broken = deepcopy(base)
        broken["http"]["attempts"] = value
        malformed.append(broken)
    broken = deepcopy(base)
    broken["http"]["attempts"] = 1
    malformed.append(broken)  # Its purpose total no longer matches.
    for data in malformed:
        with pytest.raises(ValueError):
            codec.parse_work_observation(data, api.family)


def test_observation_codec_enforces_exact_compact_utf8_boundary(
    api: SimpleNamespace,
) -> None:
    codec = api.provider_observations
    data = observation(
        api, acquisition={api.family + ":": asdict(api.work_counts.AcquisitionCounts())}
    )
    overhead = len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode())
    key = api.family + ":" + "x" * (codec.MAX_OBSERVATION_BYTES - overhead)
    data["acquisition_by_source"] = {key: asdict(api.work_counts.AcquisitionCounts())}
    assert (
        len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode())
        == 65536
    )
    assert key in codec.parse_work_observation(data, api.family).acquisition_by_source
    data["acquisition_by_source"] = {
        key + "x": asdict(api.work_counts.AcquisitionCounts())
    }
    with pytest.raises(ValueError, match="65536"):
        codec.parse_work_observation(data, api.family)
    data["acquisition_by_source"] = {
        api.family + ":\ud800": asdict(api.work_counts.AcquisitionCounts()),
    }
    with pytest.raises(ValueError, match="UTF-8"):
        codec.parse_work_observation(data, api.family)


def test_optional_bad_support_scope_and_observations_remain_explicitly_unavailable(
    api: SimpleNamespace,
) -> None:
    valid = reply(api, observation(api))
    cases = [
        {},
        {**valid, "source_delta": {**api.raw, "work_observation_versions": [2]}},
        {**valid, "source_delta": {**api.raw, "work_observation_versions": [True]}},
        {**valid, "source_delta": {**api.raw, "account": "account-b"}},
        {"source_delta": api.raw},
        {**valid, "work_observation": {**valid["work_observation"], "version": 2}},
        {**valid, "work_observation": None},
    ]
    with api.work_counts.measure_work() as counts:
        for data in cases:
            original = deepcopy(data)
            report(api, data)
            assert data == original
        external = counts.external_by_source["forge"]
        assert external.calls_attempted == external.calls_unavailable == len(cases)
        assert external.calls_reported == external.http_observed_calls == 0
        assert external.http_unobserved_calls == len(cases)
        assert external.http is None and external.acquisition_by_source == {}
        assert set(external.unavailable_causes) == {
            "unsupported",
            "invalid",
            "scope",
            "missing",
        }
        assert counts.http is None and counts.acquisition_by_source == {}


def test_aggregation_retains_channel_presence_and_is_atomic_on_late_overflow(
    api: SimpleNamespace,
) -> None:
    zero = asdict(api.work_counts.HttpCounts())
    one = {
        **zero,
        "attempts": 1,
        "responses": 1,
        "response_bytes": 4,
        "json_results": 1,
    }
    parsed = asdict(api.work_counts.AcquisitionCounts())
    with api.work_counts.measure_work() as counts:
        report(api, reply(api, observation(api)))
        report(
            api,
            reply(api, observation(api, http=zero, acquisition={api.family: parsed})),
        )
        maximum = {**parsed, "item_body_records": api.provider_observations.MAX_COUNT}
        report(
            api,
            reply(api, observation(api, http=one, acquisition={api.family: maximum})),
        )
        external = counts.external_by_source["forge"]
        assert (
            external.calls_attempted,
            external.calls_reported,
            external.calls_unavailable,
        ) == (3, 3, 0)
        assert (external.http_observed_calls, external.http_unobserved_calls) == (2, 1)
        assert external.acquisition_observed_calls == {api.family: 2}
        assert external.http == one
        before = asdict(external)
        report(
            api,
            reply(
                api,
                observation(
                    api,
                    http=one,
                    acquisition={api.family: {**parsed, "item_body_records": 1}},
                ),
            ),
        )
        after = asdict(counts.external_by_source["forge"])
        assert (
            after["http"] == before["http"]
            and after["http_by_purpose"] == before["http_by_purpose"]
        )
        assert after["acquisition_by_source"] == before["acquisition_by_source"]
        assert (
            after["acquisition_observed_calls"] == before["acquisition_observed_calls"]
        )
        assert after["calls_attempted"] == 4 and after["calls_unavailable"] == 1
        assert after["http_unobserved_calls"] == 2 and after["unavailable_causes"] == {
            "overflow": 1
        }
        assert (
            counts.http is None
            and counts.http_by_purpose == {}
            and counts.acquisition_by_source == {}
        )


def test_producer_snapshot_nested_scopes_failures_and_outside_calls_do_not_replay(
    api: SimpleNamespace,
) -> None:
    report(api, reply(api, observation(api)))
    assert api.work_counts.current_counts() is None
    with api.work_counts.measure_work() as outer:
        assert outer.external_by_source == {}
        report(api, reply(api, observation(api)))
        with api.work_counts.measure_work() as inner:
            assert inner.external_by_source == {}
            api.work_counts.observe_acquisition(api.family).identity_records += 1
            emitted = api.provider_observations.snapshot_work_observation(
                inner, api.family
            )
            assert emitted == observation(
                api,
                acquisition={
                    api.family: {
                        "identity_records": 1,
                        "item_body_records": 0,
                        "comment_body_records": 0,
                    }
                },
            )
            api.work_counts.observe_acquisition(api.family).identity_records = -1
            assert (
                api.provider_observations.snapshot_work_observation(inner, api.family)
                is None
            )
            api.work_counts.observe_acquisition(api.family).identity_records = 0
            future_http = make_dataclass(
                "FutureHttpCounts",
                [("future_counter", int, 42)],
                bases=(api.work_counts.HttpCounts,),
            )()
            inner.http = future_http
            inner.http_by_purpose["metadata"] = future_http
            projected = api.provider_observations.snapshot_work_observation(
                inner, api.family
            )
            assert projected["http"] == asdict(api.work_counts.HttpCounts())
            assert "future_counter" not in json.dumps(projected)
        assert api.work_counts.current_counts() is outer
        failure = RuntimeError("original failure")
        with pytest.raises(RuntimeError) as caught:
            with api.provider_measurement.observe_provider_call(
                "forge",
                "content-current-commit",
                None,
            ) as received:
                received(
                    {
                        **reply(api, observation(api)),
                        "source_delta": {**api.raw, "account": "other-account"},
                    }
                )
            with api.provider_measurement.observe_provider_call(
                "forge",
                "content-discover-changed",
                api.declaration,
            ):
                raise failure
        assert caught.value is failure
        assert outer.external_by_source["forge"].calls_reported == 1
        assert outer.external_by_source["forge"].unavailable_causes == {
            "scope": 1,
            "failed": 1,
        }
        encoded = json.dumps(asdict(outer))
        assert "account-a" not in encoded and "other-account" not in encoded
        assert api.raw["target"] not in encoded
    assert api.work_counts.current_counts() is None
    with api.work_counts.measure_work() as fresh:
        assert fresh.external_by_source == {}
