"""Actor-free external hint negotiation, byte codec and response controls."""

from __future__ import annotations

import importlib.util
import io
import sys
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, NoReturn

import pytest

SOURCE = Path(__file__).resolve().parents[2] / "plugins/agent-index/src/agent_index"


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    for suffix in ("", ".sources", ".indexing"):
        package = ModuleType("agent_index" + suffix)
        package.__path__ = []
        monkeypatch.setitem(sys.modules, package.__name__, package)
    modules = {}
    for relative in (
        "indexing/change_hints", "sources/base", "sources/delta", "sources/provider_delta",
        "sources/provider_snapshot", "sources/provider_acquisition", "sources/provider_hints",
    ):
        name = "agent_index." + relative.replace("/", ".")
        spec = importlib.util.spec_from_file_location(name, SOURCE / (relative + ".py"))
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, module)
        spec.loader.exec_module(module)
        modules[relative.rsplit("/", 1)[-1]] = module
    hints = modules["change_hints"]
    claim = hints.ChangeHints(
        source="forge", canonical_family="forge:repo", account_id="account-a",
        item_ids=("42",), ref_ranges=(hints.RefRange("old", "new"),),
        event_ids=("event-a",), metadata_revisions=(hints.MetadataRevision("42", "r2"),),
    )
    raw = {
        "contract": "agent-index.source-delta", "versions": [1], "family": "forge:repo",
        "account": "account-a", "target": "https://forge.example.invalid",
        "change_hints_versions": [1], "hint_acquisition_page_versions": [1],
    }
    return SimpleNamespace(
        **modules, claim=claim, raw=raw,
        declaration=modules["provider_delta"].parse_declaration({"source_delta": raw}, "forge"),
    )


def test_hint_capabilities_are_distinct_optional_and_strict(api: SimpleNamespace) -> None:
    parse = api.provider_delta.parse_declaration
    for field in ("change_hints_versions", "hint_acquisition_page_versions"):
        invalid: tuple[object, ...] = (None, True, "1", [True], [0], [1, 1], [{}])
        for bad in invalid:
            with pytest.raises(ValueError, match=field):
                parse({"source_delta": {**api.raw, field: bad}}, "forge")
    for changes, flat, pages in (
        ({"change_hints_versions": []}, False, False),
        ({"change_hints_versions": [2]}, False, False),
        ({"hint_acquisition_page_versions": [2]}, True, False),
        ({"versions": [2]}, False, False), ({}, True, True),
    ):
        declaration = parse({"source_delta": {**api.raw, **changes}}, "forge")
        assert declaration.change_hints_available is flat
        assert declaration.hint_acquisition_page_available is pages
        assert not declaration.acquisition_page_available


def test_bounded_utf8_stdin_preserves_complete_claim_and_checks_actual_scope(
    api: SimpleNamespace,
) -> None:
    codec = api.provider_hints
    encoded = codec.encode_hint_request(api.claim, "forge", api.declaration).encode()
    exact = encoded + b" " * (codec.MAX_HINT_BYTES - len(encoded))
    assert codec.read_hint_request(io.BytesIO(exact), "forge", api.declaration) == api.claim
    for payload in (
        exact + b"\n", encoded + b" trailing", b"\xff", b"{}",
        encoded.replace(b'"version":1', b'"version":1,"version":1'),
        encoded.replace(b'"version":1', b'"version":2'),
    ):
        with pytest.raises(ValueError):
            codec.read_hint_request(io.BytesIO(payload), "forge", api.declaration)
    for claim in (
        replace(api.claim, source="other"),
        replace(api.claim, canonical_family="forge:other"),
        replace(api.claim, account_id="account-b"),
    ):
        with pytest.raises(ValueError, match="source/family/account"):
            codec.encode_hint_request(claim, "forge", api.declaration)
        with pytest.raises(ValueError, match="source/family/account"):
            codec.read_hint_request(io.BytesIO(claim.to_json().encode()), "forge", api.declaration)
    with pytest.raises(ValueError, match="65536"):
        codec.encode_hint_request(
            replace(api.claim, event_ids=("\u03bb" * 20000,)), "forge", api.declaration,
        )


def response(api: SimpleNamespace, base: str | None = None) -> dict[str, Any]:
    return {
        "version": 1, "commit": base, "upserts": [], "deletions": [], "complete": True,
        "source_delta": api.raw, "change_hints_version": 1,
        "change_hints": api.claim.to_dict(), "acquisition_page_version": 1, "cursor": None,
    }


def test_flat_and_page_responses_preserve_null_or_empty_base_without_ordinary_pages(
    api: SimpleNamespace,
) -> None:
    for base in (None, "", "--base"):
        for paged in (False, True):
            result = api.provider_hints.parse_hint_response(
                response(api, base), api.declaration, lambda *_: [], api.claim, base, paged=paged,
            )
            assert (result.delta if paged else result).commit == base
    data = response(api)
    data["change_hints"]["item_ids"] *= 2
    assert api.provider_hints.parse_hint_response(
        data, api.declaration, lambda *_: [], api.claim, None, paged=False,
    ).complete
    for cursor in ("next", "", False, 1):
        with pytest.raises(ValueError, match="continuation cursor"):
            api.provider_hints.parse_hint_response(
                {**response(api), "cursor": cursor}, api.declaration,
                lambda *_: pytest.fail("flat continuation reached entry parser"),
                api.claim, None, paged=False,
            )


def test_drifted_claim_scope_base_or_capability_refuses_before_entries(api: SimpleNamespace) -> None:
    mutations: list[dict[str, Any]] = [
        {"commit": ""}, {"change_hints_version": True}, {"change_hints_version": 2},
        {"change_hints": {**api.claim.to_dict(), "event_ids": []}},
        {"change_hints": {**api.claim.to_dict(), "ref_ranges": []}},
        {"change_hints": {**api.claim.to_dict(), "metadata_revisions": []}},
        {"change_hints": {**api.claim.to_dict(), "item_ids": ["99"]}},
        {"source_delta": {**api.raw, "account": "other"}},
        {"source_delta": {**api.raw, "target": "other"}},
        {"source_delta": {**api.raw, "family": "forge:repo:other"}},
        {"source_delta": {**api.raw, "change_hints_versions": []}},
        {"source_delta": {**api.raw, "hint_acquisition_page_versions": []}},
    ]

    def entries(*_: object) -> NoReturn:
        pytest.fail("unvalidated response reached entries")

    for mutation in mutations:
        with pytest.raises(ValueError):
            api.provider_hints.parse_hint_response(
                {**response(api), **mutation}, api.declaration, entries,
                api.claim, None, paged=True,
            )
    for mutation in (
        {"cursor": "bad\0cursor"}, {"cursor": "x" * 65537},
        {"upserts": [{}] * 257}, {"complete": False},
    ):
        with pytest.raises(ValueError):
            api.provider_hints.parse_hint_response(
                {**response(api), **mutation}, api.declaration, lambda *_: [],
                api.claim, None, paged=True,
            )
