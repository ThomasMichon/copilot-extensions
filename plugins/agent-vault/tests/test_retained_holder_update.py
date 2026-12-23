"""Synthetic client selection with reads from an unchanged protected-cache owner."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event, Lock

import pytest

from agent_vault.cache import PersistentCache
from agent_vault.retained_holder_update import (
    CONTRACT,
    CandidateRead,
    HolderProof,
    Selection,
    UpdateOutcome,
    publish_compatible_client,
)
from agent_vault.service_cache_store import ServiceCacheStore

FIXTURE_VALUE = "synthetic-field"
FIXTURE_HOLDER = HolderProof("resident", "fixture", 7, CONTRACT, frozenset({1, 2}), True, True)


class FixtureCipher:
    def encrypt(self, body: bytes) -> bytes:
        return body[::-1]

    def decrypt(self, body: bytes) -> bytes:
        return body[::-1]


class FixtureOwner:
    def __init__(self, store: ServiceCacheStore) -> None:
        self.selected = Selection("incumbent", 1, FIXTURE_HOLDER)
        self.store = store
        self.lock = Lock()
        self.publishes = 0
        self.probes = 0

    def current(self) -> Selection:
        with self.lock:
            return self.selected

    def compare_and_publish(self, expected: Selection, candidate_slot: str) -> bool:
        with self.lock:
            self.publishes += 1
            if self.selected != expected:
                return False
            self.selected = replace(expected, slot=candidate_slot, revision=expected.revision + 1)
            return True

    def read(self, pinned: HolderProof) -> str | None:
        if self.current().holder != pinned:
            return None
        record = self.store.record("entry", "password")
        return str(record["value"]) if record is not None else None

    def probe(self, slot: str, pinned: HolderProof, version: int) -> CandidateRead:
        self.probes += 1
        return CandidateRead(slot, pinned, version, self.read(pinned) == FIXTURE_VALUE)

    def publish(
        self,
        expected: Selection,
        probe: Callable[[str, HolderProof, int], CandidateRead | None],
        *,
        slot: str = "candidate",
    ) -> UpdateOutcome:
        return publish_compatible_client(
            enabled=True,
            expected=expected,
            candidate_slot=slot,
            selection=self,
            read_candidate=probe,
        )


@pytest.fixture
def owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FixtureOwner:
    monkeypatch.setenv("AGENT_VAULT_CACHE", "1")
    monkeypatch.setenv("AGENT_VAULT_HOME", str(tmp_path / "home"))
    persistent = PersistentCache(tmp_path / "cache")
    persistent._base_dir.mkdir()
    persistent._key_file.write_bytes(b"fixture-protection")
    monkeypatch.setattr(persistent, "_get_fernet", lambda **_kwargs: FixtureCipher())
    monkeypatch.setattr("agent_vault.kek.is_wrapped", lambda _blob: True)
    store = ServiceCacheStore(persistent, str(tmp_path / "fixture.kdbx"), "Approved")
    assert store.put("entry", "password", FIXTURE_VALUE, 1) == 1
    return FixtureOwner(store)


def test_default_does_not_read_or_publish(
    owner: FixtureOwner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = owner.current()
    monkeypatch.setattr(owner, "current", lambda: pytest.fail("disabled path reached the holder"))
    assert (
        publish_compatible_client(
            expected=expected,
            candidate_slot="candidate",
            selection=owner,
            read_candidate=owner.probe,
        )
        is UpdateOutcome.DISABLED
    )
    assert owner.probes == owner.publishes == 0


@pytest.mark.parametrize("succeeds", [True, False])
def test_incumbent_reads_continue_while_candidate_is_pending(
    owner: FixtureOwner,
    succeeds: bool,
) -> None:
    before = owner.current()
    waiting, release = Event(), Event()

    def probe(slot: str, holder: HolderProof, version: int) -> CandidateRead | None:
        waiting.set()
        if not release.wait(5):
            pytest.fail("candidate was not released")
        return owner.probe(slot, holder, version) if succeeds else None

    assert owner.read(before.holder) == FIXTURE_VALUE
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(owner.publish, before, probe)
        try:
            assert waiting.wait(5)
            assert owner.current() == before
            assert owner.read(before.holder) == FIXTURE_VALUE
        finally:
            release.set()
        result = job.result(timeout=5)

    assert owner.read(before.holder) == FIXTURE_VALUE
    if not succeeds:
        assert result is UpdateOutcome.CANDIDATE_UNCONFIRMED
        assert owner.current() == before
        assert owner.publishes == 0
        return
    assert result is UpdateOutcome.PUBLISHED
    after = owner.current()
    assert (after.slot, after.revision, after.holder) == ("candidate", 2, before.holder)
    assert owner.publish(after, owner.probe, slot=before.slot) is UpdateOutcome.PUBLISHED
    assert owner.read(before.holder) == FIXTURE_VALUE
    assert owner.current() == replace(before, revision=3)


@pytest.mark.parametrize(
    "holder",
    [
        pytest.param(replace(FIXTURE_HOLDER, context_verified=False), id="context"),
        pytest.param(replace(FIXTURE_HOLDER, primary_readable=False), id="primary"),
        pytest.param(replace(FIXTURE_HOLDER, contract="unqualified"), id="contract"),
        pytest.param(replace(FIXTURE_HOLDER, versions=frozenset({2})), id="version"),
    ],
)
def test_unqualified_holder_never_admits_candidate(
    owner: FixtureOwner,
    holder: HolderProof,
) -> None:
    owner.selected = replace(owner.selected, holder=holder)
    expected = owner.current()
    assert owner.publish(expected, owner.probe) is UpdateOutcome.HOLDER_UNQUALIFIED
    assert owner.current() == expected
    assert owner.probes == owner.publishes == 0


@pytest.mark.parametrize("change", ["wrong-peer", "wrong-slot", "wrong-version", "no-read"])
def test_mismatched_candidate_evidence_never_publishes(owner: FixtureOwner, change: str) -> None:
    expected = owner.current()

    def probe(slot: str, holder: HolderProof, version: int) -> CandidateRead:
        result = owner.probe(slot, holder, version)
        if change == "wrong-peer":
            return replace(result, holder=replace(holder, incarnation="other-peer"))
        if change == "wrong-slot":
            return replace(result, slot="other-slot")
        if change == "wrong-version":
            return replace(result, version=2)
        return replace(result, approved_primary_read=False)

    assert owner.publish(expected, probe) is UpdateOutcome.CANDIDATE_UNCONFIRMED
    assert owner.publishes == 0
    assert owner.read(expected.holder) == FIXTURE_VALUE


def test_revoked_cache_record_does_not_qualify_candidate(owner: FixtureOwner) -> None:
    expected = owner.current()
    assert owner.read(expected.holder) == FIXTURE_VALUE
    assert owner.store.invalidate("entry", "password")
    assert owner.publish(expected, owner.probe) is UpdateOutcome.CANDIDATE_UNCONFIRMED
    assert owner.current() == expected
    assert owner.publishes == 0


@pytest.mark.parametrize("race", ["client", "aba", "holder", "policy", "primary"])
def test_atomic_comparison_preserves_a_newer_selection_or_holder(
    owner: FixtureOwner,
    race: str,
) -> None:
    expected = owner.current()
    if race == "client":
        newer = replace(expected, slot="competing-client", revision=2)
    elif race == "aba":
        newer = replace(expected, revision=3)
    elif race == "holder":
        newer = replace(expected, holder=replace(expected.holder, incarnation="successor"))
    elif race == "policy":
        newer = replace(expected, holder=replace(expected.holder, policy_epoch=8))
    else:
        newer = replace(expected, holder=replace(expected.holder, primary_readable=False))

    def probe(slot: str, holder: HolderProof, version: int) -> CandidateRead:
        result = owner.probe(slot, holder, version)
        owner.selected = newer
        return result

    assert owner.publish(expected, probe) is UpdateOutcome.SELECTION_CHANGED
    assert owner.current() == newer
    assert owner.publishes == 1
    assert owner.publish(expected, owner.probe) in {
        UpdateOutcome.SELECTION_CHANGED,
        UpdateOutcome.HOLDER_UNQUALIFIED,
    }
    assert owner.probes == owner.publishes == 1


def test_unknown_publication_is_not_replayed_or_rolled_back(
    owner: FixtureOwner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = owner.current()
    publish = owner.compare_and_publish

    def lose_receipt(before: Selection, slot: str) -> bool:
        assert publish(before, slot)
        raise OSError("synthetic receipt loss")

    monkeypatch.setattr(owner, "compare_and_publish", lose_receipt)
    assert owner.publish(expected, owner.probe) is UpdateOutcome.PUBLICATION_UNCONFIRMED
    assert owner.publishes == 1
    assert owner.current().slot == "candidate"
    assert owner.read(expected.holder) == FIXTURE_VALUE
