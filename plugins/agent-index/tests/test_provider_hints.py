"""Opt-in actual CLI compatibility and retained hinted-page acquisition."""

from __future__ import annotations

import io
import json
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest
from agent_procutil import no_window_kwargs
from test_provider_delta import DELTA, ENTRY, FAMILY, Receiver

from agent_index.indexing.change_hints import ChangeHints, MetadataRevision, RefRange
from agent_index.indexing.crawl import collect_source_changes
from agent_index.indexing.hinted_crawl import HintDiscovery, HintPageDiscovery, require_hint_connector
from agent_index.indexing.manifest import CrawlManifest
from agent_index.indexing.path_index import PathIndex
from agent_index.indexing.pending_crawl import PendingCrawls, recovery_scope
from agent_index.indexing.state import IndexState, SourceState
from agent_index.sources.providers import CliSourceConnector, ProviderError

pytestmark = [pytest.mark.portfolio_tier("T3"), pytest.mark.effect("filesystem")]


def hint_receiver(
    tmp_path: Path, *, paged: bool = True, base: str | None = "--base",
) -> Receiver:
    receiver = Receiver(tmp_path)
    receiver.config.update(hint_cli=True, acquisition_cli=paged)
    receiver.config["metadata"]["source_delta"].update(
        change_hints_versions=[1], hint_acquisition_page_versions=[1] if paged else [],
    )
    receiver.config["delta"]["commit"] = base
    receiver.config["acquisition_pages"] = {
        "first": {**DELTA, "commit": base, "acquisition_page_version": 1, "cursor": "-next"},
        "-next": {
            "version": 1, "commit": base, "complete": True, "deletions": [],
            "upserts": [{**ENTRY, "path": "second.md"}],
            "acquisition_page_version": 1, "cursor": None,
        },
    }
    return receiver


def claim() -> ChangeHints:
    return ChangeHints(
        source="forge", canonical_family=FAMILY, account_id="principal-a",
        item_ids=("42", "7"), ref_ranges=(RefRange("base", "tip"),),
        event_ids=("event-a",), metadata_revisions=(MetadataRevision("42", "r2"),),
    )


@pytest.mark.parametrize("base", [None, "", "--base"])
@pytest.mark.parametrize("paged", [False, True])
def test_actual_cli_negotiates_exact_stdin_and_preserves_poll_base(
    tmp_path: Path, base: str | None, paged: bool,
) -> None:
    receiver = hint_receiver(tmp_path, paged=paged, base=base)
    connector = receiver.connector()
    identity = connector.recovery_identity
    discover = require_hint_connector(connector, claim())
    assert connector.discover_delta_page is None
    if paged:
        assert cast(HintPageDiscovery, discover)(claim(), base, "-next").delta.commit == base
    else:
        assert cast(HintDiscovery, discover)(claim(), base).commit == base
    assert json.loads((tmp_path / "hint-requests.jsonl").read_text()) == claim().to_dict()
    assert receiver.calls() == [
        ["content-current-commit", "--source", "forge"],
        [
            "content-discover-changed", "--source", "forge", "--delta-version", "1",
            "--change-hints-version", "1",
            *(["--acquisition-page-version", "1"] if paged else []),
            *([f"--last-commit={base}"] if base is not None else []),
            *(["--cursor=-next"] if paged else []),
        ],
    ]
    receiver.config["metadata"]["source_delta"].pop("change_hints_versions")
    receiver.config["metadata"]["source_delta"].pop("hint_acquisition_page_versions")
    baseline = receiver.connector()
    assert baseline.recovery_identity == identity
    assert baseline.discover_hints is None and baseline.discover_hints_page is None


def test_old_callers_and_rolled_back_receivers_do_not_invent_hint_support(tmp_path: Path) -> None:
    receiver = hint_receiver(tmp_path)
    receiver.save()
    for verb in ("content-discover", "content-discover-changed", "content-list-paths"):
        assert receiver.invoke(verb, "--source", "forge").returncode == 0
    assert receiver.invoke(
        "content-discover-changed", "--source", "forge", "--change-hints-versoin", "1",
    ).returncode == 2
    connector = receiver.connector()
    discover = cast(HintPageDiscovery, require_hint_connector(connector, claim()))
    receiver.config["hint_cli"] = False
    receiver.save()
    calls = len(receiver.calls())
    with pytest.raises(ProviderError, match="exited 2"):
        discover(claim(), "--base", None)
    assert len(receiver.calls()) == calls  # No fallback call after parser refusal.
    receiver.config["metadata"]["source_delta"].pop("change_hints_versions")
    rolled_back = receiver.connector()
    with pytest.raises(ValueError, match="does not support"):
        require_hint_connector(rolled_back, claim())
    assert rolled_back.discover_changed("base")


def test_oversized_or_mismatched_claim_refuses_before_acquisition(tmp_path: Path) -> None:
    receiver = hint_receiver(tmp_path, paged=False)
    connector = receiver.connector()
    discover = connector.discover_hints
    assert discover is not None
    for hints in (
        replace(claim(), source="alias"), replace(claim(), account_id="other"),
        replace(claim(), canonical_family=FAMILY + ":other"),
        replace(claim(), event_ids=("\u03bb" * 20000,)),
    ):
        with pytest.raises(ValueError):
            discover(hints, None)
    assert receiver.calls() == [["content-current-commit", "--source", "forge"]]


def test_required_pages_do_not_fall_back_to_advertised_flat_hints(tmp_path: Path) -> None:
    receiver = hint_receiver(tmp_path, paged=False)
    paths = PathIndex(tmp_path / "paths.db")
    with pytest.raises(ValueError, match="page"):
        collect_source_changes(
            "forge", state=IndexState(), path_index=paths, full=False,
            source_aware=True, connector=receiver.connector(), change_hints=claim(),
            require_paged_acquisition=True,
        )
    assert receiver.calls() == [["content-current-commit", "--source", "forge"]]
    assert PendingCrawls(paths).sources() == []


def test_actual_receiver_bounds_utf8_stdin_before_backend_acquisition(tmp_path: Path) -> None:
    from agent_index.sources.provider_hints import MAX_HINT_BYTES, read_hint_request

    receiver = hint_receiver(tmp_path, paged=False, base=None)
    connector = receiver.connector()
    connector.current_commit()
    assert connector._declaration is not None
    encoded = claim().to_json().encode()
    exact = encoded + b" " * (MAX_HINT_BYTES - len(encoded))
    assert read_hint_request(io.BytesIO(exact), "forge", connector._declaration) == claim()
    for payload, expected in ((exact, 0), (exact + b"\n", 2), (b"\xff", 2), (encoded + b"x", 2)):
        result = subprocess.run(
            [*connector._manifest.command, "content-discover-changed", "--source", "forge",
             "--delta-version", "1", "--change-hints-version", "1"],
            input=payload, capture_output=True, timeout=10, **no_window_kwargs(),
        )
        assert result.returncode == expected, result.stderr
    assert len((tmp_path / "hint-requests.jsonl").read_text().splitlines()) == 1


def test_retained_hinted_pages_reopen_original_claim_without_poll_or_index_mutation(
    tmp_path: Path,
) -> None:
    receiver = hint_receiver(tmp_path)
    receiver.config["fail_acquisition"] = True
    paths = PathIndex(tmp_path / "paths.db")
    paths.mark_indexed(FAMILY, "keep.md", chunk_count=1)
    state = IndexState(sources={"forge": SourceState(last_commit="--base")})
    connector = receiver.connector()
    scope = recovery_scope("forge", connector)
    state.sources["forge"].acquisition_scope = scope
    state.stored_families["forge"] = FAMILY

    def collect(selected: CliSourceConnector, hints: ChangeHints = claim()) -> CrawlManifest:
        return collect_source_changes(
            "forge", state=state, path_index=paths, full=False,
            source_aware=True, connector=selected, change_hints=hints,
        )

    with pytest.raises(ProviderError, match="temporarily unavailable"):
        collect(connector)
    pending = PendingCrawls(paths).read_payload("forge", scope)
    assert pending is not None
    assert json.loads(pending)["cursor"] == "-next"
    assert json.loads(pending)["base_commit"] == "--base"
    assert paths.count() == 1
    assert state.sources["forge"].last_commit == "--base"
    receiver.config["fail_acquisition"] = False
    receiver.config["metadata"]["commit"] = "later-informational-tip"
    paths = PathIndex(tmp_path / "paths.db")
    with pytest.raises(ValueError):
        collect(receiver.connector(), replace(claim(), event_ids=("trailing-arrival",)))
    assert PendingCrawls(paths).read_payload("forge", scope) == pending
    manifest = collect(receiver.connector())
    assert manifest.commit == "--base"
    assert [entry.path for entry in manifest.upserts] == ["new.md", "second.md"]
    assert paths.count() == 1
    assert state.sources["forge"].last_commit == "--base"
    assert PendingCrawls(paths).load("forge", scope) == (manifest, False)
    assert all(
        json.loads(line) == claim().to_dict()
        for line in (tmp_path / "hint-requests.jsonl").read_text().splitlines()
    )
    page_calls = [call for call in receiver.calls() if "--change-hints-version" in call]
    assert len(page_calls) == 3
    assert sum("--cursor=-next" not in call for call in page_calls) == 1


@pytest.mark.parametrize("drift", ["account", "base", "claim", "capability", "partial"])
def test_changed_resume_contract_keeps_retained_unit_and_committed_state(
    tmp_path: Path, drift: str,
) -> None:
    receiver = hint_receiver(tmp_path)
    receiver.config["fail_acquisition"] = True
    paths = PathIndex(tmp_path / "paths.db")
    paths.mark_indexed(FAMILY, "keep.md", chunk_count=1)
    state = IndexState(sources={"forge": SourceState(last_commit="--base")})
    connector = receiver.connector()
    scope = recovery_scope("forge", connector)
    state.sources["forge"].acquisition_scope = scope
    state.stored_families["forge"] = FAMILY

    def collect(selected: CliSourceConnector) -> CrawlManifest:
        return collect_source_changes(
            "forge", state=state, path_index=paths, full=False,
            source_aware=True, connector=selected, change_hints=claim(),
        )

    with pytest.raises(ProviderError, match="temporarily unavailable"):
        collect(connector)
    pending = PendingCrawls(paths).read_payload("forge", scope)
    receiver.config["fail_acquisition"] = False
    if drift == "account":
        receiver.config["metadata"]["source_delta"]["account"] = "other"
    elif drift == "base":
        receiver.config["acquisition_pages"]["-next"]["commit"] = "other"
    elif drift == "claim":
        receiver.config["hint_echo"] = {**claim().to_dict(), "event_ids": ["other"]}
    elif drift == "capability":
        receiver.config["metadata"]["source_delta"]["hint_acquisition_page_versions"] = []
    else:
        receiver.config["truncate_acquisition"] = True
    with pytest.raises((ValueError, ProviderError)):
        collect(receiver.connector())
    assert PendingCrawls(paths).read_payload("forge", scope) == pending
    assert paths.count() == 1
    assert state.sources["forge"].last_commit == "--base"


@pytest.mark.parametrize("cursor", ["next", "", False, 1])
def test_flat_continuation_refuses_before_claim_or_index_mutation(
    tmp_path: Path, cursor: object,
) -> None:
    receiver = hint_receiver(tmp_path, paged=False, base="base")
    receiver.config["delta"].update(acquisition_page_version=1, cursor=cursor)
    paths = PathIndex(tmp_path / "paths.db")
    paths.mark_indexed(FAMILY, "keep.md", chunk_count=1)
    state = IndexState(sources={"forge": SourceState(last_commit="base")})
    connector = receiver.connector()
    state.sources["forge"].acquisition_scope = recovery_scope("forge", connector)
    state.stored_families["forge"] = FAMILY
    with pytest.raises(ProviderError, match="continuation cursor"):
        collect_source_changes(
            "forge", state=state, path_index=paths, full=False,
            source_aware=True, connector=connector, change_hints=claim(),
        )
    assert paths.count() == 1
    assert state.sources["forge"].last_commit == "base"
    assert PendingCrawls(paths).sources() == []
    assert len(receiver.calls()) == 2
